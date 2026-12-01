"""Independent verification of the carry-over study Run (schema v3).

The verifier is read-only and deliberately independent from the Run writer and
the pipeline orchestration.  It:

* derives the common active start from the frozen closes (SMA105 first valid
  value, 3LB at least three confirmed lines with a prior nonzero direction,
  then the next common session) without hardcoding a date;
* replays the same-input / same-active-period Runtime in memory through the
  unchanged ``concept_engine.run_case`` and ``carryover.run_carryover_case``
  primitives for every public and private case, with independent initial cash;
* compares the archived case values, state, sparse holdings, decisions,
  decision targets, fills and metric results against that reference using
  ``abs 1e-9 + rel 1e-9``;
* checks the selected public/private case set (the archived seven public plus
  two private by default; the future six public plus two private set on
  request), actual case paths, study costs and ex-post calibration;
* checks schema v3 OPT01--OPT08, zero views, indicator *method* metadata and
  replay, input/calendar hashes, source snapshot hashes and source
  immutability.

Contract notes
--------------
* The Run must be schema version 3 with INTEGER ``case_pk``/``asset_pk`` keys,
  sparse nonzero holdings, a single prestart state per case and no views.
* ``run_metadata.input_fingerprint`` is replayed with the exact canonical
  payload agreed with the pipeline owner (see
  :func:`input_fingerprint_payload`).
* Indicator metadata is optional in the physical schema, but this study uses
  SMA105/3LB, so the verifier requires the two *metadata* tables (never value
  tables) and replays every series through the registered indicator method.
* Evidence is bounded: at most ``MAX_SAMPLES`` clipped scalar samples per
  check.  No raw database/CSV rows are returned or printed.

Public entry point: :func:`verify`.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

import numpy as np
import pandas as pd

from ..strategies.gold_trend_research import concept_engine, concept_run
from ..strategies.gold_trend_research.carryover import (
    CARRYOVER_CASE_IDS,
    EXCLUDED_CASE_IDS,
    EXECUTION_RULE,
    FEE_RATE,
    FIRST_REFERENCE_CLOSE_BASELINE,
    FUTURE_DEFAULT_CASE_IDS,
    INITIAL_CASH,
    PRIVATE_CASE_IDS,
    PUBLIC_CASE_IDS,
    SLIPPAGE_BPS,
    CarryoverCaseResult,
    CarryoverConfig,
    CarryoverConfigError,
    WarmupPolicy,
    case_definition,
    future_case_index,
    run_carryover_case,
    study_case_index,
    study_execution_order,
)
from ..strategies.multi_asset_weekly_sma.line_break import daily_line_break_signals

CONTRACT_VERSION = "1.0"
SCHEMA_VERSION = 3
NUMERIC_ABS_TOL = 1e-9
NUMERIC_REL_TOL = 1e-9
ACCOUNTING_ABS_TOL = 1e-6
MAX_SAMPLES = 5
MAX_SCALAR_CHARS = 180
MAX_EVIDENCE_CHARS = 700

STUDY_SYMBOLS = ("SPY", "QQQ", "EWJ", "EWY", "EEM", "GLD", "SLV", "USO")
STUDY_PUBLIC_LOGICALS = PUBLIC_CASE_IDS
STUDY_PRIVATE_LOGICALS = PRIVATE_CASE_IDS
STUDY_EXCLUDED_LOGICALS = EXCLUDED_CASE_IDS
STUDY_LOGICALS = (
    *STUDY_PUBLIC_LOGICALS,
    *STUDY_PRIVATE_LOGICALS,
)
STUDY_CASES_PER_ASSET = len(STUDY_LOGICALS)
STUDY_ONE_WAY_COST_BPS = 5.0
SMA_DAYS = 105
REVERSAL_LINES = 3

HISTORIC_CASE_IDS = tuple(STUDY_LOGICALS)
FUTURE_CASE_IDS = tuple(FUTURE_DEFAULT_CASE_IDS)


@dataclass(frozen=True)
class CaseSelection:
    """Ordered logical cases a Run must contain and its canonical universe."""

    case_ids: tuple[str, ...]
    public_case_ids: tuple[str, ...]
    private_case_ids: tuple[str, ...]
    excluded_case_ids: tuple[str, ...]
    forbidden_case_ids: tuple[str, ...]
    index_of: Callable[[str, str], int] = field(compare=False, repr=False)

    @property
    def cases_per_asset(self) -> int:
        return len(self.case_ids)

    def case_index(self, symbol: str, logical_case_id: str) -> int:
        return self.index_of(symbol, logical_case_id)

    def universe(self) -> dict[str, Any]:
        return {
            "cases_per_asset": self.cases_per_asset,
            "public": list(self.public_case_ids),
            "private": list(self.private_case_ids),
            "excluded": list(self.excluded_case_ids),
        }


def resolve_case_selection(
    case_ids: Sequence[str] | None = None,
    public_case_ids: Sequence[str] | None = None,
) -> CaseSelection:
    """Resolve an explicit case selection to the verifier's exact contract.

    ``None`` keeps the archived 72-case contract: seven public plus two private
    cases per asset with ``study_case_index`` allocation.  An explicit list must
    contain executable cases (never excluded) and is validated; except for the
    exact historic set, it is normalized to the writer's deterministic
    execution order.  The future eight-case set therefore selects
    ``carryover.FUTURE_DEFAULT_CASE_IDS`` (six public plus two private, 64 total)
    and verifies with ``future_case_index``; the retired ``FIXMATCH_TREND2``
    becomes forbidden while the private Contra match is retained.
    ``public_case_ids`` is accepted for consumer clarity but must equal the
    selection's registry-derived public set.
    """

    if case_ids is None:
        selected = tuple(STUDY_LOGICALS)
        ordered = selected
    else:
        selected = tuple(str(case_id) for case_id in case_ids)
        if not selected:
            raise ValueError("case_ids must contain at least one logical case")
        if len(set(selected)) != len(selected):
            raise ValueError("case_ids contains duplicate logical cases")
        if selected == tuple(STUDY_LOGICALS):
            ordered = selected
        else:
            try:
                ordered = study_execution_order(selected)
            except CarryoverConfigError as exc:
                raise ValueError(str(exc)) from exc
    selected_set = set(selected)
    unknown = [logical for logical in selected if logical not in STUDY_LOGICALS]
    if unknown:
        raise ValueError(f"unknown executable study cases: {unknown!r}")
    excluded = [logical for logical in selected if logical in EXCLUDED_CASE_IDS]
    if excluded:
        raise ValueError(f"excluded cases cannot be verified: {excluded!r}")
    derived_public = tuple(
        logical
        for logical in ordered
        if case_definition(logical).visibility == "public"
    )
    derived_private = tuple(
        logical
        for logical in ordered
        if case_definition(logical).visibility == "private"
    )
    if public_case_ids is not None:
        requested_public = tuple(str(case_id) for case_id in public_case_ids)
        if set(requested_public) != set(derived_public) or len(
            requested_public
        ) != len(derived_public):
            raise ValueError(
                "public_case_ids must equal the selection's public cases: "
                f"{derived_public!r} != {requested_public!r}"
            )
    if selected_set == set(STUDY_LOGICALS):
        index_of: Callable[[str, str], int] = study_case_index
    elif "FIXMATCH_TREND2" not in selected_set and selected_set <= set(
        FUTURE_DEFAULT_CASE_IDS
    ):
        index_of = future_case_index
    else:
        raise ValueError(
            "case_ids must select the historic nine-case set or the future "
            "eight-case set (or a subset of the future set)"
        )
    forbidden = tuple(EXCLUDED_CASE_IDS) + tuple(
        logical for logical in STUDY_LOGICALS if logical not in selected_set
    )
    return CaseSelection(
        case_ids=ordered,
        public_case_ids=derived_public,
        private_case_ids=derived_private,
        excluded_case_ids=tuple(EXCLUDED_CASE_IDS),
        forbidden_case_ids=forbidden,
        index_of=index_of,
    )


REQUIRED_TABLES = (
    "run_metadata",
    "cases",
    "assets",
    "case_assets",
    "input_prices",
    "case_state",
    "asset_holdings",
    "decisions",
    "decision_targets",
    "fills",
    "case_benchmarks",
    "source_files",
    "verification",
)
INDICATOR_TABLES = ("indicator_series", "case_indicator_series")
FORBIDDEN_TABLES = (
    "case_catalog",
    "position_weights",
    "equity_curves",
    "equity_prestart",
    "equity_flow_index",
    "holdings",
    "holdings_single_asset",
    "holdings_multi_asset",
    "performance_metrics",
    "rebalance_targets",
    "indicator_values",
    "indicator_series_values",
    "indicator_eav",
    "eav",
)
REQUIRED_INDEXES = ("case_state_prestart", "decisions_case_time", "fills_case_time")

REQUIRED_METADATA_KEYS = (
    "run_key",
    "strategy_id",
    "revision",
    "execution_kind",
    "schema_version",
    "contract_version",
    "code_sha",
    "dirty_source_hash",
    "dependency_versions",
    "initial_settings",
    "input_fingerprint",
    "source_basis",
    "price_basis",
    "calendar",
    "timezone",
    "fee_slippage_flow_timing",
    "metric_definition",
    "execution_status",
    "active_start",
    "active_end",
    "warmup_start",
    "warmup_sessions",
    "input_sha256",
    "input_rows",
    "calendar_sha256",
    "source_run_key",
    "source_snapshot_tree_sha256",
    "source_manifest_sha256",
    "code_files_sha256",
    "one_way_cost_bps",
    "calibration_basis",
    "case_universe",
)

CASE_CORE_METRICS = (
    "total_return",
    "cagr",
    "max_drawdown",
    "sharpe",
    "volatility",
    "calmar",
    "avg_exposure",
    "turnover",
    "cost_total",
)
CASE_IDENTITY_COLUMNS = {
    "case_pk",
    "case_id",
    "label",
    "kind",
    "strategy_id",
    "revision",
    "start_date",
    "end_date",
    "currency",
    "initial_cash",
    "initial_performance",
    "metric_basis",
    "parameters_json",
    "metrics_json",
}
CASE_METRIC_JSON_FORBIDDEN = set(CASE_CORE_METRICS) | set(CASE_IDENTITY_COLUMNS) | {
    "avg_actual_exposure",
    "annualized_turnover",
    "strategy",
    "case_label",
    "case_index",
    "calibration_target",
    "asset",
    "asset_label",
    "symbol",
    "match_for",
    "is_calibrated_match",
    "ex_post_full_sample_match",
    "base_case_id",
    "fixed_target",
    "run_key",
    "daily_sharpe",
    "daily_vol",
}
STRUCTURED_DECISION_KEYS = {
    "timestamp",
    "decision_id",
    "decision_type",
    "reason",
    "target_exposure",
    "close",
    "targets",
    "target_weights",
    "decision_targets",
    "new_target",
    "target_weight",
    "target",
    # execution_date is a synonym for the structured decisions.timestamp and
    # must never be repeated in details_json (OPT05).
    "execution_date",
}
STRUCTURED_PARAMETER_KEYS = {
    "case_pk",
    "case_id",
    "label",
    "kind",
    "strategy_id",
    "revision",
    "start_date",
    "end_date",
    "currency",
    "initial_cash",
    "initial_performance",
    "metric_basis",
    "parameters_json",
    "metrics_json",
}

# Logical order used for the canonical case_universe payload and indices.
LOGICAL_ORDER = (
    "BH",
    "TREND2",
    "TREND25",
    "FIX80",
    "FIXMATCH_TREND2",
    "SMA105_LONG",
    "LINEBREAK_LONG_CASH",
    "CONTRA2",
    "FIXMATCH_CONTRA2",
)

KIND_BY_LOGICAL = {
    "BH": "BH",
    "TREND2": "TREND2",
    "TREND25": "TREND25",
    "FIX80": "FIX",
    "FIXMATCH_TREND2": "FIX",
    "CONTRA2": "CONTRA2",
    "FIXMATCH_CONTRA2": "FIX",
}


class _SkipInspection(Exception):
    """Internal sentinel: canonical tables are missing, so dependent checks stop."""


# ---------------------------------------------------------------------------
# bounded evidence helpers
# ---------------------------------------------------------------------------


def _clip(value: Any, limit: int = MAX_SCALAR_CHARS) -> str:
    text = value if isinstance(value, str) else repr(value)
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _bounded(value: Any, *, depth: int = 0, string_limit: int = MAX_SCALAR_CHARS) -> Any:
    if depth > 4:
        return "<depth>"
    if isinstance(value, Mapping):
        items = list(value.items())[:12]
        return {
            str(key): _bounded(item, depth=depth + 1, string_limit=string_limit)
            for key, item in items
        }
    if isinstance(value, (list, tuple, set)):
        return [
            _bounded(item, depth=depth + 1, string_limit=string_limit)
            for item in list(value)[:12]
        ]
    if isinstance(value, (str, bytes)):
        return _clip(value, string_limit)
    if isinstance(value, float):
        if math.isnan(value):
            return "nan"
        if math.isinf(value):
            return "inf" if value > 0 else "-inf"
        return value
    if isinstance(value, (int, bool)) or value is None:
        return value
    return _clip(value, string_limit)


class _Mismatch:
    def __init__(self, check_id: str, limit: int = MAX_SAMPLES) -> None:
        self.check_id = check_id
        self.limit = limit
        self.count = 0
        self.samples: list[dict[str, Any]] = []

    def add(
        self,
        scope: Any,
        field: str,
        expected: Any,
        actual: Any,
        *,
        detail: str | None = None,
    ) -> None:
        self.count += 1
        if len(self.samples) >= self.limit:
            return
        sample = {
            "scope": _clip(scope, 120),
            "field": field,
            "expected": _bounded(expected),
            "actual": _bounded(actual),
        }
        if detail:
            sample["detail"] = _clip(detail, MAX_SCALAR_CHARS)
        self.samples.append(sample)

    def finish(self, report: "_Report", *, expected: Any, evidence: str) -> None:
        status = "fail" if self.count else "pass"
        report.add(
            self.check_id,
            status,
            expected,
            {"mismatches": self.count, "samples": self.samples},
            evidence,
        )


class _Report:
    def __init__(self) -> None:
        self.checks: list[dict[str, Any]] = []

    def add(self, check_id: str, status: str, expected: Any, actual: Any, evidence: str) -> None:
        if status not in {"pass", "fail", "not_applicable"}:
            status = "fail"
        self.checks.append(
            {
                "check_id": check_id,
                "status": status,
                "expected": _bounded(expected),
                "actual": _bounded(actual),
                "evidence": _clip(evidence, MAX_EVIDENCE_CHARS),
            }
        )

    def passed(self, check_id: str, expected: Any, actual: Any, evidence: str) -> None:
        self.add(check_id, "pass", expected, actual, evidence)

    def failed(self, check_id: str, expected: Any, actual: Any, evidence: str) -> None:
        self.add(check_id, "fail", expected, actual, evidence)

    def not_applicable(self, check_id: str, expected: Any, actual: Any, evidence: str) -> None:
        self.add(check_id, "not_applicable", expected, actual, evidence)

    def result(self) -> dict[str, Any]:
        summary = {"total": len(self.checks), "pass": 0, "fail": 0, "not_applicable": 0}
        failed: list[str] = []
        for check in self.checks:
            summary[check["status"]] += 1
            if check["status"] == "fail":
                failed.append(check["check_id"])
        opt: dict[str, dict[str, Any]] = {}
        for check in self.checks:
            for index in range(1, 9):
                prefix = f"opt{index:02d}"
                if prefix in check["check_id"]:
                    opt.setdefault(prefix, {"status": "pass", "failed": []})
                    if check["status"] == "fail":
                        opt[prefix]["status"] = "fail"
                        opt[prefix]["failed"].append(check["check_id"])
        return {
            "contract_version": CONTRACT_VERSION,
            "status": "fail" if summary["fail"] else "pass",
            "summary": summary,
            "failed_checks": failed[:40],
            "opt_status": opt,
            "checks": self.checks,
        }


# ---------------------------------------------------------------------------
# canonical hashes
# ---------------------------------------------------------------------------


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def close_series_hash(series: pd.Series) -> str:
    """Canonical input hash: ``[ISO date, float.hex()]`` pairs, JSON UTF-8."""

    payload = [
        [pd.Timestamp(timestamp).strftime("%Y-%m-%d"), float(value).hex()]
        for timestamp, value in series.items()
    ]
    return sha256_text(canonical_json(payload))


def calendar_sha256(index: Iterable[Any]) -> str:
    payload = "\n".join(pd.Timestamp(item).strftime("%Y-%m-%d") for item in index)
    return sha256_text(payload)


def _num_equal(expected: Any, actual: Any) -> bool:
    if expected is None or actual is None:
        if expected is None and actual is None:
            return True
        other = actual if expected is None else expected
        try:
            return math.isnan(float(other))
        except (TypeError, ValueError):
            return False
    try:
        left = float(expected)
        right = float(actual)
    except (TypeError, ValueError):
        return False
    if math.isnan(left) or math.isnan(right):
        return math.isnan(left) and math.isnan(right)
    if math.isinf(left) or math.isinf(right):
        return left == right
    if left == right:
        return True
    return math.isclose(left, right, rel_tol=NUMERIC_REL_TOL, abs_tol=NUMERIC_ABS_TOL)


def _values_equal(expected: Any, actual: Any) -> bool:
    if isinstance(expected, (bool, np.bool_)):
        return isinstance(actual, (bool, np.bool_)) and bool(expected) == bool(actual)
    if isinstance(expected, (int, float, np.integer, np.floating)) and not isinstance(
        expected, bool
    ):
        return _num_equal(expected, actual)
    if isinstance(expected, pd.Timestamp):
        return str(actual) == expected.strftime("%Y-%m-%d")
    if expected is None:
        return actual is None or (isinstance(actual, str) and not actual.strip())
    return str(expected) == str(actual)


def _date_text(value: Any) -> str:
    return pd.Timestamp(value).strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# read-only SQLite helpers
# ---------------------------------------------------------------------------


def _resolve_db(path: str | os.PathLike[str]) -> Path:
    candidate = Path(path)
    if candidate.is_dir():
        candidate = candidate / "research.sqlite"
    return candidate


def _connect_readonly(path: Path) -> sqlite3.Connection:
    uri = path.resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=30.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    return connection


def _table_names(connection: sqlite3.Connection, kind: str = "table") -> list[str]:
    return [
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type=? ORDER BY name", (kind,)
        )
    ]


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _column_names(connection: sqlite3.Connection, table: str) -> list[str]:
    return [
        str(row[1])
        for row in connection.execute(f"PRAGMA table_info({_quote(table)})")
    ]


def _column_types(connection: sqlite3.Connection, table: str) -> dict[str, str]:
    return {
        str(row[1]): str(row[2] or "").upper()
        for row in connection.execute(f"PRAGMA table_info({_quote(table)})")
    }


def _count(connection: sqlite3.Connection, table: str) -> int | None:
    if table not in _table_names(connection):
        return None
    return int(connection.execute(f"SELECT COUNT(*) FROM {_quote(table)}").fetchone()[0])


def _json_load(text: Any) -> tuple[Any, str | None, list[str]]:
    if text is None:
        return None, "null", []
    try:
        return json.loads(text), None, []
    except (TypeError, ValueError) as exc:
        return None, _clip(exc), []


def _load_metadata(connection: sqlite3.Connection) -> tuple[dict[str, Any], list[str]]:
    values: dict[str, Any] = {}
    duplicate_keys: list[str] = []
    for row in connection.execute("SELECT key, value_json FROM run_metadata ORDER BY key"):
        key = str(row["key"])
        value, error, _duplicates = _json_load(row["value_json"])
        if error:
            values[key] = {"__invalid_json__": error}
            continue
        values[key] = value
    return values, duplicate_keys


# ---------------------------------------------------------------------------
# frozen inputs and common active start
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DerivedWarmup:
    active_start: pd.Timestamp
    active_end: pd.Timestamp
    warmup_start: pd.Timestamp
    warmup_sessions: int
    common_eligibility: pd.Timestamp
    per_symbol: Mapping[str, Mapping[str, Any]]


def derive_common_active_start(
    closes: Mapping[str, pd.Series],
    *,
    sma_days: int = SMA_DAYS,
    reversal_lines: int = REVERSAL_LINES,
) -> DerivedWarmup:
    """Derive the shared active start from the frozen closes.

    SMA105 eligibility requires a non-NaN ``sma105`` only; a Close equal to the
    SMA is a valid tie and preserves the existing cash semantics.  3LB
    eligibility requires at least three confirmed lines *and* a nonzero prior
    direction.  The common start is the next common session after every symbol
    is eligible.
    """

    if not closes:
        raise ValueError("no closes supplied")
    calendars = {symbol: pd.DatetimeIndex(series.index) for symbol, series in closes.items()}
    reference = next(iter(calendars.values()))
    for symbol, calendar in calendars.items():
        if not calendar.equals(reference):
            raise ValueError(f"{symbol} calendar differs from the first symbol")
    if reference.has_duplicates or not reference.is_monotonic_increasing:
        raise ValueError("calendar must be unique and increasing")

    per_symbol: dict[str, dict[str, Any]] = {}
    eligible_dates: list[pd.Timestamp] = []
    for symbol, series in closes.items():
        close = series.astype(float)
        sma = close.rolling(sma_days, min_periods=sma_days).mean()
        valid = sma.notna()
        if not valid.any():
            raise ValueError(f"{symbol} has no valid SMA{sma_days}")
        first_sma = pd.Timestamp(valid[valid].index[0])

        line_break = daily_line_break_signals(close, reversal_lines)
        ready = (line_break["confirmed_lines"] >= 3) & (line_break["direction"] != 0)
        if not ready.any():
            raise ValueError(f"{symbol} never reaches three confirmed 3LB lines")
        first_line_break = pd.Timestamp(ready[ready].index[0])

        eligible = max(first_sma, first_line_break)
        eligible_dates.append(eligible)
        per_symbol[symbol] = {
            "first_sma_valid": _date_text(first_sma),
            "first_line_break_ready": _date_text(first_line_break),
            "eligible": _date_text(eligible),
        }

    common_eligibility = max(eligible_dates)
    positions = reference.get_indexer([common_eligibility])
    if positions.size == 0 or positions[0] < 0:
        raise ValueError("common eligibility date is not on the calendar")
    index = int(positions[0])
    if index + 1 >= len(reference):
        raise ValueError("no session remains after common eligibility")
    active_start = pd.Timestamp(reference[index + 1])
    warmup_sessions = index + 1
    return DerivedWarmup(
        active_start=active_start,
        active_end=pd.Timestamp(reference[-1]),
        warmup_start=pd.Timestamp(reference[0]),
        warmup_sessions=int(warmup_sessions),
        common_eligibility=pd.Timestamp(common_eligibility),
        per_symbol=per_symbol,
    )


def load_frozen_inputs(input_dir: str | os.PathLike[str]) -> list[Any]:
    """Load the eight frozen per-symbol inputs through the existing loader."""

    return list(concept_run.load_study_inputs(Path(input_dir)))


def cross_check_active_start(
    inputs: Sequence[Any],
    derived: DerivedWarmup,
    *,
    max_samples: int = MAX_SAMPLES,
) -> dict[str, Any]:
    """Cross-check the independent derivation with the registered methods."""

    try:
        indicator_methods = _indicator_module()
        methods = indicator_methods.methods_for_assets(
            {spec.symbol: spec.close.astype(float) for spec in inputs}
        )
        common = indicator_methods.derive_common_active_start(
            methods,
            expected_asset_count=len(inputs),
        )
    except Exception as exc:
        return {
            "status": "fail",
            "error": _clip(exc),
            "samples": [],
        }
    mismatch = _Mismatch("active_start_cross_check", max_samples)
    if pd.Timestamp(common.active_start) != derived.active_start:
        mismatch.add(
            "active_start",
            "value",
            derived.active_start.strftime("%Y-%m-%d"),
            pd.Timestamp(common.active_start).strftime("%Y-%m-%d"),
        )
    if int(common.warmup_sessions) != derived.warmup_sessions:
        mismatch.add(
            "warmup_sessions",
            "value",
            derived.warmup_sessions,
            common.warmup_sessions,
        )
    if pd.Timestamp(common.calculation_end) != derived.active_end:
        mismatch.add(
            "calculation_end",
            "value",
            derived.active_end.strftime("%Y-%m-%d"),
            pd.Timestamp(common.calculation_end).strftime("%Y-%m-%d"),
        )
    return {
        "status": "fail" if mismatch.count else "pass",
        "mismatches": mismatch.count,
        "samples": mismatch.samples,
        "active_start": pd.Timestamp(common.active_start).strftime("%Y-%m-%d"),
        "warmup_sessions": int(common.warmup_sessions),
    }


# ---------------------------------------------------------------------------
# in-memory reference study
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReferenceCase:
    case_id: str
    symbol: str
    logical: str
    kind: str
    label: str
    visibility: str
    ex_post: bool
    base_case_id: str | None
    fixed_target: float | None
    calibration_achieved: float | None
    positions: pd.DataFrame
    decisions: pd.DataFrame
    fills: pd.DataFrame
    result: Any
    indicator_frames: Mapping[str, pd.DataFrame] = field(default_factory=dict)

    @property
    def equity(self) -> pd.Series:
        return self.result.equity

    @property
    def performance(self) -> pd.Series:
        return self.result.performance


@dataclass(frozen=True)
class ReferenceStudy:
    active_start: pd.Timestamp
    active_end: pd.Timestamp
    warmup_start: pd.Timestamp
    warmup_sessions: int
    common_eligibility: pd.Timestamp
    inputs: Mapping[str, Any]
    cases: Mapping[str, ReferenceCase]
    case_order: tuple[str, ...]

    def by_symbol(self, symbol: str) -> list[ReferenceCase]:
        return [self.cases[key] for key in self.case_order if self.cases[key].symbol == symbol]


def _reference_metrics(case: ReferenceCase) -> dict[str, float]:
    from ..analysis.metrics import raw_ffn_stats, stat_value

    stats = raw_ffn_stats(case.result.performance)
    equity = case.result.equity.astype(float)
    elapsed_days = max(1, int((equity.index[-1] - equity.index[0]).days))
    annualization = 365.25 / elapsed_days
    average_nav = float(equity.mean())
    if case.fills.empty:
        fill_notional = 0.0
        fee_total = 0.0
        slippage_total = 0.0
    else:
        fill_notional = float(case.fills["notional"].astype(float).sum())
        fee_total = float(case.fills["fee"].astype(float).sum())
        slippage_total = float(case.fills["slippage"].astype(float).sum())
    return {
        "total_return": stat_value(stats, "total_return"),
        "cagr": stat_value(stats, "cagr"),
        "max_drawdown": stat_value(stats, "max_drawdown"),
        "sharpe": stat_value(stats, "daily_sharpe"),
        "volatility": stat_value(stats, "daily_vol"),
        "calmar": stat_value(stats, "calmar"),
        "avg_exposure": float(case.positions["actual_weight"].astype(float).mean()),
        "turnover": (
            fill_notional / average_nav * annualization if average_nav else float("nan")
        ),
        "cost_total": fee_total + slippage_total,
        "final_equity": float(equity.iloc[-1]),
        "final_performance": float(case.result.performance.iloc[-1]),
        "trade_count": int(len(case.fills)),
        "buy_count": int((case.fills["side"] == "buy").sum()) if len(case.fills) else 0,
        "sell_count": int((case.fills["side"] == "sell").sum()) if len(case.fills) else 0,
        "fee_total": fee_total,
        "slippage_total": slippage_total,
    }


def _engine_case(
    symbol: str,
    logical: str,
    kind: str,
    active_close: pd.Series,
    fixed_target: float | None,
    *,
    visibility: str,
    ex_post: bool,
    base_case_id: str | None,
    calibration_achieved: float | None = None,
) -> ReferenceCase:
    payload = concept_engine.run_case(
        symbol,
        active_close,
        kind,
        fixed_target=fixed_target,
    )
    definition = case_definition(logical)
    return ReferenceCase(
        case_id=f"{symbol}__{logical}",
        symbol=symbol,
        logical=logical,
        kind=str(kind),
        label=definition.label,
        visibility=visibility,
        ex_post=ex_post,
        base_case_id=base_case_id,
        fixed_target=fixed_target,
        calibration_achieved=calibration_achieved,
        positions=payload["positions"],
        decisions=payload["decisions"],
        fills=payload["fills"],
        result=payload["result"],
    )


def build_reference_study(
    inputs: Sequence[Any],
    *,
    warmup: WarmupPolicy | None = None,
    config: CarryoverConfig | None = None,
    include_private: bool = True,
    active_start: Any | None = None,
    active_end: Any | None = None,
    case_ids: Sequence[str] | None = None,
    public_case_ids: Sequence[str] | None = None,
) -> ReferenceStudy:
    """Execute the independent in-memory reference for the selected cases.

    The default selection is the archived 7+2 case set.  Pass
    ``case_ids=carryover.FUTURE_DEFAULT_CASE_IDS`` for the future six-public
    plus two-private set; ``public_case_ids`` must match the selection's
    registry-derived public cases when supplied.
    """

    selection = resolve_case_selection(case_ids, public_case_ids)
    settings = config or CarryoverConfig()
    settings.assert_study_costs()
    closes = {spec.symbol: spec.close.astype(float) for spec in inputs}
    derivation = derive_common_active_start(closes)
    if active_start is not None and pd.Timestamp(active_start) != derivation.active_start:
        raise ValueError(
            "supplied active_start differs from the independently derived start: "
            f"{pd.Timestamp(active_start).date()} != {derivation.active_start.date()}"
        )
    if active_end is not None and pd.Timestamp(active_end) != derivation.active_end:
        raise ValueError(
            "supplied active_end differs from the frozen input end: "
            f"{pd.Timestamp(active_end).date()} != {derivation.active_end.date()}"
        )

    if warmup is None:
        warmup = WarmupPolicy(
            approved=True,
            source="frozen 20261129-0005/source_snapshot",
            price_basis="yahoo_auto_adjusted_ohlc close",
            start=derivation.warmup_start,
            approved_by="verifier reference",
            active_start=derivation.active_start,
            line_break_initialization=FIRST_REFERENCE_CLOSE_BASELINE,
            note="independent verifier reference; no fetch or blending",
        )

    logicals = list(selection.case_ids)
    if not include_private:
        logicals = [
            item for item in logicals if item in selection.public_case_ids
        ]

    cases: dict[str, ReferenceCase] = {}
    order: list[str] = []
    for spec in inputs:
        symbol = spec.symbol
        active_close = spec.close.loc[
            (spec.close.index >= derivation.active_start)
            & (spec.close.index <= derivation.active_end)
        ].astype(float)
        per_symbol: dict[str, ReferenceCase] = {}
        for logical in logicals:
            definition = case_definition(logical)
            kind = KIND_BY_LOGICAL.get(logical, definition.kind)
            fixed_target: float | None = None
            calibration_achieved: float | None = None
            base_case_id: str | None = None
            if logical == "FIX80":
                fixed_target = concept_engine.DEFAULT_FIXED_TARGET
            elif logical in {"FIXMATCH_TREND2", "FIXMATCH_CONTRA2"}:
                base_logical = (
                    "TREND2" if logical == "FIXMATCH_TREND2" else "CONTRA2"
                )
                base = per_symbol[base_logical]
                desired = float(base.positions["actual_weight"].astype(float).mean())
                calibration = concept_engine.calibrate(symbol, active_close, desired)
                fixed_target = float(calibration["target"])
                calibration_achieved = float(calibration["achieved"])
                base_case_id = base.case_id
            if logical in CARRYOVER_CASE_IDS:
                result: CarryoverCaseResult = run_carryover_case(
                    logical,
                    spec.close.astype(float),
                    active_close,
                    warmup=warmup,
                    config=settings,
                )
                reference = ReferenceCase(
                    case_id=f"{symbol}__{logical}",
                    symbol=symbol,
                    logical=logical,
                    kind=result.case.kind,
                    label=result.case.label,
                    visibility=definition.visibility,
                    ex_post=definition.ex_post,
                    base_case_id=definition.base_case_id,
                    fixed_target=None,
                    calibration_achieved=None,
                    positions=result.positions,
                    decisions=result.decisions,
                    fills=result.fills,
                    result=result.result,
                    indicator_frames=result.indicator_frames(),
                )
            else:
                reference = _engine_case(
                    symbol,
                    logical,
                    kind,
                    active_close,
                    fixed_target,
                    visibility=definition.visibility,
                    ex_post=definition.ex_post,
                    base_case_id=base_case_id,
                    calibration_achieved=calibration_achieved,
                )
            per_symbol[logical] = reference
            cases[reference.case_id] = reference
            order.append(reference.case_id)

    return ReferenceStudy(
        active_start=derivation.active_start,
        active_end=derivation.active_end,
        warmup_start=derivation.warmup_start,
        warmup_sessions=derivation.warmup_sessions,
        common_eligibility=derivation.common_eligibility,
        inputs={spec.symbol: spec for spec in inputs},
        cases=cases,
        case_order=tuple(order),
    )


# ---------------------------------------------------------------------------
# canonical input fingerprint
# ---------------------------------------------------------------------------


def _normalized_case_universe(
    selection: CaseSelection | None = None,
) -> dict[str, Any]:
    if selection is None:
        selection = resolve_case_selection()
    return selection.universe()


def input_fingerprint_payload(metadata: Mapping[str, Any]) -> dict[str, Any]:
    """Payload agreed with the pipeline owner for fingerprint replay."""

    def sorted_map(key: str) -> dict[str, Any]:
        value = metadata.get(key)
        if not isinstance(value, Mapping):
            return {}
        return {str(name): value[name] for name in sorted(value)}

    universe = metadata.get("case_universe")
    if not isinstance(universe, Mapping):
        universe = {}
    normalized_universe = {
        "cases_per_asset": int(universe.get("cases_per_asset") or 0),
        "public": list(universe.get("public") or []),
        "private": list(universe.get("private") or []),
        "excluded": list(universe.get("excluded") or []),
    }
    return {
        "strategy_id": metadata.get("strategy_id"),
        "revision": metadata.get("revision"),
        "active_start": metadata.get("active_start"),
        "active_end": metadata.get("active_end"),
        "warmup_start": metadata.get("warmup_start"),
        "warmup_sessions": metadata.get("warmup_sessions"),
        "case_universe": normalized_universe,
        "input_sha256": sorted_map("input_sha256"),
        "input_rows": sorted_map("input_rows"),
        "calendar_sha256": sorted_map("calendar_sha256"),
        "source_run_key": metadata.get("source_run_key"),
        "source_manifest_sha256": metadata.get("source_manifest_sha256"),
        "source_snapshot_tree_sha256": metadata.get("source_snapshot_tree_sha256"),
        "code_files_sha256": sorted_map("code_files_sha256"),
        "dependency_versions": sorted_map("dependency_versions"),
        "initial_settings": metadata.get("initial_settings"),
    }


def recompute_input_fingerprint(metadata: Mapping[str, Any]) -> str:
    return sha256_text(canonical_json(input_fingerprint_payload(metadata)))


# ---------------------------------------------------------------------------
# schema / OPT01 / OPT04 / value-storage checks
# ---------------------------------------------------------------------------


def _verify_schema(
    report: _Report,
    connection: sqlite3.Connection,
    *,
    max_samples: int,
) -> None:
    tables = set(_table_names(connection))
    views = _table_names(connection, "view")

    version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    if version == SCHEMA_VERSION:
        report.passed(
            "schema_version",
            {"user_version": SCHEMA_VERSION},
            {"user_version": version},
            "The Run uses the approved schema version 3.",
        )
    else:
        report.failed(
            "schema_version",
            {"user_version": SCHEMA_VERSION},
            {"user_version": version},
            "The Run must use schema version 3.",
        )

    if not views:
        report.passed(
            "zero_views",
            {"views": 0},
            {"views": 0},
            "Schema v3 forbids SQLite views.",
        )
    else:
        report.failed(
            "zero_views",
            {"views": 0},
            {"views": len(views), "names": views[:max_samples]},
            "Schema v3 forbids SQLite views; readers use physical tables.",
        )

    missing = sorted(set(REQUIRED_TABLES) - tables)
    if not missing:
        report.passed(
            "required_tables",
            {"tables": list(REQUIRED_TABLES)},
            {"present": len(REQUIRED_TABLES)},
            "All canonical schema v3 tables are present.",
        )
    else:
        report.failed(
            "required_tables",
            {"tables": list(REQUIRED_TABLES)},
            {"missing": missing},
            "The Run is missing canonical schema v3 tables.",
        )

    forbidden = sorted(tables & set(FORBIDDEN_TABLES))
    if not forbidden:
        report.passed(
            "no_legacy_schema",
            {"legacy_or_value_tables": 0},
            {"legacy_or_value_tables": 0},
            "No legacy tables, dense holdings or indicator value/EAV tables exist.",
        )
    else:
        report.failed(
            "no_legacy_schema",
            {"legacy_or_value_tables": 0},
            {"present": forbidden[:max_samples]},
            "Obsolete or value-storage tables are forbidden in the schema v3 Run.",
        )

    indicator_present = {name for name in INDICATOR_TABLES if name in tables}
    if indicator_present and indicator_present != set(INDICATOR_TABLES):
        report.failed(
            "indicator_metadata_pair",
            {"tables": list(INDICATOR_TABLES)},
            {"present": sorted(indicator_present)},
            "Indicator metadata tables must be created together or not at all.",
        )
    else:
        report.passed(
            "indicator_metadata_pair",
            {"tables": list(INDICATOR_TABLES)},
            {"present": sorted(indicator_present)},
            "Indicator metadata tables are paired (or both absent).",
        )

    integrity = connection.execute("PRAGMA integrity_check").fetchone()
    integrity_ok = bool(integrity) and str(integrity[0]) == "ok"
    if integrity_ok:
        report.passed(
            "sqlite_integrity",
            {"integrity_check": "ok"},
            {"integrity_check": "ok"},
            "SQLite integrity_check passed.",
        )
    else:
        report.failed(
            "sqlite_integrity",
            {"integrity_check": "ok"},
            {"integrity_check": None if integrity is None else integrity[0]},
            "SQLite integrity_check failed.",
        )

    fk_rows = connection.execute("PRAGMA foreign_key_check").fetchall()
    if not fk_rows:
        report.passed(
            "foreign_keys",
            {"foreign_key_violations": 0},
            {"foreign_key_violations": 0},
            "PRAGMA foreign_key_check returned no violations.",
        )
    else:
        report.failed(
            "foreign_keys",
            {"foreign_key_violations": 0},
            {"foreign_key_violations": len(fk_rows)},
            "Foreign-key violations exist.",
        )

    integer_columns = (
        ("cases", "case_pk"),
        ("assets", "asset_pk"),
        ("case_assets", "case_pk"),
        ("case_assets", "asset_pk"),
        ("input_prices", "asset_pk"),
        ("case_state", "case_pk"),
        ("asset_holdings", "case_pk"),
        ("asset_holdings", "asset_pk"),
        ("decisions", "case_pk"),
        ("decisions", "decision_id"),
        ("decision_targets", "case_pk"),
        ("decision_targets", "decision_id"),
        ("decision_targets", "asset_pk"),
        ("fills", "case_pk"),
        ("fills", "fill_id"),
        ("fills", "asset_pk"),
        ("case_benchmarks", "case_pk"),
        ("case_benchmarks", "benchmark_case_pk"),
    )
    identity = _Mismatch("integer_identity_opt01", max_samples)
    for table, column in integer_columns:
        if table not in tables:
            identity.add(table, column, "table present", "missing")
            continue
        types = _column_types(connection, table)
        declared = types.get(column)
        if declared is None:
            identity.add(table, column, "INTEGER column", "missing")
            continue
        if "INT" not in declared:
            identity.add(table, column, "INTEGER", declared)
        bad = connection.execute(
            f"SELECT COUNT(*) FROM {_quote(table)} "
            f"WHERE typeof({_quote(column)}) <> 'integer'"
        ).fetchone()[0]
        if int(bad):
            identity.add(table, column, "all rows integer", int(bad))
    if "asset_holdings" in tables and "target_weight" in _column_names(
        connection, "asset_holdings"
    ):
        identity.add(
            "asset_holdings",
            "target_weight",
            "absent (decision_targets owns targets)",
            "present",
        )
    identity.finish(
        report,
        expected={"integer_keys": "INTEGER storage; no holdings target_weight"},
        evidence="OPT01 physical INTEGER keys; OPT03 target_weight is not a holdings column.",
    )

    indexes = {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='index' "
            "AND name NOT LIKE 'sqlite_autoindex%'"
        )
    }
    missing_indexes = sorted(set(REQUIRED_INDEXES) - indexes)
    forbidden_indexes: list[str] = []
    index_columns: dict[str, tuple[str, ...]] = {}
    for table in tables:
        for row in connection.execute(f"PRAGMA index_list({_quote(table)})"):
            name = str(row[1])
            if name.startswith("sqlite_autoindex"):
                continue
            columns = tuple(
                str(info[2])
                for info in connection.execute(
                    f"PRAGMA index_info({_quote(name)})"
                )
            )
            index_columns[f"{table}:{name}"] = columns
    seen: dict[tuple[str, tuple[str, ...]], str] = {}
    duplicate_indexes: list[str] = []
    for qualified, columns in index_columns.items():
        table, _, name = qualified.partition(":")
        key = (table, columns)
        if key in seen:
            duplicate_indexes.append(name)
        else:
            seen[key] = name
    if missing_indexes:
        forbidden_indexes.extend(missing_indexes)
    if duplicate_indexes:
        forbidden_indexes.extend(duplicate_indexes)
    if forbidden_indexes:
        report.failed(
            "indexes_opt04",
            {
                "required_indexes": list(REQUIRED_INDEXES),
                "duplicate_indexes": 0,
            },
            {
                "missing": missing_indexes,
                "duplicate": duplicate_indexes[:max_samples],
            },
            "OPT04: required indexes present and no duplicate column indexes.",
        )
    else:
        report.passed(
            "indexes_opt04",
            {
                "required_indexes": list(REQUIRED_INDEXES),
                "duplicate_indexes": 0,
            },
            {"indexes": sorted(index_columns)},
            "OPT04: required indexes present; no duplicate index column sets.",
        )


def verify_opt08_query_plans(
    connection: sqlite3.Connection,
    *,
    max_samples: int = MAX_SAMPLES,
) -> dict[str, Any]:
    """Structural OPT08 check: key access paths use declared indexes."""

    mismatch = _Mismatch("opt08_query_plans", max_samples)
    cases = [
        (
            "case_state",
            "SELECT * FROM case_state WHERE case_pk = ? ORDER BY timestamp",
            (1,),
            "case_state",
        ),
        (
            "decisions",
            "SELECT * FROM decisions WHERE case_pk = ? ORDER BY timestamp, decision_id",
            (1,),
            "decisions",
        ),
        (
            "fills",
            "SELECT * FROM fills WHERE case_pk = ? ORDER BY timestamp, fill_id",
            (1,),
            "fills",
        ),
    ]
    plans: dict[str, list[str]] = {}
    for name, sql, params, table in cases:
        rows = list(connection.execute("EXPLAIN QUERY PLAN " + sql, params))
        detail = [str(row[-1]) for row in rows]
        plans[name] = detail[:8]
        joined = " ".join(detail).upper()
        if f"SCAN {table.upper()}" in joined and "USING" not in joined:
            mismatch.add(name, "plan", f"indexed lookup on {table}", detail[:3])
    mismatch.finish(
        _Report(),  # discarded; the caller records the bounded result
        expected={"key_lookups": "indexed"},
        evidence="OPT08 structural plan audit only; no timing benchmark is claimed.",
    )
    return {"status": "fail" if mismatch.count else "pass", "plans": plans}


# ---------------------------------------------------------------------------
# metadata
# ---------------------------------------------------------------------------


def _metadata_case_universe(metadata: Mapping[str, Any]) -> dict[str, Any]:
    universe = metadata.get("case_universe")
    if not isinstance(universe, Mapping):
        return {}
    return {
        "cases_per_asset": universe.get("cases_per_asset"),
        "public": list(universe.get("public") or []),
        "private": list(universe.get("private") or []),
        "excluded": list(universe.get("excluded") or []),
    }


def _verify_metadata(
    report: _Report,
    metadata: Mapping[str, Any],
    *,
    derived: DerivedWarmup,
    inputs: Sequence[Any],
    max_samples: int,
    selection: CaseSelection | None = None,
) -> None:
    missing = [key for key in REQUIRED_METADATA_KEYS if key not in metadata]
    if missing:
        report.failed(
            "run_metadata_required",
            {"required_keys": list(REQUIRED_METADATA_KEYS)},
            {"missing": missing[:max_samples]},
            "Required run_metadata keys are missing.",
        )
    else:
        report.passed(
            "run_metadata_required",
            {"required_keys": len(REQUIRED_METADATA_KEYS)},
            {"present": len(REQUIRED_METADATA_KEYS)},
            "All agreed run_metadata keys are present.",
        )

    mismatch = _Mismatch("run_metadata_values", max_samples)
    if metadata.get("schema_version") != SCHEMA_VERSION:
        mismatch.add("schema_version", "value", SCHEMA_VERSION, metadata.get("schema_version"))
    if str(metadata.get("contract_version")) != "2.1":
        mismatch.add("contract_version", "value", "2.1", metadata.get("contract_version"))
    if str(metadata.get("execution_status")) != "completed":
        mismatch.add("execution_status", "value", "completed", metadata.get("execution_status"))
    if int(metadata.get("warmup_sessions") or -1) != derived.warmup_sessions:
        mismatch.add(
            "warmup_sessions",
            "value",
            derived.warmup_sessions,
            metadata.get("warmup_sessions"),
        )
    if str(metadata.get("active_start")) != _date_text(derived.active_start):
        mismatch.add(
            "active_start",
            "value",
            _date_text(derived.active_start),
            metadata.get("active_start"),
        )
    if str(metadata.get("active_end")) != _date_text(derived.active_end):
        mismatch.add(
            "active_end",
            "value",
            _date_text(derived.active_end),
            metadata.get("active_end"),
        )
    if str(metadata.get("warmup_start")) != _date_text(derived.warmup_start):
        mismatch.add(
            "warmup_start",
            "value",
            _date_text(derived.warmup_start),
            metadata.get("warmup_start"),
        )
    if not _num_equal(metadata.get("one_way_cost_bps"), STUDY_ONE_WAY_COST_BPS):
        mismatch.add(
            "one_way_cost_bps",
            "value",
            STUDY_ONE_WAY_COST_BPS,
            metadata.get("one_way_cost_bps"),
        )
    if not str(metadata.get("calibration_basis") or "").strip():
        mismatch.add("calibration_basis", "non_empty", True, metadata.get("calibration_basis"))
    expected_source_run_key = "gold_trend_research/r01/20261129-0005"
    if str(metadata.get("source_run_key")) != expected_source_run_key:
        mismatch.add(
            "source_run_key",
            "value",
            expected_source_run_key,
            metadata.get("source_run_key"),
        )
    for key in (
        "strategy_id",
        "revision",
        "run_key",
        "code_sha",
        "dirty_source_hash",
        "source_basis",
        "price_basis",
        "calendar",
        "timezone",
        "input_fingerprint",
        "source_manifest_sha256",
        "source_snapshot_tree_sha256",
    ):
        if not str(metadata.get(key) or "").strip():
            mismatch.add(key, "non_empty", True, metadata.get(key))
    for key in ("dependency_versions", "code_files_sha256", "input_sha256", "input_rows", "calendar_sha256"):
        if not isinstance(metadata.get(key), Mapping) or not metadata.get(key):
            mismatch.add(key, "type", "non-empty JSON object", type(metadata.get(key)).__name__)
    if not isinstance(metadata.get("initial_settings"), Mapping):
        mismatch.add("initial_settings", "type", "JSON object", type(metadata.get("initial_settings")).__name__)
    if not isinstance(metadata.get("fee_slippage_flow_timing"), Mapping):
        mismatch.add("fee_slippage_flow_timing", "type", "JSON object", type(metadata.get("fee_slippage_flow_timing")).__name__)
    if not isinstance(metadata.get("metric_definition"), Mapping):
        mismatch.add("metric_definition", "type", "JSON object", type(metadata.get("metric_definition")).__name__)

    universe = _metadata_case_universe(metadata)
    expected_universe = _normalized_case_universe(selection)
    for key in ("public", "private", "excluded"):
        if list(universe.get(key) or []) != expected_universe[key]:
            mismatch.add(
                f"case_universe.{key}",
                "value",
                expected_universe[key],
                universe.get(key),
            )
    if universe.get("cases_per_asset") != expected_universe["cases_per_asset"]:
        mismatch.add(
            "case_universe.cases_per_asset",
            "value",
            expected_universe["cases_per_asset"],
            universe.get("cases_per_asset"),
        )

    for symbol in (spec.symbol for spec in inputs):
        input_sha = metadata.get("input_sha256")
        rows = metadata.get("input_rows")
        calendar = metadata.get("calendar_sha256")
        spec = next(item for item in inputs if item.symbol == symbol)
        if not isinstance(input_sha, Mapping) or input_sha.get(symbol) != spec.sha256:
            mismatch.add(
                f"input_sha256.{symbol}",
                "value",
                spec.sha256,
                input_sha.get(symbol) if isinstance(input_sha, Mapping) else input_sha,
            )
        try:
            stored_rows = int(rows.get(symbol, -1))
        except (AttributeError, TypeError, ValueError):
            stored_rows = None
        if stored_rows != int(spec.rows):
            mismatch.add(
                f"input_rows.{symbol}",
                "value",
                int(spec.rows),
                rows.get(symbol) if isinstance(rows, Mapping) else rows,
            )
        if not isinstance(calendar, Mapping) or calendar.get(symbol) != calendar_sha256(
            spec.calendar
        ):
            mismatch.add(
                f"calendar_sha256.{symbol}",
                "value",
                calendar_sha256(spec.calendar),
                calendar.get(symbol) if isinstance(calendar, Mapping) else calendar,
            )

    fingerprint = str(metadata.get("input_fingerprint") or "")
    recomputed = recompute_input_fingerprint(metadata)
    if fingerprint != recomputed:
        mismatch.add(
            "input_fingerprint",
            "value",
            recomputed,
            fingerprint,
            detail="canonical payload replay",
        )

    forbidden_self_hash = [
        key
        for key in metadata
        if key not in {"input_fingerprint", "dirty_source_hash", "source_manifest_sha256", "source_snapshot_tree_sha256"}
        and "sha256" not in key
        and "hash" in key.lower()
        and "source" not in key.lower()
        and "input" not in key.lower()
        and "code" not in key.lower()
    ]
    for key in forbidden_self_hash:
        mismatch.add(key, "self_hash", "not stored in run_metadata", "present")

    mismatch.finish(
        report,
        expected={
            "schema_version": 3,
            "contract_version": "2.1",
            "active_start": _date_text(derived.active_start),
            "warmup_sessions": derived.warmup_sessions,
            "one_way_cost_bps": STUDY_ONE_WAY_COST_BPS,
            "case_universe": expected_universe,
        },
        evidence="Metadata values, warmup/active derivation, case set, costs, per-symbol input/calendar hashes and fingerprint replay agree.",
    )


# ---------------------------------------------------------------------------
# input prices, calendars and source immutability
# ---------------------------------------------------------------------------


def _load_db_prices(connection: sqlite3.Connection) -> dict[str, pd.DataFrame]:
    rows = list(
        connection.execute(
            "SELECT a.symbol, p.timestamp, p.close, p.open, p.high, p.low, p.volume "
            "FROM input_prices p JOIN assets a USING(asset_pk) "
            "ORDER BY a.symbol, p.timestamp"
        )
    )
    frames: dict[str, pd.DataFrame] = {}
    for row in rows:
        symbol = str(row["symbol"])
        frames.setdefault(symbol, []).append(dict(row))
    return {
        symbol: pd.DataFrame(items).set_index("timestamp")
        for symbol, items in frames.items()
    }


def _verify_inputs(
    report: _Report,
    connection: sqlite3.Connection,
    metadata: Mapping[str, Any],
    inputs: Sequence[Any],
    *,
    derived: DerivedWarmup,
    max_samples: int,
) -> None:
    assets = list(
        connection.execute(
            "SELECT asset_pk, asset_id, symbol, market, currency, source, "
            "source_symbol, price_basis, calendar FROM assets ORDER BY symbol"
        )
    )
    symbols = [str(row["symbol"]) for row in assets]
    expected_symbols = [spec.symbol for spec in inputs]
    if symbols != sorted(expected_symbols):
        report.failed(
            "input_assets",
            {"symbols": sorted(expected_symbols)},
            {"symbols": symbols[:max_samples]},
            "Asset dimension must contain exactly the study symbols.",
        )
    else:
        report.passed(
            "input_assets",
            {"symbols": sorted(expected_symbols)},
            {"symbols": len(symbols)},
            "Asset dimension matches the frozen study symbols.",
        )

    asset_mismatch = _Mismatch("asset_price_basis_calendar", max_samples)
    for row in assets:
        symbol = str(row["symbol"])
        if str(row["source_symbol"]) != symbol:
            asset_mismatch.add(symbol, "source_symbol", symbol, row["source_symbol"])
        if str(row["currency"]) != "USD":
            asset_mismatch.add(symbol, "currency", "USD", row["currency"])
        if not str(row["source"] or "").strip():
            asset_mismatch.add(symbol, "source", "non-empty", row["source"])
        if not str(row["price_basis"] or "").strip():
            asset_mismatch.add(symbol, "price_basis", "non-empty", row["price_basis"])
        if not str(row["calendar"] or "").strip():
            asset_mismatch.add(symbol, "calendar", "non-empty", row["calendar"])
        if metadata.get("calendar") and str(row["calendar"]) != str(metadata["calendar"]):
            asset_mismatch.add(
                symbol, "calendar", metadata["calendar"], row["calendar"]
            )
    asset_mismatch.finish(
        report,
        expected={"assets": "explicit source/price basis/calendar metadata"},
        evidence="Asset metadata identifies the approved source, price basis and exchange calendar.",
    )

    db_prices = _load_db_prices(connection)
    mismatch = _Mismatch("input_prices_replay", max_samples)
    calendar_mismatch = _Mismatch("input_calendar", max_samples)
    calendar_signatures: dict[str, tuple[str, ...]] = {}
    for spec in inputs:
        frame = db_prices.get(spec.symbol)
        if frame is None:
            mismatch.add(spec.symbol, "prices", "present", "missing")
            continue
        stored_index = pd.DatetimeIndex(pd.to_datetime(frame.index))
        expected_index = pd.DatetimeIndex(spec.calendar)
        if not stored_index.equals(expected_index):
            calendar_mismatch.add(
                spec.symbol,
                "timestamps",
                f"{len(expected_index)} frozen sessions",
                f"{len(stored_index)} stored sessions",
            )
        calendar_signatures[spec.symbol] = tuple(
            timestamp.strftime("%Y-%m-%d") for timestamp in expected_index
        )
        if len(frame) != len(spec.prices):
            mismatch.add(spec.symbol, "rows", len(spec.prices), len(frame))
            continue
        for column, source_column in (
            ("close", "Close"),
            ("open", "Open"),
            ("high", "High"),
            ("low", "Low"),
            ("volume", "Volume"),
        ):
            if source_column not in spec.prices.columns:
                continue
            expected = pd.to_numeric(spec.prices[source_column], errors="coerce").to_numpy(
                dtype=float
            )
            if column not in frame.columns:
                mismatch.add(spec.symbol, column, "column present", "missing")
                continue
            actual = pd.to_numeric(frame[column], errors="coerce").to_numpy(dtype=float)
            if not np.allclose(
                expected,
                actual,
                rtol=NUMERIC_REL_TOL,
                atol=NUMERIC_ABS_TOL,
                equal_nan=True,
            ):
                difference = np.nanmax(np.abs(expected - actual))
                mismatch.add(
                    spec.symbol,
                    column,
                    "frozen source value",
                    f"max_abs_diff={difference}",
                )
    if len(set(calendar_signatures.values())) > 1:
        calendar_mismatch.add(
            "calendar",
            "identical across symbols",
            "one shared calendar",
            f"{len(set(calendar_signatures.values()))} distinct calendars",
        )
    mismatch.finish(
        report,
        expected={"input_prices": "exact frozen OHLCV replay"},
        evidence="Stored input_prices match the frozen source snapshot for every symbol.",
    )
    calendar_mismatch.finish(
        report,
        expected={"calendar": "identical frozen study calendar"},
        evidence="Stored input calendar matches the frozen source calendar and is shared by all assets.",
    )

    # source_files -> actual files
    source_mismatch = _Mismatch("source_files_manifest", max_samples)
    rows = list(
        connection.execute(
            "SELECT source_id, locator, role, sha256, bytes, rows FROM source_files"
        )
    )
    for row in rows:
        locator = Path(str(row["locator"]))
        if not locator.is_absolute():
            candidates = (
                Path.cwd() / locator,
                Path(__file__).resolve().parents[3] / locator,
            )
        else:
            candidates = (locator,)
        locator = next(
            (candidate for candidate in candidates if candidate.is_file()),
            candidates[0],
        )
        if not locator.is_file():
            source_mismatch.add(
                str(row["source_id"]), "locator", "existing file", str(row["locator"])
            )
            continue
        digest = sha256_file(locator)
        if digest != str(row["sha256"]):
            source_mismatch.add(
                str(row["source_id"]), "sha256", row["sha256"], digest
            )
        if int(row["bytes"] or -1) != int(locator.stat().st_size):
            source_mismatch.add(
                str(row["source_id"]), "bytes", row["bytes"], locator.stat().st_size
            )
    if not rows:
        source_mismatch.add("source_files", "rows", ">0", 0)
    source_mismatch.finish(
        report,
        expected={"source_files": "recorded locator/sha256/bytes match disk"},
        evidence="source_files provenance references existing immutable files with matching hashes and sizes.",
    )


def _snapshot_tree_sha(entries: Sequence[tuple[str, str]]) -> str:
    payload = "".join(f"{relative}\0{sha}\n" for relative, sha in sorted(entries))
    return sha256_text(payload)


def verify_source_snapshot(
    source_run_dir: str | os.PathLike[str],
    *,
    expected_tree_sha: str | None = None,
    expected_manifest_sha: str | None = None,
) -> dict[str, Any]:
    """Read-only frozen snapshot audit without importing the pipeline helper."""

    root = Path(source_run_dir)
    snapshot_dir = root / "source_snapshot"
    manifest_path = root / "manifest.json"
    if not snapshot_dir.is_dir() or not manifest_path.is_file():
        return {"ok": False, "error": "snapshot or manifest missing"}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected_files = {
        str(item.get("path")): {
            "sha256": str(item.get("sha256") or ""),
            "bytes": int(item.get("bytes") or 0),
        }
        for item in (manifest.get("source_snapshot") or {}).get("files") or []
    }
    actual_paths = sorted(
        path.relative_to(snapshot_dir).as_posix()
        for path in snapshot_dir.rglob("*")
        if path.is_file()
    )
    if set(actual_paths) != set(expected_files):
        return {
            "ok": False,
            "error": "snapshot file set differs from manifest",
            "missing": sorted(set(expected_files) - set(actual_paths))[:MAX_SAMPLES],
            "extra": sorted(set(actual_paths) - set(expected_files))[:MAX_SAMPLES],
        }
    entries: list[tuple[str, str]] = []
    for relative in actual_paths:
        digest = sha256_file(snapshot_dir / relative)
        if digest != expected_files[relative]["sha256"]:
            return {"ok": False, "error": f"hash mismatch: {relative}"}
        size = (snapshot_dir / relative).stat().st_size
        if size != expected_files[relative]["bytes"]:
            return {"ok": False, "error": f"size mismatch: {relative}"}
        entries.append((relative, digest))
    tree_sha = _snapshot_tree_sha(entries)
    manifest_sha = sha256_file(manifest_path)
    if expected_tree_sha and expected_tree_sha != tree_sha:
        return {
            "ok": False,
            "error": "tree hash differs from metadata",
            "expected": expected_tree_sha,
            "actual": tree_sha,
        }
    if expected_manifest_sha and expected_manifest_sha != manifest_sha:
        return {
            "ok": False,
            "error": "manifest hash differs from metadata",
            "expected": expected_manifest_sha,
            "actual": manifest_sha,
        }
    return {
        "ok": True,
        "tree_sha256": tree_sha,
        "manifest_sha256": manifest_sha,
        "files": len(entries),
    }


def _snapshot_paths(paths: Iterable[Path]) -> dict[str, dict[str, Any]]:
    snapshot: dict[str, dict[str, Any]] = {}
    for path in paths:
        if path.is_file():
            snapshot[str(path)] = {
                "sha256": sha256_file(path),
                "bytes": path.stat().st_size,
                "mtime_ns": path.stat().st_mtime_ns,
            }
    return snapshot


# ---------------------------------------------------------------------------
# case set, identity, paths and benchmarks
# ---------------------------------------------------------------------------


def _load_cases(connection: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    rows = list(connection.execute("SELECT * FROM cases ORDER BY case_pk"))
    result: dict[str, dict[str, Any]] = {}
    for row in rows:
        record = dict(row)
        parameters, error, _duplicates = _json_load(record.get("parameters_json"))
        record["parameters"] = parameters if not error else {}
        record["parameters_error"] = error
        metrics, metrics_error, _duplicates = _json_load(record.get("metrics_json"))
        record["metrics"] = metrics if not metrics_error else {}
        record["metrics_error"] = metrics_error
        result[str(record["case_id"])] = record
    return result


def _load_assets(connection: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    return {
        str(row["asset_id"]): dict(row)
        for row in connection.execute("SELECT * FROM assets ORDER BY asset_pk")
    }


def _normalize_base(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text.split("__", 1)[1] if "__" in text else text


def _verify_case_indexes(
    cases: Mapping[str, Mapping[str, Any]],
    expected_symbols: Sequence[str],
    mismatch: _Mismatch,
    *,
    selection: CaseSelection | None = None,
) -> None:
    """Check the approved globally deterministic per-asset case indices.

    The default allocation is ``carryover.study_case_index``: the symbol
    position in the study order times nine plus the logical position, offset by
    one.  Indices are therefore globally unique over the 72-case study
    (``QQQ__BH`` is 10), not per-asset 0..8.  A future selection uses
    ``carryover.future_case_index`` with eight cases per asset (64 total).
    Every asset must still carry its own distinct indices.  Comparing against
    the shared allocation function keeps the verifier aligned with the writer
    without relaxing the exact-value check: any other index fails.
    """

    if selection is None:
        selection = resolve_case_selection()
    logicals = selection.case_ids
    approved_symbols = [
        symbol for symbol in expected_symbols if symbol in STUDY_SYMBOLS
    ]
    expected = {
        f"{symbol}__{logical}": selection.case_index(symbol, logical)
        for symbol in approved_symbols
        for logical in logicals
    }
    upper_bound = len(STUDY_SYMBOLS) * selection.cases_per_asset
    index_owner: dict[int, str] = {}
    per_symbol: dict[str, dict[str, int]] = {
        symbol: {} for symbol in approved_symbols
    }
    for case_id, row in cases.items():
        wanted = expected.get(case_id)
        if wanted is None:
            continue
        params = row.get("parameters")
        if not isinstance(params, Mapping):
            continue
        actual = params.get("case_index")
        if isinstance(actual, bool) or not isinstance(actual, int):
            mismatch.add(case_id, "case_index", wanted, actual)
            continue
        symbol, _separator, logical = case_id.partition("__")
        per_symbol[symbol][logical] = actual
        if actual != wanted:
            mismatch.add(case_id, "case_index", wanted, actual)
        owner = index_owner.get(actual)
        if owner is not None and owner != case_id:
            mismatch.add(
                case_id,
                "case_index.unique",
                "globally unique approved allocation",
                {"index": actual, "also": owner},
            )
        else:
            index_owner[actual] = case_id
        if not 1 <= actual <= upper_bound:
            mismatch.add(
                case_id,
                "case_index.range",
                f"1..{upper_bound}",
                actual,
            )
    for symbol in approved_symbols:
        wanted_by_logical = {
            logical: expected[f"{symbol}__{logical}"]
            for logical in logicals
        }
        actual_by_logical = per_symbol[symbol]
        missing = sorted(
            logical for logical in wanted_by_logical if logical not in actual_by_logical
        )
        if missing or len(actual_by_logical) != selection.cases_per_asset:
            mismatch.add(
                symbol,
                "case_index.asset_set",
                sorted(wanted_by_logical.values()),
                {"missing": missing, "present": len(actual_by_logical)},
            )
        elif actual_by_logical != wanted_by_logical:
            mismatch.add(
                symbol,
                "case_index.asset_set",
                sorted(wanted_by_logical.values()),
                sorted(actual_by_logical.values()),
            )


def _verify_case_set(
    report: _Report,
    connection: sqlite3.Connection,
    metadata: Mapping[str, Any],
    *,
    expected_symbols: Sequence[str],
    reference: ReferenceStudy | None,
    max_samples: int,
    selection: CaseSelection | None = None,
) -> dict[str, dict[str, Any]]:
    if selection is None:
        selection = resolve_case_selection()
    cases = _load_cases(connection)
    assets = _load_assets(connection)
    expected = {
        f"{symbol}__{logical}"
        for symbol in expected_symbols
        for logical in selection.case_ids
    }
    missing = sorted(expected - set(cases))
    extra = sorted(set(cases) - expected)
    if missing or extra:
        report.failed(
            "case_set_exact",
            {"cases": len(expected)},
            {"present": len(cases), "missing": missing[:max_samples], "extra": extra[:max_samples]},
            f"The Run must contain exactly the {len(selection.case_ids)} selected cases per asset.",
        )
    else:
        report.passed(
            "case_set_exact",
            {"cases": len(expected)},
            {"cases": len(cases)},
            f"The {len(selection.public_case_ids)} public plus {len(selection.private_case_ids)} private cases exist for every asset.",
        )

    excluded_present = [
        case_id
        for case_id in cases
        if case_id.rsplit("__", 1)[-1] in selection.forbidden_case_ids
    ]
    if excluded_present:
        report.failed(
            "excluded_cases_absent",
            {"forbidden_logicals": list(selection.forbidden_case_ids)},
            {"present": excluded_present[:max_samples]},
            f"Excluded or unselected cases {list(selection.forbidden_case_ids)} must not be in the Run.",
        )
    else:
        report.passed(
            "excluded_cases_absent",
            {"forbidden_logicals": list(selection.forbidden_case_ids)},
            {"present": 0},
            "Excluded and retired cases are absent from the Run.",
        )

    mismatch = _Mismatch("case_identity", max_samples)
    paths = _Mismatch("case_asset_paths", max_samples)
    parameters = _Mismatch("case_parameters_opt05", max_samples)
    for case_id, row in cases.items():
        symbol, separator, logical = case_id.partition("__")
        if not separator or symbol not in expected_symbols or logical not in selection.case_ids:
            mismatch.add(case_id, "case_id", "<SYMBOL>__<approved logical>", case_id)
            continue
        definition = case_definition(logical)
        reference_case = reference.cases.get(case_id) if reference else None
        expected_start = (
            reference.active_start.strftime("%Y-%m-%d")
            if reference is not None
            else str(metadata.get("active_start") or "")
        )
        expected_end = (
            reference.active_end.strftime("%Y-%m-%d")
            if reference is not None
            else str(metadata.get("active_end") or "")
        )
        if str(row.get("start_date")) != expected_start:
            mismatch.add(case_id, "start_date", expected_start, row.get("start_date"))
        if str(row.get("end_date")) != expected_end:
            mismatch.add(case_id, "end_date", expected_end, row.get("end_date"))
        if str(row.get("currency")) != "USD":
            mismatch.add(case_id, "currency", "USD", row.get("currency"))
        if not _num_equal(row.get("initial_cash"), INITIAL_CASH):
            mismatch.add(case_id, "initial_cash", INITIAL_CASH, row.get("initial_cash"))
        if not _num_equal(row.get("initial_performance"), 100.0):
            mismatch.add(case_id, "initial_performance", 100.0, row.get("initial_performance"))
        if str(row.get("strategy_id")) != "gold_trend_research":
            mismatch.add(case_id, "strategy_id", "gold_trend_research", row.get("strategy_id"))
        if str(row.get("revision")) != "r01":
            mismatch.add(case_id, "revision", "r01", row.get("revision"))
        if not str(row.get("metric_basis") or "").strip():
            mismatch.add(case_id, "metric_basis", "non-empty", row.get("metric_basis"))
        expected_label = definition.label
        expected_kind = reference_case.kind if reference_case else KIND_BY_LOGICAL.get(logical, definition.kind)
        if str(row.get("label")) != expected_label:
            mismatch.add(case_id, "label", expected_label, row.get("label"))
        if str(row.get("kind")) != str(expected_kind):
            mismatch.add(case_id, "kind", expected_kind, row.get("kind"))

        if row.get("parameters_error"):
            parameters.add(case_id, "parameters_json", "valid JSON", row.get("parameters_error"))
            continue
        params = row.get("parameters") or {}
        if not isinstance(params, Mapping):
            parameters.add(case_id, "parameters_json", "object", type(params).__name__)
            continue
        if params.get("logical_case_id") != logical:
            parameters.add(case_id, "logical_case_id", logical, params.get("logical_case_id"))
        if params.get("visibility") != definition.visibility:
            parameters.add(case_id, "visibility", definition.visibility, params.get("visibility"))
        if bool(params.get("ex_post")) != bool(definition.ex_post):
            parameters.add(case_id, "ex_post", definition.ex_post, params.get("ex_post"))
        if params.get("variant") != "carryover_c":
            parameters.add(case_id, "variant", "carryover_c", params.get("variant"))
        if not str(params.get("trade_type") or "").strip():
            parameters.add(case_id, "trade_type", "non-empty", params.get("trade_type"))
        if _normalize_base(params.get("base_case_id")) != definition.base_case_id:
            parameters.add(
                case_id,
                "base_case_id",
                definition.base_case_id,
                params.get("base_case_id"),
            )
        if logical in {"FIX80", "FIXMATCH_TREND2", "FIXMATCH_CONTRA2"}:
            if "fixed_target" not in params:
                parameters.add(case_id, "fixed_target", "present for FIX/matches", "missing")
            elif reference_case is not None and reference_case.fixed_target is not None:
                if not _num_equal(params.get("fixed_target"), reference_case.fixed_target):
                    parameters.add(
                        case_id,
                        "fixed_target",
                        reference_case.fixed_target,
                        params.get("fixed_target"),
                    )
        for key in ("case_id", "label", "kind", "start_date", "end_date", "metrics_json"):
            if key in params:
                parameters.add(case_id, f"parameters_json.{key}", "not duplicated", "present")
        source_case = params.get("source_case_id")
        if source_case is not None and not str(source_case).strip():
            parameters.add(
                case_id,
                "source_case_id",
                "non-empty when present",
                source_case,
            )

        # asset path
        case_pk = int(row["case_pk"])
        links = list(
            connection.execute(
                "SELECT ca.asset_pk, ca.role, a.symbol FROM case_assets ca "
                "JOIN assets a USING(asset_pk) WHERE ca.case_pk=?",
                (case_pk,),
            )
        )
        trade_links = [item for item in links if str(item["role"]) == "trade"]
        if not trade_links:
            paths.add(case_id, "case_assets.trade", "one trade asset", "missing")
        elif {str(item["symbol"]) for item in trade_links} != {symbol}:
            paths.add(
                case_id,
                "case_assets.trade",
                symbol,
                sorted({str(item["symbol"]) for item in trade_links}),
            )
        unexpected = [
            str(item["symbol"])
            for item in links
            if str(item["role"]) not in {"trade", "signal", "reference"} or str(item["symbol"]) != symbol
        ]
        if unexpected:
            paths.add(case_id, "case_assets", f"only {symbol}", sorted(set(unexpected)))

    _verify_case_indexes(
        cases, expected_symbols, parameters, selection=selection
    )
    if len(cases) != len(expected_symbols) * selection.cases_per_asset:
        paths.add(
            "case_count",
            "cases",
            len(expected_symbols) * selection.cases_per_asset,
            len(cases),
        )
    mismatch.finish(
        report,
        expected={"identity": "approved label/kind/currency/initial capital/performance"},
        evidence="Case identity, labels, kinds, dates and initial capital match the approved study contract.",
    )
    parameters.finish(
        report,
        expected={
            "parameters_json": "logical id, visibility, ex_post, variant, paths, globally deterministic case index"
        },
        evidence="Inherited case metadata, visibility, ex-post flags, logical/base paths, FIX targets and the approved global case indices are preserved.",
    )
    paths.finish(
        report,
        expected={"case_assets": "exactly one trade asset per case symbol"},
        evidence="Actual case-to-asset paths are singular and match the case symbol.",
    )

    _verify_benchmarks(
        report,
        connection,
        cases,
        assets,
        max_samples=max_samples,
        selection=selection,
    )
    return cases


def _verify_benchmarks(
    report: _Report,
    connection: sqlite3.Connection,
    cases: Mapping[str, Mapping[str, Any]],
    assets: Mapping[str, Mapping[str, Any]],
    *,
    max_samples: int,
    selection: CaseSelection | None = None,
) -> None:
    if selection is None:
        selection = resolve_case_selection()
    rows = list(
        connection.execute(
            "SELECT case_pk, benchmark_case_pk, benchmark_type, is_ex_post "
            "FROM case_benchmarks ORDER BY case_pk, benchmark_case_pk, benchmark_type"
        )
    )
    by_pk = {int(row["case_pk"]): case_id for case_id, row in cases.items()}
    edges: dict[tuple[str, str, str], int] = {}
    mismatch = _Mismatch("case_benchmarks", max_samples)
    for row in rows:
        case_id = by_pk.get(int(row["case_pk"]))
        benchmark_id = by_pk.get(int(row["benchmark_case_pk"]))
        if case_id is None or benchmark_id is None:
            mismatch.add(
                f"{row['case_pk']}->{row['benchmark_case_pk']}",
                "case reference",
                "existing case",
                "unknown case_pk",
            )
            continue
        key = (case_id, benchmark_id, str(row["benchmark_type"]))
        edges[key] = int(row["is_ex_post"])

    for case_id, row in cases.items():
        symbol, _separator, logical = case_id.partition("__")
        if logical not in selection.case_ids:
            continue
        bh = f"{symbol}__BH"
        if logical != "BH":
            key = (case_id, bh, "buy_and_hold")
            if key not in edges:
                mismatch.add(case_id, "buy_and_hold", bh, "missing")
            elif edges[key] != 0:
                mismatch.add(case_id, "buy_and_hold.is_ex_post", 0, edges[key])
        if logical in {"FIXMATCH_TREND2", "FIXMATCH_CONTRA2"}:
            base_logical = "TREND2" if logical == "FIXMATCH_TREND2" else "CONTRA2"
            base_id = f"{symbol}__{base_logical}"
            pair = [
                key
                for key in edges
                if key[2] == "matched_exposure"
                and {key[0], key[1]} == {case_id, base_id}
            ]
            if len(pair) != 1:
                mismatch.add(case_id, "matched_exposure", base_id, len(pair))
            elif edges[pair[0]] != 1:
                mismatch.add(case_id, "matched_exposure.is_ex_post", 1, edges[pair[0]])
    mismatch.finish(
        report,
        expected={"benchmarks": "Buy & Hold for all non-BH; one ex-post matched edge per match"},
        evidence="Benchmark edges preserve the base/matched/Buy&Hold relations and ex-post flag.",
    )


# ---------------------------------------------------------------------------
# reference comparisons: metrics, state, holdings, decisions, fills
# ---------------------------------------------------------------------------


def _case_state_frame(connection: sqlite3.Connection, case_pk: int) -> pd.DataFrame:
    frame = pd.read_sql_query(
        "SELECT timestamp, is_prestart, nav, cash, performance_index, external_flow, "
        "actual_exposure, target_exposure FROM case_state "
        "WHERE case_pk=? ORDER BY timestamp",
        connection,
        params=(case_pk,),
    )
    if not frame.empty:
        frame["timestamp"] = pd.to_datetime(frame["timestamp"])
    return frame


def _case_fills_frame(connection: sqlite3.Connection, case_pk: int) -> pd.DataFrame:
    frame = pd.read_sql_query(
        "SELECT f.fill_id, f.decision_id, f.timestamp, a.symbol, f.side, "
        "f.quantity, f.reference_price, f.fill_price, f.notional, f.fee, "
        "f.slippage, f.cost FROM fills f JOIN assets a USING(asset_pk) "
        "WHERE f.case_pk=? ORDER BY f.timestamp, f.fill_id",
        connection,
        params=(case_pk,),
    )
    if not frame.empty:
        frame["timestamp"] = pd.to_datetime(frame["timestamp"])
    return frame


def _case_decisions_frame(
    connection: sqlite3.Connection, case_pk: int
) -> tuple[pd.DataFrame, pd.DataFrame]:
    decisions = pd.read_sql_query(
        "SELECT decision_id, timestamp, decision_type, reason, target_exposure, details_json "
        "FROM decisions WHERE case_pk=? ORDER BY timestamp, decision_id",
        connection,
        params=(case_pk,),
    )
    targets = pd.read_sql_query(
        "SELECT dt.decision_id, a.symbol, dt.target_weight FROM decision_targets dt "
        "JOIN assets a USING(asset_pk) WHERE dt.case_pk=? "
        "ORDER BY dt.decision_id, a.symbol",
        connection,
        params=(case_pk,),
    )
    if not decisions.empty:
        decisions["timestamp"] = pd.to_datetime(decisions["timestamp"])
    return decisions, targets


def _case_holdings_frame(connection: sqlite3.Connection, case_pk: int) -> pd.DataFrame:
    frame = pd.read_sql_query(
        "SELECT h.timestamp, a.symbol, h.quantity, h.market_value, h.actual_weight, "
        "h.valuation_price_override, p.close AS input_close FROM asset_holdings h "
        "JOIN assets a USING(asset_pk) "
        "LEFT JOIN input_prices p ON p.asset_pk=h.asset_pk AND p.timestamp=h.timestamp "
        "WHERE h.case_pk=? ORDER BY h.timestamp, a.symbol",
        connection,
        params=(case_pk,),
    )
    if not frame.empty:
        frame["timestamp"] = pd.to_datetime(frame["timestamp"])
    return frame


def _compare_metric(
    mismatch: _Mismatch,
    case_id: str,
    field: str,
    expected: Any,
    actual: Any,
) -> None:
    if not _num_equal(expected, actual):
        mismatch.add(case_id, field, expected, actual)


def _verify_case_metrics(
    report: _Report,
    cases: Mapping[str, Mapping[str, Any]],
    reference: ReferenceStudy,
    *,
    max_samples: int,
) -> None:
    mismatch = _Mismatch("case_metrics", max_samples)
    json_mismatch = _Mismatch("case_metrics_json_opt05", max_samples)
    for case_id, reference_case in reference.cases.items():
        row = cases.get(case_id)
        if row is None:
            mismatch.add(case_id, "case", "present", "missing")
            continue
        expected = _reference_metrics(reference_case)
        for field in (
            "total_return",
            "cagr",
            "max_drawdown",
            "sharpe",
            "volatility",
            "calmar",
            "avg_exposure",
            "turnover",
            "cost_total",
        ):
            _compare_metric(mismatch, case_id, field, expected[field], row.get(field))
        if row.get("metrics_error"):
            json_mismatch.add(case_id, "metrics_json", "valid JSON", row.get("metrics_error"))
            continue
        metrics = row.get("metrics") or {}
        if not isinstance(metrics, Mapping):
            json_mismatch.add(case_id, "metrics_json", "object", type(metrics).__name__)
            continue
        for key in (
            "final_equity",
            "final_performance",
            "trade_count",
            "buy_count",
            "sell_count",
            "fee_total",
            "slippage_total",
        ):
            if key in metrics:
                _compare_metric(json_mismatch, case_id, f"metrics_json.{key}", expected[key], metrics[key])
        duplicated = sorted(set(metrics) & CASE_METRIC_JSON_FORBIDDEN)
        if duplicated:
            json_mismatch.add(
                case_id,
                "metrics_json.duplicates",
                "no core/identity duplication",
                duplicated[:max_samples],
            )
    mismatch.finish(
        report,
        expected={"metrics": "Runtime FFN/performance values within abs+rel 1e-9"},
        evidence="Stored case metrics match the fresh Runtime reference.",
    )
    json_mismatch.finish(
        report,
        expected={"metrics_json": "extra metrics only; no structured duplication"},
        evidence="metrics_json preserves additional runner metrics without duplicating core columns (OPT05).",
    )


def _verify_case_state(
    report: _Report,
    connection: sqlite3.Connection,
    cases: Mapping[str, Mapping[str, Any]],
    reference: ReferenceStudy,
    *,
    max_samples: int,
) -> None:
    mismatch = _Mismatch("case_state", max_samples)
    prestart_mismatch = _Mismatch("prestart_state", max_samples)
    for case_id, reference_case in reference.cases.items():
        row = cases.get(case_id)
        if row is None:
            continue
        state = _case_state_frame(connection, int(row["case_pk"]))
        if state.empty:
            mismatch.add(case_id, "case_state", "rows", 0)
            continue
        prestart = state[state["is_prestart"] == 1]
        active = state[state["is_prestart"] == 0]
        if len(prestart) != 1:
            prestart_mismatch.add(case_id, "prestart rows", 1, len(prestart))
        else:
            anchor = prestart.iloc[0]
            if not _num_equal(anchor["nav"], INITIAL_CASH):
                prestart_mismatch.add(case_id, "prestart.nav", INITIAL_CASH, anchor["nav"])
            if not _num_equal(anchor["cash"], INITIAL_CASH):
                prestart_mismatch.add(case_id, "prestart.cash", INITIAL_CASH, anchor["cash"])
            if not _num_equal(anchor["performance_index"], 100.0):
                prestart_mismatch.add(case_id, "prestart.performance_index", 100.0, anchor["performance_index"])
            if not _num_equal(anchor["external_flow"], 0.0):
                prestart_mismatch.add(case_id, "prestart.external_flow", 0.0, anchor["external_flow"])
            if not _num_equal(anchor["actual_exposure"], 0.0):
                prestart_mismatch.add(case_id, "prestart.actual_exposure", 0.0, anchor["actual_exposure"])
            if pd.notna(anchor["target_exposure"]):
                prestart_mismatch.add(
                    case_id, "prestart.target_exposure", None, anchor["target_exposure"]
                )
            if not active.empty and pd.Timestamp(anchor["timestamp"]) >= pd.Timestamp(active.iloc[0]["timestamp"]):
                prestart_mismatch.add(case_id, "prestart order", "first", "not first")

        expected_index = pd.DatetimeIndex(reference_case.positions["timestamp"])
        actual_index = pd.DatetimeIndex(active["timestamp"])
        if not actual_index.equals(expected_index):
            mismatch.add(
                case_id,
                "timestamps",
                f"{len(expected_index)} reference sessions",
                f"{len(actual_index)} stored sessions",
            )
            continue
        positions = reference_case.positions
        equity = reference_case.result.equity
        performance = reference_case.result.performance
        expected_performance = performance.reindex(actual_index)
        checks = (
            ("nav", equity.to_numpy(dtype=float), active["nav"].to_numpy(dtype=float)),
            ("cash", positions["cash"].to_numpy(dtype=float), active["cash"].to_numpy(dtype=float)),
            (
                "performance_index",
                expected_performance.to_numpy(dtype=float),
                active["performance_index"].to_numpy(dtype=float),
            ),
            (
                "actual_exposure",
                positions["actual_weight"].to_numpy(dtype=float),
                active["actual_exposure"].to_numpy(dtype=float),
            ),
            (
                "target_exposure",
                positions["target_weight"].to_numpy(dtype=float),
                pd.to_numeric(active["target_exposure"], errors="coerce").to_numpy(
                    dtype=float
                ),
            ),
        )
        for field, expected_values, actual_values in checks:
            if not np.allclose(
                expected_values,
                actual_values,
                rtol=NUMERIC_REL_TOL,
                atol=NUMERIC_ABS_TOL,
                equal_nan=True,
            ):
                difference = np.abs(expected_values - actual_values)
                index = int(np.nanargmax(difference)) if np.isfinite(difference).any() else 0
                mismatch.add(
                    case_id,
                    field,
                    float(expected_values[index]),
                    float(actual_values[index]),
                    detail=f"max_abs_diff={float(np.nanmax(difference))}",
                )
        if not np.allclose(
            active["external_flow"].to_numpy(dtype=float),
            0.0,
            rtol=0.0,
            atol=NUMERIC_ABS_TOL,
        ):
            mismatch.add(case_id, "external_flow", 0.0, "nonzero flow present")
        if active["target_exposure"].isna().any():
            mismatch.add(case_id, "target_exposure", "non-null on active rows", "null present")
    mismatch.finish(
        report,
        expected={"case_state": "Runtime post-fill/post-flow state within abs+rel 1e-9"},
        evidence="Stored state chronology, NAV, cash, performance, exposure and targets match the reference.",
    )
    prestart_mismatch.finish(
        report,
        expected={"prestart": "exactly one anchor row at initial capital/performance"},
        evidence="Each case has exactly one prestart anchor before active observations.",
    )


def _verify_case_holdings(
    report: _Report,
    connection: sqlite3.Connection,
    cases: Mapping[str, Mapping[str, Any]],
    reference: ReferenceStudy,
    *,
    max_samples: int,
) -> None:
    mismatch = _Mismatch("asset_holdings_opt02_opt06", max_samples)
    override_mismatch = _Mismatch("valuation_override_opt02", max_samples)
    for case_id, reference_case in reference.cases.items():
        row = cases.get(case_id)
        if row is None:
            continue
        holdings = _case_holdings_frame(connection, int(row["case_pk"]))
        if not holdings.empty:
            quantities = pd.to_numeric(holdings["quantity"], errors="coerce").abs()
            zero_rows = int((quantities <= 1e-15).sum())
            if zero_rows:
                mismatch.add(case_id, "quantity=0 rows", 0, zero_rows)
        positions = reference_case.positions.set_index("timestamp")
        expected: dict[pd.Timestamp, tuple[float, float, float]] = {}
        for timestamp, item in positions.iterrows():
            quantity = float(item["quantity"])
            if abs(quantity) <= 1e-15:
                continue
            nav = float(item["equity"])
            market_value = quantity * float(item["price"])
            expected[pd.Timestamp(timestamp)] = (
                quantity,
                market_value,
                market_value / nav if nav else float("nan"),
            )
        actual_keys = set(pd.DatetimeIndex(holdings["timestamp"])) if not holdings.empty else set()
        if actual_keys != set(expected):
            mismatch.add(
                case_id,
                "holding timestamps",
                len(expected),
                len(actual_keys),
                detail=f"missing={len(set(expected) - actual_keys)} extra={len(actual_keys - set(expected))}",
            )
        for _, holding in holdings.iterrows():
            timestamp = pd.Timestamp(holding["timestamp"])
            expected_row = expected.get(timestamp)
            if expected_row is None:
                mismatch.add(case_id, f"holding {timestamp.date()}", "no row", "unexpected row")
                continue
            quantity, market_value, actual_weight = expected_row
            if not _num_equal(holding["quantity"], quantity):
                mismatch.add(case_id, f"{timestamp.date()}.quantity", quantity, holding["quantity"])
            if not _num_equal(holding["market_value"], market_value):
                mismatch.add(case_id, f"{timestamp.date()}.market_value", market_value, holding["market_value"])
            if not _num_equal(holding["actual_weight"], actual_weight):
                mismatch.add(case_id, f"{timestamp.date()}.actual_weight", actual_weight, holding["actual_weight"])
            override = holding["valuation_price_override"]
            if pd.notna(override) and pd.notna(holding["input_close"]) and not _num_equal(
                override, holding["input_close"]
            ):
                override_mismatch.add(
                    case_id,
                    f"{timestamp.date()}.valuation_price_override",
                    "NULL when common close matches",
                    override,
                )
                if not _num_equal(holding["market_value"], quantity * float(override)):
                    override_mismatch.add(
                        case_id,
                        f"{timestamp.date()}.override_market_value",
                        quantity * float(override),
                        holding["market_value"],
                    )
            elif pd.notna(override) and pd.notna(holding["input_close"]) and _num_equal(
                override, holding["input_close"]
            ):
                override_mismatch.add(
                    case_id,
                    f"{timestamp.date()}.valuation_price_override",
                    "NULL when equal to common close",
                    override,
                )
    mismatch.finish(
        report,
        expected={"holdings": "sparse nonzero snapshots matching Runtime positions"},
        evidence="OPT06: sparse holdings reconstruct every nonzero position; no zero-quantity rows.",
    )
    override_mismatch.finish(
        report,
        expected={"valuation_price_override": "exception-only; NULL when common close matches"},
        evidence="OPT02: overrides are stored only when the valuation price differs from input close.",
    )


def _decision_details_expected(reference_case: ReferenceCase, record: Mapping[str, Any]) -> dict[str, Any]:
    details: dict[str, Any] = {}
    for key, value in record.items():
        if key in STRUCTURED_DECISION_KEYS:
            continue
        if key == "trigger_type":
            continue
        if isinstance(value, pd.Timestamp):
            details[key] = value.strftime("%Y-%m-%d")
        elif isinstance(value, (np.bool_, bool)):
            details[key] = bool(value)
        elif isinstance(value, (np.integer, int)) and not isinstance(value, bool):
            details[key] = int(value)
        elif isinstance(value, (np.floating, float)):
            number = float(value)
            details[key] = None if math.isnan(number) else number
        else:
            details[key] = value
    if reference_case.logical in CARRYOVER_CASE_IDS:
        # execution_date duplicates the structured decisions.timestamp and
        # must not be repeated in details_json (OPT05).  The approved
        # execution rule has no structured column and is preserved exactly.
        details["execution_rule"] = EXECUTION_RULE
    else:
        previous = record.get("previous_target")
        new = record.get("new_target")
        if previous is not None and new is not None:
            details["target_change"] = float(new) - float(previous)
    return details


def _verify_case_decisions(
    report: _Report,
    connection: sqlite3.Connection,
    cases: Mapping[str, Mapping[str, Any]],
    reference: ReferenceStudy,
    *,
    max_samples: int,
) -> None:
    mismatch = _Mismatch("case_decisions_opt03", max_samples)
    target_mismatch = _Mismatch("decision_targets_opt03", max_samples)
    for case_id, reference_case in reference.cases.items():
        row = cases.get(case_id)
        if row is None:
            continue
        decisions, targets = _case_decisions_frame(connection, int(row["case_pk"]))
        expected = reference_case.decisions.reset_index(drop=True)
        if len(decisions) != len(expected):
            mismatch.add(case_id, "decision count", len(expected), len(decisions))
        if not decisions.empty and not expected.empty:
            expected_timestamps = pd.to_datetime(expected["timestamp"])
            actual_timestamps = pd.to_datetime(decisions["timestamp"])
            if not actual_timestamps.equals(expected_timestamps):
                mismatch.add(case_id, "timestamps", "reference order", "differs")
        targets_by_decision: dict[int, dict[str, float]] = {}
        for item in targets.itertuples(index=False):
            targets_by_decision.setdefault(int(item.decision_id), {})[str(item.symbol)] = float(
                item.target_weight
            )
        for position, (_, record) in enumerate(expected.iterrows()):
            if position >= len(decisions):
                break
            actual = decisions.iloc[position]
            if reference_case.logical in CARRYOVER_CASE_IDS:
                expected_type = str(record["decision_type"])
            else:
                expected_type = str(record["trigger_type"])
            if str(actual["decision_type"]) != expected_type:
                mismatch.add(
                    case_id,
                    f"decision[{position}].decision_type",
                    expected_type,
                    actual["decision_type"],
                )
            expected_target = (
                float(record["target_weight"])
                if reference_case.logical in CARRYOVER_CASE_IDS
                else float(record["new_target"])
            )
            if not _num_equal(actual["target_exposure"], expected_target):
                mismatch.add(
                    case_id,
                    f"decision[{position}].target_exposure",
                    expected_target,
                    actual["target_exposure"],
                )
            decision_id = int(actual["decision_id"])
            expected_targets = {reference_case.symbol: expected_target}
            actual_targets = targets_by_decision.get(decision_id, {})
            if set(actual_targets) != set(expected_targets):
                target_mismatch.add(
                    case_id,
                    f"decision[{position}].targets",
                    sorted(expected_targets),
                    sorted(actual_targets),
                )
            else:
                for symbol, value in expected_targets.items():
                    if not _num_equal(actual_targets[symbol], value):
                        target_mismatch.add(
                            case_id,
                            f"decision[{position}].targets.{symbol}",
                            value,
                            actual_targets[symbol],
                        )
            details, error, _duplicates = _json_load(actual["details_json"])
            if error:
                mismatch.add(case_id, f"decision[{position}].details_json", "valid JSON", error)
                continue
            if details is None:
                details = {}
            if not isinstance(details, Mapping):
                mismatch.add(
                    case_id,
                    f"decision[{position}].details_json",
                    "JSON object",
                    type(details).__name__,
                )
                continue
            expected_details = _decision_details_expected(reference_case, record)
            required_keys = {
                key for key, value in expected_details.items() if value is not None
            }
            missing_keys = sorted(required_keys - set(details))
            extra_keys = sorted(set(details) - set(expected_details))
            if missing_keys:
                mismatch.add(
                    case_id,
                    f"decision[{position}].details_keys",
                    sorted(required_keys),
                    {"missing": missing_keys, "extra": extra_keys},
                )
            if extra_keys:
                mismatch.add(
                    case_id,
                    f"decision[{position}].details_extra_keys",
                    "no extra keys",
                    extra_keys[:max_samples],
                )
            if reference_case.logical in CARRYOVER_CASE_IDS:
                if "execution_date" in details:
                    mismatch.add(
                        case_id,
                        f"decision[{position}].details_duplicate",
                        "execution_date duplicates decisions.timestamp",
                        details["execution_date"],
                    )
                signal_date = details.get("signal_date")
                if signal_date is not None:
                    try:
                        signal_stamp = pd.Timestamp(signal_date)
                    except (TypeError, ValueError):
                        mismatch.add(
                            case_id,
                            f"decision[{position}].signal_date_order",
                            "< decision timestamp",
                            signal_date,
                        )
                    else:
                        if not signal_stamp < pd.Timestamp(actual["timestamp"]):
                            mismatch.add(
                                case_id,
                                f"decision[{position}].signal_date_order",
                                "< decision timestamp",
                                signal_date,
                            )
            for key, expected_value in expected_details.items():
                if key not in details:
                    continue
                actual_value = details[key]
                if expected_value is None:
                    if actual_value is not None and not (
                        isinstance(actual_value, float) and math.isnan(actual_value)
                    ):
                        mismatch.add(
                            case_id,
                            f"decision[{position}].{key}",
                            None,
                            actual_value,
                        )
                elif isinstance(expected_value, bool):
                    if bool(actual_value) != expected_value:
                        mismatch.add(case_id, f"decision[{position}].{key}", expected_value, actual_value)
                elif isinstance(expected_value, (int, float)):
                    if not _num_equal(expected_value, actual_value):
                        mismatch.add(case_id, f"decision[{position}].{key}", expected_value, actual_value)
                elif not _values_equal(expected_value, actual_value):
                    mismatch.add(case_id, f"decision[{position}].{key}", expected_value, actual_value)
    mismatch.finish(
        report,
        expected={"decisions": "same timestamps, type, target and diagnostics"},
        evidence="OPT03: decisions and decision_targets match the reference as-of timeline.",
    )
    target_mismatch.finish(
        report,
        expected={"decision_targets": "explicit targets including zero releases"},
        evidence="OPT03: decision_targets are present for every decision, including explicit zero targets.",
    )


def _verify_case_fills(
    report: _Report,
    connection: sqlite3.Connection,
    cases: Mapping[str, Mapping[str, Any]],
    reference: ReferenceStudy,
    *,
    max_samples: int,
) -> None:
    mismatch = _Mismatch("case_fills", max_samples)
    cost_mismatch = _Mismatch("case_costs", max_samples)
    for case_id, reference_case in reference.cases.items():
        row = cases.get(case_id)
        if row is None:
            continue
        fills = _case_fills_frame(connection, int(row["case_pk"]))
        expected = reference_case.fills.reset_index(drop=True)
        decision_times: dict[int, pd.Timestamp] = {}
        if not fills.empty:
            decisions = pd.read_sql_query(
                "SELECT decision_id, timestamp FROM decisions WHERE case_pk=?",
                connection,
                params=(int(row["case_pk"]),),
            )
            decision_times = {
                int(item.decision_id): pd.Timestamp(item.timestamp)
                for item in decisions.itertuples(index=False)
            }
        if len(fills) != len(expected):
            mismatch.add(case_id, "fill count", len(expected), len(fills))
        if not fills.empty and not expected.empty:
            expected_timestamps = pd.to_datetime(expected["timestamp"])
            actual_timestamps = pd.to_datetime(fills["timestamp"])
            if not actual_timestamps.equals(expected_timestamps):
                mismatch.add(case_id, "timestamps", "reference order", "differs")
            expected_ids = list(range(1, len(fills) + 1))
            if list(fills["fill_id"].astype(int)) != expected_ids:
                mismatch.add(case_id, "fill_id", "1..N in order", list(fills["fill_id"])[:max_samples])
        for position, (_, record) in enumerate(expected.iterrows()):
            if position >= len(fills):
                break
            actual = fills.iloc[position]
            if str(actual["symbol"]) != reference_case.symbol:
                mismatch.add(
                    case_id,
                    f"fill[{position}].asset",
                    reference_case.symbol,
                    actual["symbol"],
                )
            if str(actual["side"]) != str(record["side"]):
                mismatch.add(case_id, f"fill[{position}].side", record["side"], actual["side"])
            for field in ("quantity", "reference_price", "fill_price", "notional", "fee", "slippage", "cost"):
                if not _num_equal(actual[field], record[field]):
                    mismatch.add(
                        case_id,
                        f"fill[{position}].{field}",
                        record[field],
                        actual[field],
                    )
            decision_id = actual["decision_id"]
            if decision_id is not None:
                decision_time = decision_times.get(int(decision_id))
                if decision_time is None or pd.Timestamp(decision_time) != pd.Timestamp(actual["timestamp"]):
                    mismatch.add(
                        case_id,
                        f"fill[{position}].decision_id",
                        "decision at same timestamp",
                        decision_id,
                    )
            notional = float(actual["notional"])
            fee = float(actual["fee"])
            if not math.isclose(
                fee,
                notional * float(FEE_RATE),
                rel_tol=NUMERIC_REL_TOL,
                abs_tol=NUMERIC_ABS_TOL,
            ):
                cost_mismatch.add(
                    case_id, f"fill[{position}].fee", notional * float(FEE_RATE), fee
                )
            slippage_bps = (
                abs(float(actual["fill_price"]) / float(actual["reference_price"]) - 1.0)
                * 10_000.0
            )
            if not math.isclose(
                slippage_bps,
                float(SLIPPAGE_BPS),
                rel_tol=NUMERIC_REL_TOL,
                abs_tol=NUMERIC_ABS_TOL,
            ):
                cost_mismatch.add(
                    case_id,
                    f"fill[{position}].slippage_bps",
                    float(SLIPPAGE_BPS),
                    slippage_bps,
                )
            if not _num_equal(actual["cost"], float(actual["fee"]) + float(actual["slippage"])):
                cost_mismatch.add(
                    case_id,
                    f"fill[{position}].cost",
                    float(actual["fee"]) + float(actual["slippage"]),
                    actual["cost"],
                )
    mismatch.finish(
        report,
        expected={"fills": "same timestamps, order, side, quantity, prices and costs"},
        evidence="Stored fills match the reference Runtime fills in true chronological order.",
    )
    cost_mismatch.finish(
        report,
        expected={"costs": "fee 0.00015 and 3.5 bps slippage per side (5 bps one-way)"},
        evidence="Actual fills independently satisfy the approved study cost model.",
    )


def _verify_accounting(
    report: _Report,
    connection: sqlite3.Connection,
    cases: Mapping[str, Mapping[str, Any]],
    *,
    max_samples: int,
) -> None:
    mismatch = _Mismatch("case_accounting", max_samples)
    for case_id, row in cases.items():
        case_pk = int(row["case_pk"])
        states = _case_state_frame(connection, case_pk)
        if states.empty:
            mismatch.add(case_id, "state", "rows", 0)
            continue
        nav = states[["timestamp", "nav", "cash", "actual_exposure", "target_exposure"]].copy()
        holdings = _case_holdings_frame(connection, case_pk)
        if not holdings.empty:
            sums = (
                holdings.groupby("timestamp", as_index=False)
                .agg(total_market_value=("market_value", "sum"), total_weight=("actual_weight", "sum"))
                .assign(timestamp=lambda frame: pd.to_datetime(frame["timestamp"]))
            )
            nav = nav.merge(sums, on="timestamp", how="left").fillna(
                {"total_market_value": 0.0, "total_weight": 0.0}
            )
        else:
            nav["total_market_value"] = 0.0
            nav["total_weight"] = 0.0
        for item in nav.itertuples(index=False):
            if pd.isna(item.nav) or pd.isna(item.cash):
                mismatch.add(case_id, f"{item.timestamp}.nav_cash", "finite", "missing")
                continue
            if not math.isclose(
                float(item.nav),
                float(item.cash) + float(item.total_market_value),
                rel_tol=NUMERIC_REL_TOL,
                abs_tol=ACCOUNTING_ABS_TOL,
            ):
                mismatch.add(
                    case_id,
                    f"{item.timestamp}.nav_identity",
                    float(item.cash) + float(item.total_market_value),
                    float(item.nav),
                )
            if pd.notna(item.actual_exposure) and float(item.nav):
                expected_weight = float(item.total_market_value) / float(item.nav)
                if not math.isclose(
                    float(item.actual_exposure),
                    expected_weight,
                    rel_tol=NUMERIC_REL_TOL,
                    abs_tol=ACCOUNTING_ABS_TOL,
                ):
                    mismatch.add(
                        case_id,
                        f"{item.timestamp}.actual_exposure_identity",
                        expected_weight,
                        float(item.actual_exposure),
                    )
    mismatch.finish(
        report,
        expected={"accounting": "NAV = cash + sum(market_value); actual exposure = holdings/NAV"},
        evidence="State/holdings accounting identities reconcile for every case.",
    )


# ---------------------------------------------------------------------------
# calibration
# ---------------------------------------------------------------------------


def _verify_calibration(
    report: _Report,
    cases: Mapping[str, Mapping[str, Any]],
    reference: ReferenceStudy,
    metadata: Mapping[str, Any],
    *,
    max_samples: int,
) -> None:
    mismatch = _Mismatch("calibration_ex_post", max_samples)
    for case_id, reference_case in reference.cases.items():
        row = cases.get(case_id)
        if row is None or reference_case.logical not in {"FIXMATCH_TREND2", "FIXMATCH_CONTRA2"}:
            continue
        params = row.get("parameters") or {}
        if reference_case.fixed_target is None:
            mismatch.add(case_id, "reference target", "present", "missing")
            continue
        if not _num_equal(params.get("fixed_target"), reference_case.fixed_target):
            mismatch.add(
                case_id,
                "parameters_json.fixed_target",
                reference_case.fixed_target,
                params.get("fixed_target"),
            )
        if reference_case.calibration_achieved is not None:
            achieved = float(
                reference_case.positions["actual_weight"].astype(float).mean()
            )
            if not _num_equal(achieved, reference_case.calibration_achieved):
                mismatch.add(
                    case_id,
                    "calibration_achieved",
                    reference_case.calibration_achieved,
                    achieved,
                )
            base_id = reference_case.base_case_id
            if base_id is not None:
                base_case = reference.cases[base_id]
                base_mean = float(
                    base_case.positions["actual_weight"].astype(float).mean()
                )
                if not _num_equal(reference_case.calibration_achieved, base_mean):
                    mismatch.add(
                        case_id,
                        "calibration_base_mean",
                        base_mean,
                        reference_case.calibration_achieved,
                    )
        expected_ex_post = True
        if bool(params.get("ex_post")) != expected_ex_post:
            mismatch.add(case_id, "ex_post", expected_ex_post, params.get("ex_post"))
        base_id = reference_case.base_case_id
        if base_id is not None and _normalize_base(params.get("base_case_id")) != _normalize_base(base_id):
            mismatch.add(case_id, "base_case_id", base_id, params.get("base_case_id"))
    basis = str(metadata.get("calibration_basis") or "")
    lowered = basis.lower()
    if not any(token in lowered for token in ("ex-post", "ex post", "ex_post")):
        mismatch.add("calibration_basis", "value", "explicit ex-post basis", basis)
    if "exposure" not in lowered and "weight" not in lowered:
        mismatch.add("calibration_basis", "value", "actual exposure basis", basis)
    mismatch.finish(
        report,
        expected={"matches": "actual target and ex-post base relation"},
        evidence="EX-03: Equal Exposure matches are ex-post, calibrated from the base case actual exposure.",
    )


# ---------------------------------------------------------------------------
# indicator metadata / OPT07 replay
# ---------------------------------------------------------------------------


def _indicator_module() -> Any:
    from ..strategies.gold_trend_research import indicator_methods

    return indicator_methods


def _read_indicator_series(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    from .native import read_indicator_series

    return list(read_indicator_series(connection))


def _verify_indicator_metadata(
    report: _Report,
    connection: sqlite3.Connection,
    metadata: Mapping[str, Any],
    reference: ReferenceStudy,
    *,
    require_metadata: bool,
    replay: Callable[..., pd.DataFrame] | None,
    max_samples: int,
) -> None:
    tables = set(_table_names(connection))
    present = set(INDICATOR_TABLES) & tables
    if not present:
        if require_metadata:
            report.failed(
                "indicator_metadata_present",
                {"tables": list(INDICATOR_TABLES)},
                {"present": 0},
                "This study uses SMA105/3LB; method metadata must be registered for replay.",
            )
        else:
            report.not_applicable(
                "indicator_metadata_present",
                {"tables": list(INDICATOR_TABLES)},
                {"present": 0},
                "Indicator metadata is optional and absent; in-memory frames remain the reference.",
            )
        _verify_opt07_fixture(report, max_samples=max_samples)
        return
    if present != set(INDICATOR_TABLES):
        report.failed(
            "indicator_metadata_present",
            {"tables": list(INDICATOR_TABLES)},
            {"present": sorted(present)},
            "Indicator metadata tables must exist together.",
        )
        return
    report.passed(
        "indicator_metadata_present",
        {"tables": list(INDICATOR_TABLES)},
        {"present": 2},
        "Method-only indicator metadata tables are present; no calculated value table exists.",
    )
    _verify_opt07_fixture(report, max_samples=max_samples)

    try:
        rows = _read_indicator_series(connection)
    except Exception as exc:  # pragma: no cover - defensive import surface
        report.failed(
            "indicator_rows_opt07",
            {"reader": "native.read_indicator_series"},
            {"error": _clip(exc)},
            "The shared indicator reader could not read the metadata rows.",
        )
        return
    mismatch = _Mismatch("indicator_rows_opt07", max_samples)
    if not rows:
        mismatch.add("indicator_series", "rows", ">0", 0)
    fingerprints: list[str] = []
    dimensions: list[tuple[Any, ...]] = []
    links_seen: dict[str, set[str]] = {}
    for row in rows:
        fingerprint = str(row.get("fingerprint") or "")
        fingerprints.append(fingerprint)
        dimensions.append(
            (
                row.get("asset_id"),
                row.get("indicator_name"),
                canonical_json(row.get("parameters")),
                row.get("input_hash"),
                row.get("warmup_start"),
                row.get("calculation_start"),
                row.get("calculation_end"),
                row.get("algorithm_version"),
            )
        )
        for case_id in row.get("case_ids") or []:
            links_seen.setdefault(fingerprint, set()).add(str(case_id))
    if len(fingerprints) != len(set(fingerprints)):
        mismatch.add("indicator_series", "fingerprint", "unique", len(fingerprints) - len(set(fingerprints)))
    if len(dimensions) != len(set(dimensions)):
        mismatch.add("indicator_series", "dimensions", "one row per identical dimension set", "duplicates")
    expected_series_count = len(reference.inputs) * 2
    if len(rows) != expected_series_count:
        mismatch.add(
            "indicator_series",
            "rows",
            expected_series_count,
            len(rows),
        )
    mismatch.finish(
        report,
        expected={"indicator_series": "unique fingerprint and dimensions; no duplicated series"},
        evidence="OPT07: identical input/basis/parameters/version/period dimensions share one metadata row.",
    )

    if replay is None:
        try:
            indicator_methods = _indicator_module()
            replay = indicator_methods.replay_indicator_series
        except Exception as exc:  # pragma: no cover
            report.failed(
                "indicator_replay",
                {"replay": "registered method"},
                {"error": _clip(exc)},
                "The registered indicator replay function is unavailable.",
            )
            return

    replay_mismatch = _Mismatch("indicator_replay", max_samples)
    link_mismatch = _Mismatch("indicator_links_opt07", max_samples)
    expected_links = {
        f"{symbol}__SMA105_LONG": "sma105" for symbol in reference.inputs
    }
    expected_links.update(
        {f"{symbol}__LINEBREAK_LONG_CASH": "line_break_3" for symbol in reference.inputs}
    )
    for row in rows:
        asset_id = str(row.get("asset_id") or "")
        symbol = None
        for candidate_symbol, spec in reference.inputs.items():
            if (
                f".{candidate_symbol}." in asset_id
                or asset_id.startswith(f"US.{candidate_symbol}.")
                or str(row.get("symbol", "")) == candidate_symbol
            ):
                symbol = candidate_symbol
                break
        if symbol is None:
            # Fall back to the case links to identify the symbol.
            linked = links_seen.get(str(row.get("fingerprint")), set())
            for case_id in linked:
                symbol = case_id.split("__", 1)[0]
                break
        if symbol is None or symbol not in reference.inputs:
            replay_mismatch.add(str(row.get("fingerprint")), "asset", "known study symbol", asset_id)
            continue
        spec = reference.inputs[symbol]
        indicator_name = str(row.get("indicator_name"))
        if indicator_name not in {"sma105", "line_break_3"}:
            replay_mismatch.add(
                str(row.get("fingerprint")), "indicator_name", "sma105/line_break_3", indicator_name
            )
            continue
        expected_hash = close_series_hash(spec.close.astype(float))
        if row.get("input_hash") != expected_hash:
            replay_mismatch.add(
                str(row.get("fingerprint")), "input_hash", expected_hash, row.get("input_hash")
            )
        try:
            indicator_methods = _indicator_module()
            version, code_hash, deps_hash = indicator_methods.parse_algorithm_version(
                str(row.get("algorithm_version") or "")
            )
            if not (
                len(code_hash) == 64
                and len(deps_hash) == 64
                and all(char in "0123456789abcdef" for char in code_hash + deps_hash)
            ):
                replay_mismatch.add(
                    str(row.get("fingerprint")),
                    "algorithm_version",
                    "code/deps 64-hex hashes",
                    row.get("algorithm_version"),
                )
        except Exception as exc:
            replay_mismatch.add(
                str(row.get("fingerprint")),
                "algorithm_version",
                "parseable code/dependency identity",
                _clip(exc),
            )
        try:
            indicator_methods = _indicator_module()
            recomputed_fingerprint = indicator_methods.series_fingerprint(
                indicator_name=indicator_name,
                asset_id=str(row.get("asset_id") or ""),
                input_hash=str(row.get("input_hash") or ""),
                price_basis=str(row.get("price_basis") or ""),
                parameters=row.get("parameters") or {},
                algorithm_version=str(row.get("algorithm_version") or ""),
                warmup_start=str(row.get("warmup_start") or ""),
                calculation_start=str(row.get("calculation_start") or ""),
                calculation_end=str(row.get("calculation_end") or ""),
            )
        except Exception as exc:
            replay_mismatch.add(
                str(row.get("fingerprint")),
                "fingerprint",
                "canonical recomputation",
                _clip(exc),
            )
            recomputed_fingerprint = None
        if (
            recomputed_fingerprint is not None
            and recomputed_fingerprint != str(row.get("fingerprint") or "")
        ):
            replay_mismatch.add(
                str(row.get("fingerprint")),
                "fingerprint",
                recomputed_fingerprint,
                row.get("fingerprint"),
            )
        expected_frame = None
        for case in reference.cases.values():
            if case.symbol == symbol and case.indicator_frames:
                expected_frame = case.indicator_frames.get(indicator_name)
                if expected_frame is not None:
                    break
        if expected_frame is None:
            replay_mismatch.add(
                str(row.get("fingerprint")),
                "reference_frame",
                "in-memory indicator frame",
                "missing",
            )
            continue
        try:
            replayed = replay(
                row,
                spec.close.astype(float),
                expected_frame=expected_frame,
            )
        except Exception as exc:
            replay_mismatch.add(
                str(row.get("fingerprint")), "replay", "success", _clip(exc)
            )
            continue
        try:
            frames_ok = _frames_equal(replayed, expected_frame)
        except Exception as exc:
            replay_mismatch.add(
                str(row.get("fingerprint")),
                "replayed_frame",
                "comparable frame",
                _clip(exc),
            )
            continue
        if not frames_ok:
            replay_mismatch.add(
                str(row.get("fingerprint")),
                "replayed_frame",
                "equal to reference",
                "differs",
            )
        linked = links_seen.get(str(row.get("fingerprint")), set())
        expected_for_indicator = {
            case_id
            for case_id, indicator in expected_links.items()
            if indicator == indicator_name and case_id.split("__", 1)[0] == symbol
        }
        if linked != expected_for_indicator:
            link_mismatch.add(
                str(row.get("fingerprint")),
                "case_indicator_series",
                sorted(expected_for_indicator),
                sorted(linked),
            )

    replay_mismatch.finish(
        report,
        expected={"indicator_replay": "stored fingerprint/input/warmup/period replay exactly"},
        evidence="Indicator series replay through the registered unchanged method; fingerprint, input and dates match.",
    )
    linked_cases = {
        case_id for case_ids in links_seen.values() for case_id in case_ids
    }
    missing_links = sorted(set(expected_links) - linked_cases)
    if missing_links:
        link_mismatch.add(
            "coverage",
            "linked cases",
            sorted(expected_links),
            missing_links[:max_samples],
        )
    link_mismatch.finish(
        report,
        expected={"links": "each carry-over case linked to its own indicator series"},
        evidence="OPT07: case_indicator_series links match the actual SMA105/3LB case usage.",
    )


def _frames_equal(left: pd.DataFrame, right: pd.DataFrame) -> bool:
    if not isinstance(left, pd.DataFrame) or not isinstance(right, pd.DataFrame):
        return False
    if not left.index.equals(right.index):
        return False
    if list(left.columns) != list(right.columns):
        return False
    for column in left.columns:
        left_values = left[column]
        right_values = right[column]
        if pd.api.types.is_bool_dtype(left_values) or pd.api.types.is_integer_dtype(left_values):
            if not np.array_equal(left_values.astype(object), right_values.astype(object)):
                return False
        elif pd.api.types.is_float_dtype(left_values):
            if not np.allclose(
                left_values.to_numpy(dtype=float),
                right_values.to_numpy(dtype=float),
                rtol=NUMERIC_REL_TOL,
                atol=NUMERIC_ABS_TOL,
                equal_nan=True,
            ):
                return False
        else:
            if list(left_values.astype(str)) != list(right_values.astype(str)):
                return False
    return True


def _verify_opt07_fixture(report: _Report, *, max_samples: int) -> None:
    try:
        indicator_methods = _indicator_module()
        fingerprint = indicator_methods.series_fingerprint
    except Exception as exc:  # pragma: no cover
        report.failed(
            "opt07_fingerprint_fixture",
            {"fingerprint": "series_fingerprint available"},
            {"error": _clip(exc)},
            "The registered indicator fingerprint function is unavailable.",
        )
        return
    base = {
        "indicator_name": "sma105",
        "asset_id": "US.SPY.YAHOO.ADJUSTED_OHLC",
        "input_hash": "a" * 64,
        "price_basis": "yahoo_auto_adjusted_ohlc",
        "parameters": {"days": 105},
        "algorithm_version": "sma105_v1|code:" + "b" * 64 + "|deps:" + "c" * 64,
        "warmup_start": "2007-01-03",
        "calculation_start": "2007-06-05",
        "calculation_end": "2026-11-20",
    }
    mismatch = _Mismatch("opt07_fingerprint_fixture", max_samples)
    try:
        baseline = fingerprint(**base)
    except Exception as exc:
        report.failed(
            "opt07_fingerprint_fixture",
            {"fingerprint": "canonical dimensions"},
            {"error": _clip(exc)},
            "Fingerprint fixture could not be constructed.",
        )
        return
    if fingerprint(**base) != baseline:
        mismatch.add("fixture", "deterministic", baseline, fingerprint(**base))
    for field, value in (
        ("input_hash", "d" * 64),
        ("price_basis", "close"),
        ("parameters", {"days": 106}),
        ("algorithm_version", "sma105_v2|code:" + "e" * 64 + "|deps:" + "f" * 64),
        ("warmup_start", "2007-01-04"),
        ("calculation_start", "2007-06-06"),
        ("calculation_end", "2026-11-19"),
    ):
        changed = dict(base)
        changed[field] = value
        if fingerprint(**changed) == baseline:
            mismatch.add(field, "changed dimension", "different fingerprint", "same")
    mismatch.finish(
        report,
        expected={"same_dimensions": "same fingerprint", "changed_dimension": "different fingerprint"},
        evidence="OPT07 fingerprint identity covers input, basis, parameters, algorithm version, warmup and calculation period.",
    )


# ---------------------------------------------------------------------------
# public entry point
# ---------------------------------------------------------------------------


def verify(
    run_db: str | os.PathLike[str],
    *,
    source_0005: str | os.PathLike[str] | None = None,
    input_dir: str | os.PathLike[str] | None = None,
    inputs: Sequence[Any] | None = None,
    expected_symbols: Sequence[str] | None = None,
    expect_cases: int | None = None,
    reference: ReferenceStudy | None = None,
    build_reference: bool = True,
    require_indicator_metadata: bool = True,
    indicator_replay: Callable[..., pd.DataFrame] | None = None,
    source_run_dir: str | os.PathLike[str] | None = None,
    max_samples: int = MAX_SAMPLES,
    include_private: bool = True,
    case_ids: Sequence[str] | None = None,
    public_case_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Verify a carry-over schema v3 Run read-only against a fresh reference.

    ``inputs`` may supply already loaded frozen specs (mainly for tests).  The
    default loads ``source_0005/source_snapshot``.  ``reference`` may supply the
    already built in-memory study to avoid recomputing it; otherwise it is
    built with :func:`build_reference_study`.

    ``source_run_dir`` is accepted as the pipeline's alias for ``source_0005``.
    ``expect_cases`` is an optional caller expectation; it is validated against
    the independently derived case count, never used to weaken the case set.

    ``case_ids`` selects the exact logical cases this Run must contain.  The
    default ``None`` preserves the archived 72-case contract (seven public plus
    two private per asset).  Future Runs pass
    ``carryover.FUTURE_DEFAULT_CASE_IDS`` (six public plus two private per
    asset, 64 total); the retired ``FIXMATCH_TREND2`` is then forbidden while
    the private Contra match is still required.  ``public_case_ids`` may repeat
    the selection's public cases and must name exactly the same set.
    """

    selection = resolve_case_selection(case_ids, public_case_ids)
    report = _Report()
    limitations: list[str] = [
        "Verification is read-only and never reruns the archived writer, fetches data or blends sources.",
        "The reference uses the production Runtime through concept_engine/carryover primitives only; it does not import the Run pipeline.",
        "Field comparisons use abs 1e-9 + rel 1e-9; internal NAV/holdings identities use 1e-6.",
        "OPT08 is a structural index/plan audit; no timing benchmark or storage optimization is claimed.",
        "Bounded evidence contains clipped scalar samples only; raw rows are never returned.",
    ]
    stale_path_audit = {
        "status": "not_applicable",
        "reason": (
            "This independent verifier imports neither the Run writer nor the "
            "pipeline; it consumes only physical schema v3 tables and the "
            "unchanged Runtime strategy primitives."
        ),
        "checked": [],
        "legacy_modules_used": [],
    }
    run_path = _resolve_db(run_db)
    source_root = Path(
        source_run_dir
        or source_0005
        or Path(__file__).resolve().parents[3]
        / "runs"
        / "gold_trend_research"
        / "r01"
        / "20261129-0005"
    )
    if not (source_root / "source_snapshot").is_dir():
        approved_source = (
            Path(__file__).resolve().parents[3]
            / "runs"
            / "gold_trend_research"
            / "r01"
            / "20261129-0005"
        )
        if (approved_source / "source_snapshot").is_dir():
            source_root = approved_source
    frozen_dir = Path(input_dir) if input_dir is not None else source_root / "source_snapshot"
    if not run_path.is_file():
        report.failed(
            "run_present",
            {"db": run_path.name},
            {"exists": False},
            "The schema v3 Run database does not exist.",
        )
        result = report.result()
        result.update(
            {
                "counts": {},
                "derived": {},
                "stale_path_audit": stale_path_audit,
                "limitations": limitations,
            }
        )
        return result

    try:
        loaded_inputs = (
            list(inputs) if inputs is not None else load_frozen_inputs(frozen_dir)
        )
        symbols = (
            tuple(expected_symbols)
            if expected_symbols is not None
            else tuple(spec.symbol for spec in loaded_inputs)
        )
        derived = derive_common_active_start(
            {spec.symbol: spec.close.astype(float) for spec in loaded_inputs}
        )
    except Exception as exc:
        report.failed(
            "inputs_load",
            {"frozen_inputs": "readable and eligible"},
            {"error": _clip(exc), "type": type(exc).__name__},
            "The frozen inputs could not be loaded or the common active start could not be derived.",
        )
        result = report.result()
        result.update(
            {
                "counts": {},
                "derived": {},
                "stale_path_audit": stale_path_audit,
                "limitations": limitations,
            }
        )
        return result

    critical_paths: list[Path] = [run_path]
    snapshot_dir = frozen_dir
    if snapshot_dir.is_dir():
        critical_paths.extend(
            sorted(path for path in snapshot_dir.rglob("*") if path.is_file())
        )
    manifest_path = source_root / "manifest.json"
    if manifest_path.is_file():
        critical_paths.append(manifest_path)
    before = _snapshot_paths(critical_paths)

    try:
        connection = _connect_readonly(run_path)
    except Exception as exc:
        report.failed(
            "run_readable",
            {"db": "read-only connection"},
            {"error": _clip(exc), "type": type(exc).__name__},
            "The Run database could not be opened read-only.",
        )
        result = report.result()
        result.update(
            {
                "counts": {},
                "derived": {},
                "stale_path_audit": stale_path_audit,
                "limitations": limitations,
            }
        )
        return result
    counts: dict[str, Any] = {}
    try:
        _verify_schema(report, connection, max_samples=max_samples)
        if not set(REQUIRED_TABLES) <= set(_table_names(connection)):
            raise _SkipInspection("canonical tables missing")
        metadata, _duplicates = _load_metadata(connection)
        _verify_metadata(
            report,
            metadata,
            derived=derived,
            inputs=loaded_inputs,
            max_samples=max_samples,
            selection=selection,
        )
        cross = cross_check_active_start(
            loaded_inputs, derived, max_samples=max_samples
        )
        if cross.get("status") == "pass":
            report.passed(
                "active_start_cross_check",
                {"registry": "same derived start"},
                {
                    "active_start": cross.get("active_start"),
                    "warmup_sessions": cross.get("warmup_sessions"),
                },
                "Independent SMA105/3LB derivation agrees with the registered indicator methods.",
            )
        else:
            report.failed(
                "active_start_cross_check",
                {"registry": "same derived start"},
                {
                    "error": cross.get("error"),
                    "mismatches": cross.get("mismatches"),
                    "samples": cross.get("samples"),
                },
                "Independent derivation disagrees with the registered indicator methods.",
            )
        _verify_inputs(
            report,
            connection,
            metadata,
            loaded_inputs,
            derived=derived,
            max_samples=max_samples,
        )

        snapshot_check = verify_source_snapshot(
            source_root,
            expected_tree_sha=str(metadata.get("source_snapshot_tree_sha256") or "") or None,
            expected_manifest_sha=str(metadata.get("source_manifest_sha256") or "") or None,
        )
        if snapshot_check.get("ok"):
            report.passed(
                "source_snapshot_hash",
                {"source_snapshot": "manifest and tree hashes match"},
                {
                    "tree_sha256": snapshot_check.get("tree_sha256"),
                    "files": snapshot_check.get("files"),
                },
                "Frozen source snapshot file set, individual hashes, tree hash and manifest hash match.",
            )
        else:
            report.failed(
                "source_snapshot_hash",
                {"source_snapshot": "manifest and tree hashes match"},
                {"error": snapshot_check.get("error")},
                "Frozen source snapshot hashes are inconsistent with recorded metadata.",
            )

        reference_study = reference
        if reference_study is None and build_reference:
            try:
                reference_study = build_reference_study(
                    loaded_inputs,
                    include_private=include_private,
                    case_ids=None if case_ids is None else selection.case_ids,
                    public_case_ids=(
                        None
                        if public_case_ids is None
                        else selection.public_case_ids
                    ),
                )
                report.passed(
                    "reference_build",
                    {"reference": "fresh in-memory Runtime"},
                    {
                        "cases": len(reference_study.cases),
                        "active_start": _date_text(reference_study.active_start),
                        "warmup_sessions": reference_study.warmup_sessions,
                    },
                    "Fresh in-memory reference built from frozen inputs and the independently derived active period.",
                )
            except Exception as exc:
                report.failed(
                    "reference_build",
                    {"reference": "fresh in-memory Runtime"},
                    {"error": _clip(exc)},
                    "The independent reference could not be built; reference comparisons are skipped.",
                )
                reference_study = None
        elif reference_study is None:
            report.not_applicable(
                "reference_build",
                {"reference": "fresh in-memory Runtime"},
                {"skipped": True},
                "Reference building was explicitly disabled.",
            )

        cases = _verify_case_set(
            report,
            connection,
            metadata,
            expected_symbols=symbols,
            reference=reference_study,
            max_samples=max_samples,
            selection=selection,
        )
        derived_total = len(symbols) * selection.cases_per_asset
        if expect_cases is not None:
            if int(expect_cases) != derived_total:
                report.failed(
                    "expected_case_count",
                    {"cases": derived_total},
                    {"caller_expect_cases": int(expect_cases)},
                    "The caller's case count must equal the independently derived "
                    f"symbol x {selection.cases_per_asset} case set.",
                )
            else:
                report.passed(
                    "expected_case_count",
                    {"cases": derived_total},
                    {"caller_expect_cases": int(expect_cases)},
                    "The caller's expected case count matches the derived approved set.",
                )

        if reference_study is not None:
            if set(cases) != set(reference_study.cases):
                report.failed(
                    "reference_case_set",
                    {"cases": len(reference_study.cases)},
                    {"cases": len(cases)},
                    "Archived case set differs from the independent reference case set.",
                )
            else:
                report.passed(
                    "reference_case_set",
                    {"cases": len(reference_study.cases)},
                    {"cases": len(cases)},
                    "Archived and reference case sets are identical.",
                )
            _verify_case_metrics(
                report, cases, reference_study, max_samples=max_samples
            )
            _verify_case_state(
                report, connection, cases, reference_study, max_samples=max_samples
            )
            _verify_case_holdings(
                report, connection, cases, reference_study, max_samples=max_samples
            )
            _verify_case_decisions(
                report, connection, cases, reference_study, max_samples=max_samples
            )
            _verify_case_fills(
                report, connection, cases, reference_study, max_samples=max_samples
            )
            _verify_calibration(
                report, cases, reference_study, metadata, max_samples=max_samples
            )
            _verify_indicator_metadata(
                report,
                connection,
                metadata,
                reference_study,
                require_metadata=require_indicator_metadata,
                replay=indicator_replay,
                max_samples=max_samples,
            )
        else:
            for check_id in (
                "reference_case_set",
                "case_metrics",
                "case_metrics_json_opt05",
                "case_state",
                "prestart_state",
                "asset_holdings_opt02_opt06",
                "valuation_override_opt02",
                "case_decisions_opt03",
                "decision_targets_opt03",
                "case_fills",
                "case_costs",
                "calibration_ex_post",
                "indicator_metadata_present",
                "indicator_rows_opt07",
                "indicator_replay",
                "indicator_links_opt07",
            ):
                report.not_applicable(
                    check_id,
                    {"reference": "fresh in-memory Runtime"},
                    {"skipped": True},
                    "Reference was not built.",
                )
            _verify_opt07_fixture(report, max_samples=max_samples)

        _verify_accounting(report, connection, cases, max_samples=max_samples)
        plans = verify_opt08_query_plans(connection, max_samples=max_samples)
        if plans["status"] == "pass":
            report.passed(
                "opt08_query_plans",
                {"key_lookups": "indexed"},
                {"plans": plans["plans"]},
                "OPT08 structural audit: key case lookups use declared indexes; no timing benchmark is claimed.",
            )
        else:
            report.failed(
                "opt08_query_plans",
                {"key_lookups": "indexed"},
                {"plans": plans["plans"]},
                "OPT08: a key case lookup scanned the table.",
            )

        counts = {
            "tables": len(_table_names(connection)),
            "views": len(_table_names(connection, "view")),
            "cases": len(cases),
            "assets": _count(connection, "assets") or 0,
            "input_prices": _count(connection, "input_prices") or 0,
            "case_state": _count(connection, "case_state") or 0,
            "asset_holdings": _count(connection, "asset_holdings") or 0,
            "decisions": _count(connection, "decisions") or 0,
            "decision_targets": _count(connection, "decision_targets") or 0,
            "fills": _count(connection, "fills") or 0,
            "case_benchmarks": _count(connection, "case_benchmarks") or 0,
            "source_files": _count(connection, "source_files") or 0,
        }
    except _SkipInspection as exc:
        for check_id in (
            "run_metadata_required",
            "run_metadata_values",
            "input_assets",
            "input_prices_replay",
            "input_calendar",
            "source_files_manifest",
            "source_snapshot_hash",
            "reference_case_set",
            "case_set_exact",
            "case_identity",
            "case_parameters_opt05",
            "case_asset_paths",
            "case_benchmarks",
            "case_metrics",
            "case_metrics_json_opt05",
            "case_state",
            "prestart_state",
            "asset_holdings_opt02_opt06",
            "valuation_override_opt02",
            "case_decisions_opt03",
            "decision_targets_opt03",
            "case_fills",
            "case_costs",
            "case_accounting",
            "calibration_ex_post",
            "indicator_metadata_present",
            "indicator_rows_opt07",
            "indicator_replay",
            "indicator_links_opt07",
            "opt08_query_plans",
        ):
            report.not_applicable(
                check_id,
                {"canonical_tables": "present"},
                {"skipped": _clip(exc)},
                "Dependent checks cannot run because canonical schema v3 tables are missing.",
            )
    except Exception as exc:  # pragma: no cover - defensive boundary
        report.failed(
            "verification_execution",
            {"inspection": "complete"},
            {"error": _clip(exc), "type": type(exc).__name__},
            "Unexpected inspection error; earlier checks remain recorded.",
        )
    finally:
        connection.close()
        after = _snapshot_paths(critical_paths)

    mismatch = _Mismatch("source_immutability", max_samples)
    for path, digest in before.items():
        now = after.get(path)
        if now is None:
            mismatch.add(path, "exists", True, False)
        elif now["sha256"] != digest["sha256"] or now["bytes"] != digest["bytes"]:
            mismatch.add(path, "sha256/bytes", digest["sha256"], now["sha256"])
    mismatch.finish(
        report,
        expected={"source_and_run_files": "unchanged during verification"},
        evidence="The frozen source snapshot and the Run database hashes are identical before and after read-only verification.",
    )

    result = report.result()
    result.update(
        {
            "counts": counts,
            "derived": {
                "active_start": _date_text(derived.active_start),
                "active_end": _date_text(derived.active_end),
                "warmup_start": _date_text(derived.warmup_start),
                "warmup_sessions": derived.warmup_sessions,
                "common_eligibility": _date_text(derived.common_eligibility),
                "per_symbol": derived.per_symbol,
            },
            "stale_path_audit": stale_path_audit,
            "limitations": limitations,
        }
    )
    return result


__all__ = [
    "CONTRACT_VERSION",
    "SCHEMA_VERSION",
    "CaseSelection",
    "DerivedWarmup",
    "FUTURE_CASE_IDS",
    "HISTORIC_CASE_IDS",
    "ReferenceCase",
    "ReferenceStudy",
    "build_reference_study",
    "calendar_sha256",
    "close_series_hash",
    "cross_check_active_start",
    "derive_common_active_start",
    "input_fingerprint_payload",
    "load_frozen_inputs",
    "recompute_input_fingerprint",
    "resolve_case_selection",
    "verify",
    "verify_opt08_query_plans",
    "verify_source_snapshot",
]
