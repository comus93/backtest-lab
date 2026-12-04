"""Execution preparation for the Gold Trend Research r02 FULL study.

The approved r02 design is a 20-case, single-asset study: five US-listed ETFs
(SPY, GLD, MCHI, INDA, EWJ) x four strategies (Buy & Hold, the r01 Trend 2.5
carry-over, the new three-line-break pyramid and SMA50 deviation pyramiding).  The shared FrameWork
contract is the official FULL baseline ``gold_trend_research/r01/20261201-0002``:
schema version 3 (zero views), the 7 published research artifacts and the
existing read-only staging/verification discipline.

This module deliberately separates three concerns:

``inspect_stock_coverage`` / ``prepare_r02_study``
    Read ``stock.db`` through a read-only URI, report per-asset coverage and
    fail closed on every unresolved input/policy decision.  Preparation never
    creates a Run directory and never executes a strategy.
``execute_r02_run``
    The library-only execution path for an explicitly ready plan.  It calls
    the shared :mod:`backtest_lab.full_archive.runner` lifecycle, so Run id,
    staging/resume, export ordering, verification, immutable local
    finalization and Catalog registration are framework responsibilities.  A
    production plan reads the approved 2013-01-01..2026-11-06 window from
    ``stock.db`` on the approved adjusted-close basis with integer research
    units; every data/policy blocker must be cleared and execution needs a
    separate approval.
``export_r02_research`` / ``write_r02_artifacts``
    r02-specific comparison edges plus the common standard Research Output
    exporter, and the r02 manifest/verification extension.  Period artifacts
    reuse :mod:`backtest_lab.full_archive.periods`.

No existing Run archive, staging directory or r01 source is modified.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import numpy as np
import pandas as pd

from backtest_lab.analysis import average_monthly_turnover, raw_ffn_stats, stat_value
from backtest_lab.full_archive import export as export_module
from backtest_lab.full_archive import market
from backtest_lab.full_archive import manifest as manifest_module
from backtest_lab.full_archive import native as native_module
from backtest_lab.full_archive import native_pipeline
from backtest_lab.full_archive import runner as runner_module
from backtest_lab.full_archive import validation as validation_module
from backtest_lab.full_archive.native import RunWriter
from backtest_lab.full_archive.periods import build_analysis as build_period_analysis

STRATEGY_ID = "gold_trend_research"
REVISION = "r02"
BUILDER = "backtest_lab.full_archive.r02_pipeline"
BUILDER_VERSION = 1
PROFILE = "FULL"
SCHEMA_VERSION = 3
CONTRACT_VERSION = "2.1"

BASELINE_RUN_KEY = f"{STRATEGY_ID}/r01/20261201-0002"
BASELINE_RUN_DIR = (
    native_pipeline.REPO_ROOT / "runs" / STRATEGY_ID / "r01" / "20261201-0002"
)

INITIAL_CASH = 1_000_000.0
INITIAL_PERFORMANCE = 100.0
TRANSACTION_COST_RATE = 0.0005
FEE_RATE = 0.00015
SLIPPAGE_BPS = 3.5
SLIPPAGE_RATE = SLIPPAGE_BPS / 10_000.0

REQUESTED_START = "2013-01-01"
REQUESTED_END = "2026-11-06"
WARMUP_START = "2012-01-01"
CURRENCY = "USD"
CALENDAR = "XNYS"
TIMEZONE = "America/New_York"
EXCHANGE = "ETF/US"

APPROVED_PRICE_BASIS = "adj_close_ratio"
APPROVED_SHARE_SEMANTICS = "integer_research_units"
BASE_QUERY_TIMEOUT_SECONDS = 30.0
MIN_WARMUP_CONFIRMED_LINES = 3
CALENDAR_ARTIFACT_KEYS = (
    "calendar",
    "provider",
    "provider_version",
    "approved",
    "coverage_start",
    "coverage_end",
    "sessions",
)

DEFAULT_STOCK_DB = market.DEFAULT_STOCK_DB

ASSET_SYMBOLS = ("SPY", "GLD", "MCHI", "INDA", "EWJ")
ASSET_LABELS = {
    "SPY": "S&P 500 ETF",
    "GLD": "Gold ETF",
    "MCHI": "MSCI China ETF",
    "INDA": "MSCI India ETF",
    "EWJ": "MSCI Japan ETF",
}
STRATEGY_TOKENS = ("BH", "TREND25", "PYRAMID", "SMA50")
CASE_KINDS = {
    "BH": "BH", "TREND25": "TREND25", "PYRAMID": "PYRAMID", "SMA50": "SMA50"
}
CASE_LABELS = {
    "BH": "Buy & Hold",
    "TREND25": "Trend 2.5",
    "PYRAMID": "3LB Pyramiding",
    "SMA50": "SMA50 Deviation Pyramiding",
}
EXPECTED_CASES = len(ASSET_SYMBOLS) * len(STRATEGY_TOKENS)

DEFAULT_PYRAMID_PARAMS = {
    "order_ratio": 0.10,
    "entry_multiplier": 1.0,
    "buy_multiplier": 1.2,
    "exit_multiplier": 2.0,
    "sell_multiplier": 2.0,
}
DEFAULT_SMA50_PARAMS = {
    "order_ratio": 0.10,
    "entry_multiplier": 1.0,
    "buy_multiplier": 1.0,
    "exit_multiplier": 2.0,
    "sell_multiplier": 2.0,
}
TREND25_PARAMS = {
    "k_up": 2.5,
    "k_down": 2.0,
    "initial_target": 0.6,
}

PRICE_BASIS_BY_TOKEN = {
    "adj_close_ratio": market.ADJUSTED_RATIO_PRICE_BASIS,
    "raw_ohlc": market.RAW_PRICE_BASIS,
}
PRODUCTION_PRICE_BASES = {"adj_close_ratio"}
SHARE_SEMANTICS_TOKENS = {
    "integer_research_units",
}
FIXTURE_METADATA_TABLE = "r02_fixture_metadata"
FIXTURE_CALENDAR_TABLE = "r02_fixture_calendar"
MAX_FIXTURE_CALENDAR_DAYS = 1100
LISTING_PROVENANCE = {
    "INDA": {
        "first_session": "2012-02-03",
        "source": (
            "https://www.cboe.com/us/equities/listings/listed_products/"
            "symbols/INDA"
        ),
    },
}
CALENDAR_SOURCE_PRICE_DATES = "shared_price_dates"
CALENDAR_SOURCE_APPROVED = "approved_independent_calendar"
CALENDAR_SOURCE_FIXTURE = "fixture_calendar"

PUBLISHED_CSVS = (
    "summary.csv",
    "comparison.csv",
    "annual.csv",
    "regime.csv",
    "underperformance_periods.csv",
)
PUBLISHED_DOCUMENTS = ("manifest.json", "verification.json")
PUBLISHED_ARTIFACTS = (*PUBLISHED_DOCUMENTS, *PUBLISHED_CSVS)


_DAYS_PER_YEAR = 365.25
_MAX_MESSAGE_CHARS = 700


class R02PipelineError(RuntimeError):
    """Base class for r02 preparation/execution failures."""


class R02RunBlocked(R02PipelineError):
    """A real run was requested while a data/policy blocker remains open."""

    def __init__(self, blockers: Sequence["R02Blocker"]) -> None:
        self.blockers = tuple(blockers)
        codes = ", ".join(blocker.code for blocker in self.blockers) or "unknown"
        super().__init__(f"r02 execution is blocked: {codes}")


class R02EngineUnavailable(R02PipelineError):
    """The r02 strategy adapter is missing or does not match its contract."""


class R02ExportError(R02PipelineError):
    """A Research Output could not be derived from the canonical Run DB."""


@dataclass(frozen=True)
class R02Blocker:
    code: str
    message: str
    subject: str | None = None

    def as_dict(self) -> dict[str, Any]:
        payload = {"code": self.code, "message": self.message}
        if self.subject is not None:
            payload["subject"] = self.subject
        return payload


@dataclass(frozen=True)
class AssetCoverage:
    symbol: str
    ticker: str
    rows: int
    first_date: str | None
    last_date: str | None
    null_ohlc: int
    null_adj_close: int
    nonpositive_close: int
    nonpositive_adj_close: int
    countries: tuple[str, ...]
    exchanges: tuple[str, ...]
    warmup_rows: int = 0
    warmup_last_date: str | None = None
    warmup_direction: int = 0
    warmup_confirmed_lines: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "ticker": self.ticker,
            "rows": self.rows,
            "first_date": self.first_date,
            "last_date": self.last_date,
            "null_ohlc": self.null_ohlc,
            "null_adj_close": self.null_adj_close,
            "nonpositive_close": self.nonpositive_close,
            "nonpositive_adj_close": self.nonpositive_adj_close,
            "countries": list(self.countries),
            "exchanges": list(self.exchanges),
            "warmup_rows": self.warmup_rows,
            "warmup_last_date": self.warmup_last_date,
            "warmup_direction": self.warmup_direction,
            "warmup_confirmed_lines": self.warmup_confirmed_lines,
        }


@dataclass(frozen=True)
class CoverageReport:
    source_db: str
    start_date: str
    end_date: str
    warmup_start: str
    status: str
    union_first: str | None
    union_last: str | None
    union_rows: int
    common_first: str | None
    common_last: str | None
    common_rows: int
    assets: tuple[AssetCoverage, ...]
    blockers: tuple[R02Blocker, ...]
    warnings: tuple[str, ...] = ()
    calendar_source: str = CALENDAR_SOURCE_PRICE_DATES
    calendar_provider: str | None = None
    calendar_provider_version: str | None = None
    calendar_sha256: str | None = None
    calendar_coverage: tuple[str, str] | None = None
    calendar_path: str | None = None
    calendar_bytes: int | None = None
    calendar_provenance: tuple[dict[str, Any], ...] = ()

    @property
    def ready(self) -> bool:
        return self.status == "ready"

    def as_dict(self) -> dict[str, Any]:
        return {
            "source_db": self.source_db,
            "requested_start": self.start_date,
            "requested_end": self.end_date,
            "warmup_start": self.warmup_start,
            "status": self.status,
            "union_first": self.union_first,
            "union_last": self.union_last,
            "union_rows": self.union_rows,
            "common_first": self.common_first,
            "common_last": self.common_last,
            "common_rows": self.common_rows,
            "calendar_source": self.calendar_source,
            "calendar_provider": self.calendar_provider,
            "calendar_provider_version": self.calendar_provider_version,
            "calendar_sha256": self.calendar_sha256,
            "calendar_coverage": (
                list(self.calendar_coverage)
                if self.calendar_coverage is not None
                else None
            ),
            "calendar_path": self.calendar_path,
            "calendar_bytes": self.calendar_bytes,
            "calendar_provenance": [
                dict(item) for item in self.calendar_provenance
            ],
            "assets": [asset.as_dict() for asset in self.assets],
            "blockers": [blocker.as_dict() for blocker in self.blockers],
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class R02CaseSpec:
    case_id: str
    asset: str
    token: str
    kind: str
    label: str
    parameters: Mapping[str, Any]
    case_index: int
    benchmark_case_id: str | None


@dataclass(frozen=True)
class R02StudyPlan:
    source_db: str
    requested_start: str
    requested_end: str
    warmup_start: str
    price_basis: str | None
    share_semantics: str | None
    coverage: CoverageReport
    cases: tuple[R02CaseSpec, ...]
    blockers: tuple[R02Blocker, ...]
    warnings: tuple[str, ...] = ()
    fixture_mode: bool = False
    baseline_run_key: str = BASELINE_RUN_KEY
    baseline_run_dir: str = str(BASELINE_RUN_DIR)
    calendar_source: str = CALENDAR_SOURCE_PRICE_DATES
    calendar_provider: str | None = None
    calendar_provider_version: str | None = None
    calendar_sha256: str | None = None
    calendar_coverage: tuple[str, str] | None = None
    calendar_path: str | None = None
    calendar_bytes: int | None = None
    calendar_provenance: tuple[dict[str, Any], ...] = ()

    @property
    def status(self) -> str:
        return "ready" if not self.blockers else "blocked"

    @property
    def ready(self) -> bool:
        return self.status == "ready"

    @property
    def assets(self) -> tuple[str, ...]:
        return ASSET_SYMBOLS

    def as_dict(self) -> dict[str, Any]:
        return {
            "strategy_id": STRATEGY_ID,
            "revision": REVISION,
            "profile": PROFILE,
            "schema_version": SCHEMA_VERSION,
            "contract_version": CONTRACT_VERSION,
            "status": self.status,
            "source_db": self.source_db,
            "requested_start": self.requested_start,
            "requested_end": self.requested_end,
            "warmup_start": self.warmup_start,
            "price_basis": self.price_basis,
            "share_semantics": self.share_semantics,
            "fixture_mode": self.fixture_mode,
            "calendar_source": self.calendar_source,
            "calendar_provider": self.calendar_provider,
            "calendar_provider_version": self.calendar_provider_version,
            "calendar_sha256": self.calendar_sha256,
            "calendar_coverage": (
                list(self.calendar_coverage)
                if self.calendar_coverage is not None
                else None
            ),
            "calendar_path": self.calendar_path,
            "calendar_bytes": self.calendar_bytes,
            "calendar_provenance": [
                dict(item) for item in self.calendar_provenance
            ],
            "expected_cases": EXPECTED_CASES,
            "cases": [
                {
                    "case_id": case.case_id,
                    "asset": case.asset,
                    "token": case.token,
                    "kind": case.kind,
                    "label": case.label,
                    "case_index": case.case_index,
                    "benchmark_case_id": case.benchmark_case_id,
                    "parameters": dict(case.parameters),
                }
                for case in self.cases
            ],
            "coverage": self.coverage.as_dict(),
            "blockers": [blocker.as_dict() for blocker in self.blockers],
            "warnings": list(self.warnings),
            "baseline": baseline_reuse_report(),
        }


@dataclass(frozen=True)
class R02RunResult:
    run_id: str
    run_key: str
    status: str
    staging_dir: str
    final_dir: str | None
    database: str
    research_dir: str
    case_ids: tuple[str, ...]
    artifacts: Mapping[str, Any]
    verification: Mapping[str, Any]
    archived: bool = False


# ---------------------------------------------------------------------------
# static plan and baseline reuse


def build_case_specs() -> tuple[R02CaseSpec, ...]:
    """Return the deterministic 20-case universe in execution order."""

    cases: list[R02CaseSpec] = []
    for asset_index, symbol in enumerate(ASSET_SYMBOLS):
        benchmark_id = f"{symbol}__BH"
        for token_index, token in enumerate(STRATEGY_TOKENS[:-1]):
            case_id = f"{symbol}__{token}"
            if token == "BH":
                parameters: dict[str, Any] = {"target": 1.0}
            elif token == "TREND25":
                parameters = dict(TREND25_PARAMS)
            else:
                parameters = {
                    **DEFAULT_PYRAMID_PARAMS,
                    "execution_rule": "next_eligible_close",
                    "transaction_cost_rate": TRANSACTION_COST_RATE,
                }
            cases.append(
                R02CaseSpec(
                    case_id=case_id,
                    asset=symbol,
                    token=token,
                    kind=CASE_KINDS[token],
                    label=CASE_LABELS[token],
                    parameters=parameters,
                    case_index=asset_index * len(STRATEGY_TOKENS[:-1]) + token_index + 1,
                    benchmark_case_id=None if token == "BH" else benchmark_id,
                )
            )
    # The approved fifteen cases retain their exact order and indices.  The
    # SMA50 extension is appended once per asset, with the next five indices.
    for offset, symbol in enumerate(ASSET_SYMBOLS):
        cases.append(
            R02CaseSpec(
                case_id=f"{symbol}__SMA50",
                asset=symbol,
                token="SMA50",
                kind="SMA50",
                label=CASE_LABELS["SMA50"],
                parameters={
                    **DEFAULT_SMA50_PARAMS,
                    "execution_rule": "next_eligible_close",
                    "transaction_cost_rate": TRANSACTION_COST_RATE,
                },
                case_index=15 + offset + 1,
                benchmark_case_id=f"{symbol}__BH",
            )
        )
    if len(cases) != EXPECTED_CASES:
        raise R02PipelineError(
            f"internal case universe has {len(cases)} cases, expected {EXPECTED_CASES}"
        )
    return tuple(cases)


def baseline_reuse_report() -> dict[str, Any]:
    """Describe what the official 0002 FULL baseline can and cannot provide."""

    return {
        "framework_run_key": BASELINE_RUN_KEY,
        "framework_run_dir": str(BASELINE_RUN_DIR),
        "reused": [
            "schema version 3 RunWriter and physical DDL (zero views)",
            "read-only stock.db MarketSnapshot contract",
            "durable local staging, close/hash and atomic rename discipline",
            "regime_registry_v1 / HWM_RELATIVE / ROLLING_RETURN analysis engine",
            "7-artifact Research Output naming and manifest/verification contract",
        ],
        "not_reused": [
            "0002's 72-case/8-asset case universe and calibrated fixed matches",
            "0002's r01 concept_analysis comparison pairs",
            "0002's frozen 2007-2026 Yahoo snapshot and its result values",
        ],
        "reason": (
            "r02 is a new 20-case study over a different 2012-2026 stock.db "
            "input window; only the framework/contract is reusable, never the "
            "historical result rows."
        ),
    }


# ---------------------------------------------------------------------------
# coverage inspection


def _connect_readonly(
    path: Path, *, timeout_seconds: float = BASE_QUERY_TIMEOUT_SECONDS
) -> sqlite3.Connection:
    connection = market.connect_readonly(path, timeout_seconds=timeout_seconds)
    connection.execute("PRAGMA query_only=ON")
    return connection


def _quote_identifier(value: str) -> str:
    """Quote a schema identifier read from sqlite_master."""

    if not value or "\x00" in value or not isinstance(value, str):
        raise R02ExportError("invalid schema identifier")
    return '"' + value.replace('"', '""') + '"'


def _warmup_state(
    connection: sqlite3.Connection,
    symbol: str,
    *,
    warmup_start: str,
    active_start: str,
) -> tuple[int, str | None, int, int]:
    """Return the confirmed 3LB state at the last session before the active window."""

    rows = connection.execute(
        "SELECT Date, AdjClose FROM global_price "
        "WHERE ticker=? AND Date>=? AND Date<? "
        "AND AdjClose IS NOT NULL AND AdjClose>0 ORDER BY Date",
        (symbol, warmup_start, active_start),
    ).fetchall()
    if not rows:
        return 0, None, 0, 0
    index = pd.to_datetime([str(row[0]) for row in rows])
    values = pd.Series([float(row[1]) for row in rows], index=index, name=symbol)
    from backtest_lab.strategies.multi_asset_weekly_sma.line_break import (
        daily_line_break_signals,
    )

    signals = daily_line_break_signals(values, MIN_WARMUP_CONFIRMED_LINES)
    last = signals.iloc[-1]
    return (
        len(rows),
        str(rows[-1][0]),
        int(last["direction"]),
        int(last["confirmed_lines"]),
    )


def _calendar_artifact(
    path: Path,
) -> tuple[dict[str, Any] | None, set[str] | None, R02Blocker | None]:
    """Load a declared independent calendar without inventing any session."""

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return (
            None,
            None,
            R02Blocker(
                "calendar_artifact_invalid",
                f"calendar artifact is not readable JSON: "
                f"{type(exc).__name__}: {exc}",
                subject=str(path),
            ),
        )
    if not isinstance(payload, Mapping):
        return (
            None,
            None,
            R02Blocker(
                "calendar_artifact_invalid",
                "calendar artifact must be a JSON object",
                subject=str(path),
            ),
        )
    missing = [key for key in CALENDAR_ARTIFACT_KEYS if key not in payload]
    if missing:
        return (
            None,
            None,
            R02Blocker(
                "calendar_metadata_incomplete",
                f"calendar artifact is missing keys: {missing}",
                subject=str(path),
            ),
        )
    raw_sessions = payload.get("sessions")
    if not isinstance(raw_sessions, list):
        return (
            None,
            None,
            R02Blocker(
                "calendar_artifact_invalid",
                "calendar artifact sessions must be a list",
                subject=str(path),
            ),
        )
    sessions = {
        str(value).strip()
        for value in raw_sessions
        if isinstance(value, str) and value.strip()
    }
    if len(sessions) != len(raw_sessions):
        return (
            None,
            None,
            R02Blocker(
                "calendar_artifact_invalid",
                "calendar artifact sessions must be unique non-empty dates",
                subject=str(path),
            ),
        )
    metadata = dict(payload)
    metadata["sessions"] = sorted(sessions)
    return metadata, sessions, None


def preserve_calendar_artifact(
    source: str | os.PathLike[str], staging_dir: str | os.PathLike[str]
) -> dict[str, Any]:
    """Copy the approved calendar artifact into the Run's source snapshot.

    The original locator is temporary by nature; the Run keeps a durable,
    hashed copy so the calendar can be re-checked after the source disappears.
    """

    source_path = Path(source)
    staging = Path(staging_dir)
    if not source_path.is_file():
        raise R02PipelineError(f"calendar artifact disappeared: {source_path}")
    target = staging / "source_snapshot" / "calendar" / source_path.name
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        raise R02PipelineError(
            f"refusing to overwrite preserved calendar: {target}"
        )
    shutil.copyfile(source_path, target)
    return {
        "original_locator": str(source_path.resolve()),
        "preserved_path": target.relative_to(staging).as_posix(),
        "bytes": target.stat().st_size,
        "sha256": native_pipeline._sha256_file(target),
        "status": "preserved",
    }


def _frame_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (np.floating, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.bool_, bool)):
        return bool(value)
    return value


def frame_summary(frame: pd.DataFrame) -> dict[str, Any]:
    """Compact digest of an actual signal frame (dates, values, blocks).

    The full indicator series is never persisted.  This summary is the
    execution-time evidence used to compare the real signals with the
    registered method replay.  NaN values remain null in the canonical digest;
    SMA50 rows cover the true warm-up dates through ``delta``.
    """

    if not isinstance(frame, pd.DataFrame) or frame.empty:
        raise R02PipelineError("indicator frame must be a non-empty DataFrame")
    columns = [str(column) for column in frame.columns]
    rows: list[list[Any]] = []
    for stamp, row in frame.iterrows():
        date = (
            stamp.date().isoformat()
            if hasattr(stamp, "date")
            else str(stamp)[:10]
        )
        rows.append([date, *[_frame_value(row[column]) for column in columns]])
    payload = {"columns": columns, "rows": rows}
    summary: dict[str, Any] = {
        "rows": len(frame),
        "first_date": rows[0][0],
        "last_date": rows[-1][0],
        "columns": columns,
        "frame_sha256": native_pipeline._sha256_text(
            native_pipeline._canonical_json(payload)
        ),
    }
    if "direction" in frame.columns:
        direction = pd.to_numeric(frame["direction"], errors="coerce")
        summary["direction_positive"] = int((direction > 0).sum())
        summary["direction_negative"] = int((direction < 0).sum())
        summary["direction_zero"] = int((direction == 0).sum())
        summary["final_direction"] = int(direction.iloc[-1])
    if "reversal" in frame.columns:
        summary["reversal_count"] = int(
            pd.to_numeric(frame["reversal"], errors="coerce").fillna(0).sum()
        )
    if "confirmed_lines" in frame.columns:
        confirmed = pd.to_numeric(
            frame["confirmed_lines"], errors="coerce"
        )
        summary["max_confirmed_lines"] = int(confirmed.max())
        summary["final_confirmed_lines"] = int(confirmed.iloc[-1])
    return summary


def decision_timestamp_digest(timestamps: Sequence[Any]) -> str:
    """Digest of the actual judged decision dates (order preserved)."""

    normalized = [_date_token(value) for value in timestamps]
    if any(value is None for value in normalized):
        raise R02PipelineError("decision timestamp is missing")
    return native_pipeline._sha256_text(
        native_pipeline._canonical_json(normalized)
    )


def build_indicator_metadata(
    *,
    case_id: str,
    asset_id: str,
    price_basis: str,
    closes: pd.Series,
    calculation_start: str,
    calculation_end: str,
    dependency_versions: Mapping[str, Any] | None = None,
) -> tuple[Any, pd.DataFrame]:
    """Registered method metadata plus its computed signal frame.

    ``case_id`` selects the case's approved method; both PYRAMID and SMA50 use
    the same shared method computation/replay APIs.
    """

    from backtest_lab.strategies.gold_trend_research import indicator_methods

    methods = indicator_methods.compute_asset_methods(asset_id, closes)
    indicator_name = (
        indicator_methods.INDICATOR_LINE_BREAK
        if case_id.endswith("__PYRAMID")
        else indicator_methods.INDICATOR_SMA50_DEVIATION
        if case_id.endswith("__SMA50")
        else None
    )
    if indicator_name is None:
        raise R02PipelineError(f"{case_id}: unsupported indicator method")
    metadata = methods.series_metadata(
        indicator_name,
        price_basis=price_basis,
        calculation_start=calculation_start,
        calculation_end=calculation_end,
        dependency_versions=(
            native_pipeline._versions()
            if dependency_versions is None
            else dependency_versions
        ),
        asset_id=asset_id,
    )
    return metadata, methods.frame(indicator_name)


def _run_metadata_value(
    connection: sqlite3.Connection, key: str
) -> Any:
    row = connection.execute(
        "SELECT value_json FROM run_metadata WHERE key=?", (key,)
    ).fetchone()
    if row is None:
        return None
    try:
        return json.loads(str(row[0]))
    except json.JSONDecodeError as exc:
        raise R02PipelineError(
            f"run_metadata.{key} is not valid JSON"
        ) from exc

















def recover_catalog_registration(
    run_dir: str | os.PathLike[str],
    catalog_path: str | os.PathLike[str] | None = None,
    *,
    finished_at_utc: str | None = None,
) -> dict[str, Any]:
    """Recover an archived r02 Run through the shared Runner recovery path.

    The shared function restores the stable completed manifest, re-runs the
    r02 research validation, and reuses the standard Catalog registrar.
    Repeated calls are verified no-ops for the same registration.  Strategy
    cases are never recomputed here.
    """

    final = Path(run_dir).resolve()
    database = final / "research.sqlite"
    if not database.is_file():
        raise R02PipelineError(
            f"archive is incomplete and cannot be recovered: {final}"
        )
    connection = _open_readonly(database)
    try:
        case_count = int(
            connection.execute("SELECT COUNT(*) FROM cases").fetchone()[0]
        )
    finally:
        connection.close()
    registration = runner_module.recover_registration(
        final,
        catalog_path,
        strategy_id=STRATEGY_ID,
        revision=REVISION,
        purpose="user-approved 20-case FULL r02 study",
        spec_path="doc/strategies/20261202-gold-trend-research-r02.md",
        revision_purpose="user-approved 15-case FULL r02 study",
        validator=lambda path: verify_r02_database(
            path, expected_cases=case_count
        ),
    )
    return dict(registration)








def _ticker_mapping(
    connection: sqlite3.Connection, ticker: str
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    rows = connection.execute(
        "SELECT country, Exchange FROM global_ticker WHERE Symbol=?", (ticker,)
    ).fetchall()
    countries = tuple(
        sorted(
            {
                str(row[0]).strip().upper()
                for row in rows
                if row[0] is not None and str(row[0]).strip()
            }
        )
    )
    exchanges = tuple(
        sorted(
            {
                str(row[1]).strip()
                for row in rows
                if row[1] is not None and str(row[1]).strip()
            }
        )
    )
    return countries, exchanges


def _asset_coverage(
    connection: sqlite3.Connection,
    symbol: str,
    *,
    start_date: str,
    end_date: str,
    active_start: str,
) -> AssetCoverage:
    countries, exchanges = _ticker_mapping(connection, symbol)
    row = connection.execute(
        "SELECT COUNT(*), MIN(Date), MAX(Date), "
        "SUM(Open IS NULL OR High IS NULL OR Low IS NULL OR Close IS NULL), "
        "SUM(AdjClose IS NULL), "
        "SUM(Close IS NOT NULL AND Close <= 0), "
        "SUM(AdjClose IS NOT NULL AND AdjClose <= 0) "
        "FROM global_price WHERE ticker=? AND Date BETWEEN ? AND ?",
        (symbol, start_date, end_date),
    ).fetchone()
    warmup_rows, warmup_last, direction, confirmed = _warmup_state(
        connection,
        symbol,
        warmup_start=start_date,
        active_start=active_start,
    )
    return AssetCoverage(
        symbol=symbol,
        ticker=symbol,
        rows=int(row[0] or 0),
        first_date=None if row[1] is None else str(row[1]),
        last_date=None if row[2] is None else str(row[2]),
        null_ohlc=int(row[3] or 0),
        null_adj_close=int(row[4] or 0),
        nonpositive_close=int(row[5] or 0),
        nonpositive_adj_close=int(row[6] or 0),
        countries=countries,
        exchanges=exchanges,
        warmup_rows=warmup_rows,
        warmup_last_date=warmup_last,
        warmup_direction=direction,
        warmup_confirmed_lines=confirmed,
    )


def _date_set(
    connection: sqlite3.Connection,
    symbol: str,
    *,
    start_date: str,
    end_date: str,
) -> set[str]:
    return {
        str(row[0])
        for row in connection.execute(
            "SELECT Date FROM global_price WHERE ticker=? AND Date BETWEEN ? AND ?",
            (symbol, start_date, end_date),
        )
    }


def inspect_stock_coverage(
    db_path: str | os.PathLike[str] | None = None,
    *,
    start_date: str = REQUESTED_START,
    end_date: str = REQUESTED_END,
    warmup_start: str = WARMUP_START,
    symbols: Sequence[str] = ASSET_SYMBOLS,
    fixture_mode: bool = False,
    calendar_path: str | os.PathLike[str] | None = None,
) -> CoverageReport:
    """Inspect source coverage without shortening the approved window.

    The production path reads the approved 2012 warm-up through 2026-11-06
    window and requires that every asset's dates form the exact same shared
    price calendar, that the shared horizon ends on the approved end date, and
    that each asset has an initialized 3LB warm-up.  No holiday is invented and
    no session is dropped.

    ``calendar_path`` names the declared, approved independent artifact; every
    ticker is compared to its sessions from that ticker's own first row
    (warm-up included), and any missing/extra session blocks the plan.
    Official (non-fixture) preparation requires it: without an approved
    artifact the plan stays blocked.  Synthetic fixtures instead declare their
    bounded calendar in ``r02_fixture_calendar``.
    """

    path = Path(db_path or DEFAULT_STOCK_DB).resolve()
    blockers: list[R02Blocker] = []
    warnings: list[str] = []
    expected_calendar: set[str] | None = None
    fixture_metadata: dict[str, str] = {}
    calendar_sessions: set[str] | None = None
    calendar_metadata: dict[str, Any] = {}
    calendar_source = CALENDAR_SOURCE_PRICE_DATES
    calendar_sha256: str | None = None
    calendar_artifact_path: str | None = None
    calendar_artifact_bytes: int | None = None
    if fixture_mode and calendar_path is not None:
        blockers.append(
            R02Blocker(
                "fixture_calendar_conflict",
                "fixture_mode declares its calendar in "
                f"{FIXTURE_CALENDAR_TABLE}; calendar_path must not be supplied",
            )
        )
    elif calendar_path is not None:
        artifact_path = Path(calendar_path)
        if not artifact_path.is_file():
            blockers.append(
                R02Blocker(
                    "calendar_artifact_missing",
                    f"declared calendar artifact does not exist: {artifact_path}",
                    subject=str(artifact_path),
                )
            )
        else:
            calendar_artifact_path = str(artifact_path.resolve())
            calendar_artifact_bytes = artifact_path.stat().st_size
            calendar_metadata, calendar_sessions, error = _calendar_artifact(
                artifact_path
            )
            if error is not None:
                blockers.append(error)
                calendar_sessions = None
            else:
                calendar_source = CALENDAR_SOURCE_APPROVED
                calendar_sha256 = native_pipeline._sha256_file(artifact_path)
    else:
        if not fixture_mode:
            blockers.append(
                R02Blocker(
                    "approved_calendar_missing",
                    "official r02 execution requires a declared/approved "
                    "independent XNYS trading-day calendar artifact; none was "
                    "supplied, and no holiday or session is inferred",
                )
            )
    if not path.is_file():
        blocker = R02Blocker(
            "stock_db_missing",
            f"stock.db does not exist: {path}",
            subject=str(path),
        )
        return CoverageReport(
            source_db=str(path),
            start_date=start_date,
            end_date=end_date,
            warmup_start=warmup_start,
            status="blocked",
            union_first=None,
            union_last=None,
            union_rows=0,
            common_first=None,
            common_last=None,
            common_rows=0,
            assets=(),
            blockers=(blocker,),
            calendar_source=calendar_source,
            calendar_sha256=calendar_sha256,
        )

    connection = _connect_readonly(path)
    try:
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name IN ('global_price','global_ticker')"
            )
        }
        missing = sorted({"global_price", "global_ticker"} - tables)
        if missing:
            blocker = R02Blocker(
                "stock_db_schema_missing",
                f"stock.db is missing required tables: {missing}",
                subject=str(path),
            )
            return CoverageReport(
                source_db=str(path),
                start_date=start_date,
                end_date=end_date,
                warmup_start=warmup_start,
                status="blocked",
                union_first=None,
                union_last=None,
                union_rows=0,
                common_first=None,
                common_last=None,
                common_rows=0,
                assets=(),
                blockers=(blocker,),
            )

        if fixture_mode:
            fixture_tables = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name IN (?,?)",
                    (FIXTURE_METADATA_TABLE, FIXTURE_CALENDAR_TABLE),
                )
            }
            missing_fixture = sorted(
                {FIXTURE_METADATA_TABLE, FIXTURE_CALENDAR_TABLE}
                - fixture_tables
            )
            if missing_fixture:
                blockers.append(
                    R02Blocker(
                        "fixture_marker_missing",
                        "fixture_mode requires a declared synthetic marker and "
                        f"calendar; missing: {missing_fixture}",
                        subject=str(path),
                    )
                )
            else:
                calendar_source = CALENDAR_SOURCE_FIXTURE
                fixture_metadata = {
                    str(key): str(value)
                    for key, value in connection.execute(
                        f"SELECT key, value FROM {FIXTURE_METADATA_TABLE}"
                    )
                }
                expected_calendar = {
                    str(row[0])
                    for row in connection.execute(
                        f"SELECT Date FROM {FIXTURE_CALENDAR_TABLE} "
                        "WHERE Date BETWEEN ? AND ?",
                        (warmup_start, end_date),
                    )
                }
                required_metadata = {
                    "fixture_kind",
                    "coverage_start",
                    "coverage_end",
                }
                if fixture_metadata.get("fixture_kind") != "synthetic":
                    blockers.append(
                        R02Blocker(
                            "fixture_marker_invalid",
                            "fixture_kind must be 'synthetic'",
                            subject=str(path),
                        )
                    )
                missing_keys = sorted(required_metadata - set(fixture_metadata))
                if missing_keys:
                    blockers.append(
                        R02Blocker(
                            "fixture_metadata_incomplete",
                            f"fixture metadata is missing keys: {missing_keys}",
                            subject=str(path),
                        )
                    )
                if not expected_calendar:
                    blockers.append(
                        R02Blocker(
                            "fixture_calendar_empty",
                            "the declared fixture calendar has no rows in "
                            f"{warmup_start}..{end_date}",
                            subject=str(path),
                        )
                    )
                elif len(expected_calendar) > MAX_FIXTURE_CALENDAR_DAYS:
                    blockers.append(
                        R02Blocker(
                            "fixture_calendar_too_large",
                            f"fixture calendar has {len(expected_calendar)} "
                            f"sessions; the hard fixture limit is "
                            f"{MAX_FIXTURE_CALENDAR_DAYS}",
                            subject=str(path),
                        )
                    )

        if calendar_metadata:
            if str(calendar_metadata.get("calendar")) != CALENDAR:
                blockers.append(
                    R02Blocker(
                        "calendar_mismatch",
                        f"calendar artifact declares "
                        f"{calendar_metadata.get('calendar')!r}, expected "
                        f"{CALENDAR!r}",
                        subject="shared",
                    )
                )
            if calendar_metadata.get("approved") is not True:
                blockers.append(
                    R02Blocker(
                        "calendar_not_approved",
                        "calendar artifact must declare approved=true; an "
                        "unapproved candidate cannot gate the official study",
                        subject="shared",
                    )
                )
            provider = str(calendar_metadata.get("provider") or "").strip()
            version = str(
                calendar_metadata.get("provider_version") or ""
            ).strip()
            if not provider or not version:
                blockers.append(
                    R02Blocker(
                        "calendar_metadata_incomplete",
                        "calendar artifact must record provider and "
                        "provider_version",
                        subject="shared",
                    )
                )
            artifact_start = str(calendar_metadata.get("coverage_start") or "")
            artifact_end = str(calendar_metadata.get("coverage_end") or "")
            if (
                not artifact_start
                or not artifact_end
                or artifact_end < end_date
            ):
                blockers.append(
                    R02Blocker(
                        "calendar_coverage_short",
                        f"calendar artifact coverage "
                        f"{artifact_start or 'none'}..{artifact_end or 'none'} "
                        f"does not reach the approved end {end_date}",
                        subject="shared",
                    )
                )

        assets: list[AssetCoverage] = []
        date_sets: dict[str, set[str]] = {}
        for symbol in symbols:
            coverage = _asset_coverage(
                connection,
                symbol,
                start_date=warmup_start,
                end_date=end_date,
                active_start=start_date,
            )
            assets.append(coverage)
            if coverage.countries != ("US",):
                blockers.append(
                    R02Blocker(
                        "ticker_market_mismatch",
                        f"{symbol}: expected country US, found {coverage.countries}",
                        subject=symbol,
                    )
                )
            if not coverage.exchanges:
                blockers.append(
                    R02Blocker(
                        "ticker_exchange_missing",
                        f"{symbol}: no exchange in global_ticker",
                        subject=symbol,
                    )
                )
            if coverage.rows == 0:
                blockers.append(
                    R02Blocker(
                        "ticker_uncovered",
                        f"{symbol}: no global_price rows in "
                        f"{warmup_start}..{end_date}",
                        subject=symbol,
                    )
                )
                date_sets[symbol] = set()
                continue
            if coverage.null_ohlc:
                blockers.append(
                    R02Blocker(
                        "price_nulls",
                        f"{symbol}: {coverage.null_ohlc} row(s) with NULL OHLC",
                        subject=symbol,
                    )
                )
            if coverage.null_adj_close:
                warnings.append(
                    f"{symbol}: {coverage.null_adj_close} row(s) with NULL AdjClose"
                )
            if coverage.nonpositive_close:
                blockers.append(
                    R02Blocker(
                        "nonpositive_close",
                        f"{symbol}: {coverage.nonpositive_close} non-positive Close row(s)",
                        subject=symbol,
                    )
                )
            if coverage.nonpositive_adj_close:
                warnings.append(
                    f"{symbol}: {coverage.nonpositive_adj_close} non-positive AdjClose row(s)"
                )
            date_sets[symbol] = _date_set(
                connection,
                symbol,
                start_date=warmup_start,
                end_date=end_date,
            )
    finally:
        connection.close()

    all_dates: set[str] = set()
    for values in date_sets.values():
        all_dates.update(values)
    active_sets: dict[str, set[str]] = {
        symbol: {
            value for value in values if start_date <= value <= end_date
        }
        for symbol, values in date_sets.items()
    }
    common_dates = (
        set.intersection(*date_sets.values()) if date_sets and all(date_sets.values()) else set()
    )

    requested_union: set[str] = set()
    for values in active_sets.values():
        requested_union.update(values)
    warmup_union = {value for value in all_dates if warmup_start <= value <= end_date}
    union_first = min(warmup_union) if warmup_union else None
    union_last = max(requested_union) if requested_union else None
    union_rows = len(all_dates)
    common_first = min(common_dates) if common_dates else None
    common_last = max(common_dates) if common_dates else None
    calendar_provenance: list[dict[str, Any]] = []

    request_first: str | None = None
    if requested_union:
        request_first = min(requested_union)
        for coverage in assets:
            if coverage.first_date is None:
                continue
            if coverage.first_date > request_first:
                blockers.append(
                    R02Blocker(
                        "requested_start_not_covered",
                        f"{coverage.symbol}: first row {coverage.first_date} "
                        f"is later than the shared first row {request_first}",
                        subject=coverage.symbol,
                    )
                )
    else:
        blockers.append(
            R02Blocker(
                "requested_window_empty",
                f"no global_price rows in the requested window "
                f"{start_date}..{end_date}",
            )
        )

    covered = [
        coverage
        for coverage in assets
        if coverage.first_date is not None and coverage.last_date is not None
    ]

    if expected_calendar is not None:
        expected_in_range = {
            value
            for value in expected_calendar
            if warmup_start <= value <= end_date
        }
        expected_request = {
            value
            for value in expected_in_range
            if start_date <= value <= end_date
        }
        if expected_in_range:
            expected_warmup_first = min(expected_in_range)
            if union_first != expected_warmup_first:
                blockers.append(
                    R02Blocker(
                        "warmup_start_not_covered",
                        f"shared warm-up starts {union_first or 'none'}, but "
                        f"the approved fixture calendar starts "
                        f"{expected_warmup_first}",
                        subject="shared",
                    )
                )
            for coverage in covered:
                if coverage.first_date != expected_warmup_first:
                    blockers.append(
                        R02Blocker(
                            "warmup_start_not_covered",
                            f"{coverage.symbol}: warm-up starts "
                            f"{coverage.first_date}, but the approved fixture "
                            f"calendar starts {expected_warmup_first}",
                            subject=coverage.symbol,
                        )
                    )
        else:
            blockers.append(
                R02Blocker(
                    "warmup_window_empty",
                    f"the approved fixture calendar has no rows in "
                    f"{warmup_start}..{end_date}",
                )
            )

        if expected_request:
            expected_request_first = min(expected_request)
            expected_request_last = max(expected_request)
            if request_first != expected_request_first:
                blockers.append(
                    R02Blocker(
                        "requested_start_not_covered",
                        f"shared active window starts {request_first or 'none'}, "
                        f"but the approved fixture calendar starts "
                        f"{expected_request_first}",
                        subject="shared",
                    )
                )
            if union_last != expected_request_last:
                blockers.append(
                    R02Blocker(
                        "requested_end_not_covered",
                        f"shared price horizon ends {union_last or 'none'}, but "
                        f"the approved fixture calendar ends "
                        f"{expected_request_last}",
                        subject="shared",
                    )
                )
            for coverage in covered:
                if coverage.last_date != expected_request_last:
                    blockers.append(
                        R02Blocker(
                            "requested_end_asset_short",
                            f"{coverage.symbol}: last row {coverage.last_date}, "
                            f"but the approved fixture calendar ends "
                            f"{expected_request_last}",
                            subject=coverage.symbol,
                        )
                    )
        else:
            blockers.append(
                R02Blocker(
                    "requested_window_empty",
                    f"the approved fixture calendar has no rows in "
                    f"{start_date}..{end_date}",
                )
            )

        declared_start = fixture_metadata.get("coverage_start")
        declared_end = fixture_metadata.get("coverage_end")
        if declared_start is not None and warmup_start < declared_start:
            blockers.append(
                R02Blocker(
                    "warmup_start_not_covered",
                    f"requested warm-up {warmup_start} precedes the declared "
                    f"fixture coverage {declared_start}",
                    subject="shared",
                )
            )
        if declared_start is not None and start_date < declared_start:
            blockers.append(
                R02Blocker(
                    "requested_start_not_covered",
                    f"requested active start {start_date} precedes the declared "
                    f"fixture coverage {declared_start}",
                    subject="shared",
                )
            )
        if declared_end is not None and end_date > declared_end:
            blockers.append(
                R02Blocker(
                    "requested_end_not_covered",
                    f"requested end {end_date} exceeds the declared fixture "
                    f"coverage {declared_end}",
                    subject="shared",
                )
            )

        if expected_in_range:
            shared_missing = sorted(expected_in_range - all_dates)
            if shared_missing:
                blockers.append(
                    R02Blocker(
                        "calendar_gap",
                        f"all assets are missing {len(shared_missing)} approved "
                        f"fixture session(s); first: "
                        f"{', '.join(shared_missing[:5])}",
                        subject="shared",
                    )
                )
            for coverage in covered:
                missing = sorted(
                    expected_in_range - date_sets.get(coverage.symbol, set())
                )
                if missing:
                    blockers.append(
                        R02Blocker(
                            "calendar_gap",
                            f"{coverage.symbol}: {len(missing)} approved "
                            f"fixture session(s) missing; first: "
                            f"{', '.join(missing[:5])}",
                            subject=coverage.symbol,
                        )
                    )
        unexpected = sorted(all_dates - expected_calendar)
        if unexpected:
            blockers.append(
                R02Blocker(
                    "calendar_unexpected_date",
                    f"{len(unexpected)} price date(s) are outside the approved "
                    f"fixture calendar; first: {', '.join(unexpected[:5])}",
                    subject="shared",
                )
            )
    else:
        reference_active = requested_union
        if not reference_active:
            blockers.append(
                R02Blocker(
                    "requested_window_empty",
                    f"no global_price rows in the requested window "
                    f"{start_date}..{end_date}",
                )
            )
        else:
            if union_last != end_date:
                blockers.append(
                    R02Blocker(
                        "requested_end_not_covered",
                        f"shared active-window horizon ends at "
                        f"{union_last or 'none'}, not the approved end "
                        f"{end_date}; extending or shortening the window "
                        "requires an explicit user decision",
                    )
                )
            for coverage in covered:
                own = active_sets.get(coverage.symbol, set())
                if not own:
                    blockers.append(
                        R02Blocker(
                            "requested_window_empty",
                            f"{coverage.symbol}: no rows in the active window "
                            f"{start_date}..{end_date}",
                            subject=coverage.symbol,
                        )
                    )
                    continue
                missing = sorted(reference_active - own)
                if missing:
                    blockers.append(
                        R02Blocker(
                            "calendar_gap",
                            f"{coverage.symbol}: {len(missing)} shared active "
                            f"date(s) missing; first: "
                            f"{', '.join(missing[:5])}",
                            subject=coverage.symbol,
                        )
                    )
        if not warmup_union:
            blockers.append(
                R02Blocker(
                    "warmup_window_empty",
                    f"no global_price rows in the warm-up window "
                    f"{warmup_start}..{end_date}",
                )
            )
        if calendar_sessions is not None:
            expected_active = {
                value
                for value in calendar_sessions
                if start_date <= value <= end_date
            }
            if not expected_active:
                blockers.append(
                    R02Blocker(
                        "calendar_window_empty",
                        f"the approved calendar artifact has no sessions in "
                        f"{start_date}..{end_date}",
                        subject="shared",
                    )
                )
            else:
                if reference_active:
                    missing_from_prices = sorted(
                        expected_active - reference_active
                    )
                    if missing_from_prices:
                        blockers.append(
                            R02Blocker(
                                "calendar_gap",
                                f"all assets are missing "
                                f"{len(missing_from_prices)} approved "
                                f"independent session(s); first: "
                                f"{', '.join(missing_from_prices[:5])}",
                                subject="shared",
                            )
                        )
                    unexpected = sorted(reference_active - expected_active)
                    if unexpected:
                        blockers.append(
                            R02Blocker(
                                "calendar_unexpected_date",
                                f"{len(unexpected)} price date(s) are outside "
                                f"the approved independent calendar; first: "
                                f"{', '.join(unexpected[:5])}",
                                subject="shared",
                            )
                        )
                if max(expected_active) != end_date:
                    blockers.append(
                        R02Blocker(
                            "requested_end_not_covered",
                            f"the approved calendar artifact ends "
                            f"{max(expected_active)}, not the approved end "
                            f"{end_date}",
                            subject="shared",
                        )
                    )
            # Compare every ticker from its own first row (warm-up included)
            # to the approved calendar; the warm-up is part of the study.
            for coverage in covered:
                own = date_sets.get(coverage.symbol, set())
                first = coverage.first_date
                if first is None:
                    continue
                expected_full = {
                    value
                    for value in calendar_sessions
                    if first <= value <= end_date
                }
                missing = sorted(expected_full - own)
                if missing:
                    blockers.append(
                        R02Blocker(
                            "calendar_gap",
                            f"{coverage.symbol}: {len(missing)} approved "
                            f"session(s) missing from {first} (warm-up "
                            f"included); first: "
                            f"{', '.join(missing[:5])}",
                            subject=coverage.symbol,
                        )
                    )
                unexpected_full = sorted(own - expected_full)
                if unexpected_full:
                    blockers.append(
                        R02Blocker(
                            "calendar_unexpected_date",
                            f"{coverage.symbol}: {len(unexpected_full)} price "
                            f"date(s) are outside the approved calendar from "
                            f"{first}; first: "
                            f"{', '.join(unexpected_full[:5])}",
                            subject=coverage.symbol,
                        )
                    )
                listing = LISTING_PROVENANCE.get(coverage.symbol)
                calendar_provenance.append(
                    {
                        "symbol": coverage.symbol,
                        "compared_from": first,
                        "compared_to": end_date,
                        "expected_sessions": len(expected_full),
                        "actual_sessions": len(own),
                        "missing": len(missing),
                        "unexpected": len(unexpected_full),
                        "pre_listing_sessions": len(
                            [
                                value
                                for value in calendar_sessions
                                if warmup_start <= value < first
                            ]
                        ),
                        "listing": dict(listing) if listing else None,
                    }
                )

    for coverage in assets:
        if coverage.rows == 0:
            continue
        if coverage.warmup_rows == 0:
            blockers.append(
                R02Blocker(
                    "warmup_history_missing",
                    f"{coverage.symbol}: no positive AdjClose row in "
                    f"{warmup_start}..{start_date} before the active window",
                    subject=coverage.symbol,
                )
            )
        elif (
            coverage.warmup_direction == 0
            or coverage.warmup_confirmed_lines < MIN_WARMUP_CONFIRMED_LINES
        ):
            blockers.append(
                R02Blocker(
                    "warmup_indicator_uninitialized",
                    f"{coverage.symbol}: the 3LB warm-up state at "
                    f"{coverage.warmup_last_date} has direction "
                    f"{coverage.warmup_direction} and "
                    f"{coverage.warmup_confirmed_lines} confirmed line(s); "
                    f"PYRAMID needs a direction and at least "
                    f"{MIN_WARMUP_CONFIRMED_LINES}",
                    subject=coverage.symbol,
                )
            )

    if not fixture_mode and calendar_sessions is None:
        warnings.append(
            "the plan is blocked until an approved independent trading-day "
            "calendar artifact is supplied; no holiday is inferred and no "
            "date is dropped"
        )

    if common_dates:
        warnings.append(
            f"common calendar covers {common_first}..{common_last} "
            f"({len(common_dates)} rows); each Case is still executed independently"
        )

    deduped: list[R02Blocker] = []
    seen: set[tuple[str, str | None]] = set()
    for blocker in blockers:
        key = (blocker.code, blocker.subject)
        if key not in seen:
            seen.add(key)
            deduped.append(blocker)

    return CoverageReport(
        source_db=str(path),
        start_date=start_date,
        end_date=end_date,
        warmup_start=warmup_start,
        status="ready" if not deduped else "blocked",
        union_first=union_first,
        union_last=union_last,
        union_rows=union_rows,
        common_first=common_first,
        common_last=common_last,
        common_rows=len(common_dates),
        assets=tuple(assets),
        blockers=tuple(deduped),
        warnings=tuple(warnings),
        calendar_source=calendar_source,
        calendar_provider=(
            str(calendar_metadata.get("provider") or "").strip() or None
        ),
        calendar_provider_version=(
            str(calendar_metadata.get("provider_version") or "").strip() or None
        ),
        calendar_sha256=calendar_sha256,
        calendar_coverage=(
            (
                str(calendar_metadata.get("coverage_start") or ""),
                str(calendar_metadata.get("coverage_end") or ""),
            )
            if calendar_metadata.get("coverage_start")
            and calendar_metadata.get("coverage_end")
            else None
        ),
        calendar_path=calendar_artifact_path,
        calendar_bytes=calendar_artifact_bytes,
        calendar_provenance=tuple(calendar_provenance),
    )


# ---------------------------------------------------------------------------
# preparation (fail closed, no Run directory, no execution)


def _policy_blockers(
    price_basis: str | None,
    share_semantics: str | None,
    *,
    fixture_mode: bool = False,
) -> list[R02Blocker]:
    blockers: list[R02Blocker] = []
    if price_basis is None:
        blockers.append(
            R02Blocker(
                "price_basis_policy_unapproved",
                "the approved adjusted-close basis was explicitly cleared; "
                "supply adj_close_ratio to run the official study",
            )
        )
    elif price_basis not in PRICE_BASIS_BY_TOKEN:
        blockers.append(
            R02Blocker(
                "price_basis_unknown",
                f"unknown price_basis {price_basis!r}; supported tokens are "
                f"{sorted(PRICE_BASIS_BY_TOKEN)}",
            )
        )
    elif not fixture_mode and price_basis not in PRODUCTION_PRICE_BASES:
        blockers.append(
            R02Blocker(
                "price_basis_not_approved",
                f"the approved r02 production basis is adjusted close "
                f"({sorted(PRODUCTION_PRICE_BASES)}); {price_basis!r} is "
                "fixture-only",
            )
        )
    if share_semantics is None:
        blockers.append(
            R02Blocker(
                "share_semantics_policy_unapproved",
                "the approved integer research unit was explicitly cleared; "
                "supply integer_research_units to run the official study",
            )
        )
    elif share_semantics not in SHARE_SEMANTICS_TOKENS:
        blockers.append(
            R02Blocker(
                "share_semantics_unknown",
                f"unknown share_semantics {share_semantics!r}; supported tokens "
                f"are {sorted(SHARE_SEMANTICS_TOKENS)}",
            )
        )
    return blockers


def prepare_r02_study(
    *,
    db_path: str | os.PathLike[str] | None = None,
    price_basis: str | None = APPROVED_PRICE_BASIS,
    share_semantics: str | None = APPROVED_SHARE_SEMANTICS,
    start_date: str = REQUESTED_START,
    end_date: str = REQUESTED_END,
    warmup_start: str = WARMUP_START,
    symbols: Sequence[str] = ASSET_SYMBOLS,
    fixture_mode: bool = False,
    calendar_path: str | os.PathLike[str] | None = None,
) -> R02StudyPlan:
    """Build the 20-case plan and fail closed on any open data/policy issue.

    The production defaults are the user-approved adjusted-close basis and
    integer research units over 2013-01-01..2026-11-06 with a 2012 warm-up.
    Passing ``None`` clears the decision and re-opens its blocker.  Official
    preparation requires a declared/approved independent calendar artifact
    (``calendar_path``).  ``fixture_mode`` is a test-only declaration;
    synthetic fixtures must carry their own marker and calendar.  This
    function is side-effect free: it does not allocate a Run ID, create a
    staging directory, open a writable database or execute a strategy.
    """

    if tuple(symbols) != ASSET_SYMBOLS:
        raise R02PipelineError(
            f"r02 is fixed to {list(ASSET_SYMBOLS)}; got {list(symbols)}"
        )
    coverage = inspect_stock_coverage(
        db_path,
        start_date=start_date,
        end_date=end_date,
        warmup_start=warmup_start,
        symbols=symbols,
        fixture_mode=fixture_mode,
        calendar_path=calendar_path,
    )
    blockers = list(coverage.blockers)
    blockers.extend(
        _policy_blockers(
            price_basis,
            share_semantics,
            fixture_mode=fixture_mode,
        )
    )
    if price_basis == "adj_close_ratio":
        for asset in coverage.assets:
            if asset.null_adj_close or asset.nonpositive_adj_close:
                blockers.append(
                    R02Blocker(
                        "adj_close_unusable",
                        f"{asset.symbol}: adjusted basis requires a positive "
                        f"AdjClose on every row "
                        f"(null={asset.null_adj_close}, "
                        f"nonpositive={asset.nonpositive_adj_close})",
                        subject=asset.symbol,
                    )
                )
    warnings = list(coverage.warnings)
    if price_basis is not None and price_basis in PRICE_BASIS_BY_TOKEN:
        warnings.append(
            f"price basis {price_basis!r} is the approved r02 basis; prices "
            "are adjusted with the AdjClose/Close ratio and never mixed"
        )
    return R02StudyPlan(
        source_db=coverage.source_db,
        requested_start=start_date,
        requested_end=end_date,
        warmup_start=warmup_start,
        price_basis=price_basis,
        share_semantics=share_semantics,
        coverage=coverage,
        cases=build_case_specs(),
        blockers=tuple(blockers),
        warnings=tuple(warnings),
        fixture_mode=fixture_mode,
        calendar_source=coverage.calendar_source,
        calendar_provider=coverage.calendar_provider,
        calendar_provider_version=coverage.calendar_provider_version,
        calendar_sha256=coverage.calendar_sha256,
        calendar_coverage=coverage.calendar_coverage,
        calendar_path=coverage.calendar_path,
        calendar_bytes=coverage.calendar_bytes,
        calendar_provenance=coverage.calendar_provenance,
    )


def plan_summary(plan: R02StudyPlan) -> dict[str, Any]:
    """Bounded JSON-safe preparation result for CLI/reporting use."""

    return plan.as_dict()


# ---------------------------------------------------------------------------
# market input / metadata


def _asset_id(symbol: str, price_basis: str) -> str:
    token = price_basis.upper().replace("-", "_")
    return f"US.{symbol}.STOCKDB.{token}"


def _mappings(plan: R02StudyPlan) -> tuple[market.AssetMapping, ...]:
    return tuple(
        market.AssetMapping(
            asset_key=f"US:{symbol}",
            symbol=symbol,
            ticker=symbol,
            market="US",
            currency=CURRENCY,
            exchange=EXCHANGE,
            calendar=CALENDAR,
        )
        for symbol in ASSET_SYMBOLS
    )


def read_r02_market(plan: R02StudyPlan) -> market.MarketSnapshot:
    """Read the approved warm-up..end window in one consistent snapshot.

    r02 is a single-asset-per-Case study whose warm-up starts with each
    asset's own first session (INDA lists later than the other four).  All
    five series are read with per-ticker start dates inside one ``BEGIN``/
    ``COMMIT`` read transaction, so a concurrent stock.db write cannot mix
    two market states in one Run input.  Every statement is bounded by the
    shared 30s statement-level timeout.
    """

    if not plan.ready:
        raise R02RunBlocked(plan.blockers)
    if plan.price_basis is None:
        raise R02RunBlocked(
            [R02Blocker("price_basis_policy_unapproved", "price_basis is required")]
        )
    basis = PRICE_BASIS_BY_TOKEN[plan.price_basis]
    coverage_by_symbol = {asset.symbol: asset for asset in plan.coverage.assets}
    start_dates: dict[str, str] = {}
    for symbol in ASSET_SYMBOLS:
        coverage = coverage_by_symbol.get(symbol)
        if coverage is None or coverage.first_date is None:
            raise R02RunBlocked(
                [
                    R02Blocker(
                        "ticker_uncovered",
                        f"{symbol}: no readable warm-up row",
                        subject=symbol,
                    )
                ]
            )
        start_dates[symbol] = coverage.first_date
    return market.read_market(
        plan.source_db,
        _mappings(plan),
        start_date=min(start_dates.values()),
        end_date=plan.requested_end,
        price_basis=basis,
        require_common_calendar=False,
        start_dates=start_dates,
        timeout_seconds=BASE_QUERY_TIMEOUT_SECONDS,
    )


def _asset_ids(plan: R02StudyPlan) -> dict[str, str]:
    if plan.price_basis is None:
        raise R02RunBlocked(
            [R02Blocker("price_basis_policy_unapproved", "price_basis is required")]
        )
    return {
        f"US:{symbol}": _asset_id(symbol, plan.price_basis)
        for symbol in ASSET_SYMBOLS
    }


def _initial_settings(plan: R02StudyPlan) -> dict[str, Any]:
    return {
        "initial_cash_usd": INITIAL_CASH,
        "initial_performance": INITIAL_PERFORMANCE,
        "transaction_cost_rate": TRANSACTION_COST_RATE,
        "fee_rate_per_side": FEE_RATE,
        "slippage_bps_per_side": SLIPPAGE_BPS,
        "slippage_price_rate_per_side": SLIPPAGE_RATE,
        "cost_mapping": (
            "one transaction_cost_rate=0.0005 per side; mapped to the existing "
            "fee 0.015% + slippage 3.5bps contract without a second charge"
        ),
        "start_date": plan.requested_start,
        "end_date": plan.requested_end,
        "warmup_start": plan.warmup_start,
        "dates_inclusive": True,
        "currency": CURRENCY,
        "calendar": CALENDAR,
        "timezone": TIMEZONE,
        "cash_yield": 0.0,
        "external_cash_flows": None,
        "leverage": False,
        "fractional_shares": False,
        "share_semantics": plan.share_semantics,
        "share_unit": "integer research unit",
        "price_basis": plan.price_basis,
        "price_adjustment": (
            "AdjClose ratios applied to raw OHLC; Close is AdjClose"
            if plan.price_basis == "adj_close_ratio"
            else "raw source prices"
        ),
        "calendar_source": plan.calendar_source,
        "calendar_provider": plan.calendar_provider,
        "calendar_provider_version": plan.calendar_provider_version,
        "calendar_sha256": plan.calendar_sha256,
        "cases_per_asset": len(STRATEGY_TOKENS),
        "expected_total_cases": EXPECTED_CASES,
        "assets": list(ASSET_SYMBOLS),
        "strategies": list(STRATEGY_TOKENS),
        "pyramid_defaults": dict(DEFAULT_PYRAMID_PARAMS),
        "sma50_defaults": dict(DEFAULT_SMA50_PARAMS),
        "trend25": dict(TREND25_PARAMS),
        "framework_baseline_run_key": plan.baseline_run_key,
    }


def _metric_definition() -> dict[str, Any]:
    definition = native_pipeline._metric_definition()
    definition["series"] = "Runtime performance index (initial_performance=100)"
    return definition


_SOURCE_ROOT = Path(__file__).resolve().parents[1]
_SOURCE_FILES = (
    "full_archive/r02_pipeline.py",
    "full_archive/native_pipeline.py",
    "full_archive/native.py",
    "full_archive/market.py",
    "full_archive/periods.py",
    "core.py",
    "analysis/metrics.py",
    "strategies/gold_trend_research/r02.py",
    "strategies/gold_trend_research/concept_engine.py",
    "strategies/gold_trend_research/indicator_methods.py",
    "strategies/multi_asset_weekly_sma/line_break.py",
    "strategies/multi_asset_weekly_sma/r01.py",
)


def _source_hashes() -> dict[str, Any]:
    """Hash required execution sources under unambiguous package-relative names."""
    root = _SOURCE_ROOT.resolve()
    result: dict[str, Any] = {}
    resolved_paths: set[Path] = set()
    for name in _SOURCE_FILES:
        try:
            path = (root / name).resolve(strict=True)
            path.relative_to(root)
            if name in result or path in resolved_paths or not path.is_file():
                raise ValueError("duplicate or non-file source")
            digest = native_pipeline._sha256_file(path)
        except (OSError, RuntimeError, ValueError) as exc:
            raise R02PipelineError(f"invalid required execution source {name}: {exc}") from exc
        resolved_paths.add(path)
        result[name] = digest
    return result


def _input_fingerprint(
    plan: R02StudyPlan,
    snapshot: market.MarketSnapshot,
    code_hashes: Mapping[str, Any],
) -> str:
    payload = {
        "strategy_id": STRATEGY_ID,
        "revision": REVISION,
        "input_hash": snapshot.input_hash,
        "settings": _initial_settings(plan),
        "code_sha256": code_hashes,
    }
    return native_pipeline._sha256_text(native_pipeline._canonical_json(payload))


def _writer_metadata(
    *,
    plan: R02StudyPlan,
    run_id: str,
    fingerprint: str,
    code_hashes: Mapping[str, Any],
    git: Mapping[str, Any],
    snapshot: market.MarketSnapshot,
) -> dict[str, Any]:
    return {
        "run_key": f"{STRATEGY_ID}/{REVISION}/{run_id}",
        "strategy_id": STRATEGY_ID,
        "revision": REVISION,
        "execution_kind": "native_r02_20_case_stockdb",
        "schema_version": SCHEMA_VERSION,
        "contract_version": CONTRACT_VERSION,
        "input_fingerprint": fingerprint,
        "metric_definition": _metric_definition(),
        "execution_status": "completed",
        "initial_settings": _initial_settings(plan),
        "parent_run_key": None,
        "code_sha": git.get("git_sha") or "unknown",
        "dirty_source_hash": native_pipeline._sha256_text(
            native_pipeline._canonical_json(git.get("dirty_code_sha256") or {})
        ),
        "dependency_versions": native_pipeline._versions(),
        "source_basis": "stock.db global_price read-only snapshot",
        "price_basis": plan.price_basis or "unapproved",
        "calendar": CALENDAR,
        "timezone": TIMEZONE,
        "fee_slippage_flow_timing": {
            "fees": "Runtime fee_rate on actual notional",
            "slippage": "Runtime slippage_bps per side on actual notional",
            "external_flow": "applied after fills and before post-flow valuation",
            "observer": "prestart then after each post-fill/post-flow valuation",
        },
        "source_run_key": plan.baseline_run_key,
        "framework_baseline_run_key": plan.baseline_run_key,
        "source_market_input_hash": snapshot.input_hash,
        "builder": BUILDER,
        "builder_version": BUILDER_VERSION,
        "code_files_sha256": dict(code_hashes),
    }


def _case_record(plan: R02StudyPlan, spec: R02CaseSpec) -> dict[str, Any]:
    parameters = dict(spec.parameters)
    parameters["case_index"] = spec.case_index
    return {
        "case_id": spec.case_id,
        "label": spec.label,
        "kind": spec.kind,
        "strategy_id": STRATEGY_ID,
        "revision": REVISION,
        "parameters_json": parameters,
        "start_date": plan.requested_start,
        "end_date": plan.requested_end,
        "currency": CURRENCY,
        "initial_cash": INITIAL_CASH,
        "initial_performance": INITIAL_PERFORMANCE,
        "metric_basis": (
            "USD total return from the Runtime performance index; daily "
            "observations; FFN calc_stats; single-asset long/cash"
        ),
    }


def _case_assets(spec: R02CaseSpec, plan: R02StudyPlan) -> list[dict[str, Any]]:
    return [
        {
            "case_id": spec.case_id,
            "asset_id": _asset_id(spec.asset, plan.price_basis or ""),
            "role": "trade",
        }
    ]


def _benchmarks(spec: R02CaseSpec) -> list[dict[str, Any]]:
    if spec.benchmark_case_id is None:
        return []
    return [
        {
            "case_id": spec.case_id,
            "benchmark_case_id": spec.benchmark_case_id,
            "benchmark_type": "buy_and_hold",
            "is_ex_post": 0,
        }
    ]


# ---------------------------------------------------------------------------
# strategy adapter and case metrics


def load_r02_engine() -> Any:
    """Load the r02 strategy adapter and validate its public contract."""

    try:
        from backtest_lab.strategies.gold_trend_research import r02
    except Exception as exc:  # noqa: BLE001 - surfaced as unavailable engine
        raise R02EngineUnavailable(
            f"r02 strategy module is unavailable: {type(exc).__name__}: {exc}"
        ) from exc
    required = (
        "run_case",
        "runtime_config",
        "DEFAULT_PYRAMID_PARAMS",
        "DEFAULT_SMA50_PARAMS",
        "CASE_LABELS",
        "TRANSACTION_COST_RATE",
    )
    missing = [name for name in required if not hasattr(r02, name)]
    if missing:
        raise R02EngineUnavailable(
            f"r02 strategy module lacks required interface members: {missing}"
        )
    if set(getattr(r02, "CASE_LABELS", {})) != set(STRATEGY_TOKENS):
        raise R02EngineUnavailable(
            "r02 CASE_LABELS must cover exactly BH/TREND25/PYRAMID/SMA50"
        )
    return r02


def _series_from_snapshot(
    snapshot: market.MarketSnapshot,
) -> dict[str, pd.Series]:
    result: dict[str, pd.Series] = {}
    for series in snapshot.series:
        index = pd.to_datetime([bar.timestamp for bar in series.rows])
        result[series.symbol] = pd.Series(
            [bar.close for bar in series.rows], index=index, name=series.symbol
        )
    missing = sorted(set(ASSET_SYMBOLS) - set(result))
    if missing:
        raise R02PipelineError(f"snapshot is missing assets: {missing}")
    return result


def _summary_metrics(
    payload: Mapping[str, Any],
    spec: R02CaseSpec,
) -> dict[str, Any]:
    result = payload["result"]
    positions = payload.get("positions")
    decisions = payload.get("decisions")
    fills = payload.get("fills")
    if not isinstance(positions, pd.DataFrame):
        raise R02PipelineError(f"{spec.case_id}: positions frame is missing")
    if not isinstance(decisions, pd.DataFrame):
        decisions = pd.DataFrame()
    if not isinstance(fills, pd.DataFrame):
        fills = pd.DataFrame()

    stats = raw_ffn_stats(result.performance)
    equity = result.equity.astype(float)
    if equity.empty:
        raise R02PipelineError(f"{spec.case_id}: Runtime equity is empty")
    elapsed_days = max(1, int((equity.index[-1] - equity.index[0]).days))
    annualization = _DAYS_PER_YEAR / elapsed_days
    average_nav = float(equity.mean())
    first_timestamp = pd.Timestamp(equity.index[0])

    if fills.empty:
        fill_notional = initial_notional = 0.0
        buy_notional = sell_notional = 0.0
        buy_count = sell_count = 0
        fee_total = slippage_total = 0.0
    else:
        timestamps = pd.to_datetime(fills["timestamp"])
        fill_notional = float(fills["notional"].sum())
        initial_notional = float(
            fills.loc[timestamps == first_timestamp, "notional"].sum()
        )
        buy_mask = fills["side"].astype(str).str.lower() == "buy"
        sell_mask = fills["side"].astype(str).str.lower() == "sell"
        buy_notional = float(fills.loc[buy_mask, "notional"].sum())
        sell_notional = float(fills.loc[sell_mask, "notional"].sum())
        buy_count = int(buy_mask.sum())
        sell_count = int(sell_mask.sum())
        fee_total = float(fills["fee"].sum())
        slippage_total = float(fills["slippage"].sum())

    target = pd.to_numeric(positions.get("target_weight"), errors="coerce")
    actual = pd.to_numeric(positions.get("actual_weight"), errors="coerce")
    lower = int((target <= 1e-12).sum()) if target is not None else 0
    upper = int((target >= 1.0 - 1e-12).sum()) if target is not None else 0
    actual_exposure = float(actual.mean()) if actual is not None else float("nan")

    return {
        "case_index": spec.case_index,
        "case_id": spec.case_id,
        "asset": spec.asset,
        "asset_label": ASSET_LABELS[spec.asset],
        "symbol": spec.asset,
        "kind": spec.kind,
        "strategy": spec.label,
        "start_date": str(equity.index[0].date()),
        "end_date": str(equity.index[-1].date()),
        "total_return": stat_value(stats, "total_return"),
        "cagr": stat_value(stats, "cagr"),
        "volatility": stat_value(stats, "daily_vol"),
        "sharpe": stat_value(stats, "daily_sharpe"),
        "sortino": stat_value(stats, "daily_sortino"),
        "max_drawdown": stat_value(stats, "max_drawdown"),
        "calmar": stat_value(stats, "calmar"),
        "avg_actual_exposure": actual_exposure,
        "avg_target_exposure": (
            float(target.mean()) if target is not None else float("nan")
        ),
        "annualized_turnover": (
            fill_notional / average_nav * annualization if average_nav else float("nan")
        ),
        "annualized_turnover_ex_initial": (
            (fill_notional - initial_notional) / average_nav * annualization
            if average_nav
            else float("nan")
        ),
        "avg_monthly_turnover": average_monthly_turnover(result),
        "turnover": (
            fill_notional / average_nav * annualization if average_nav else float("nan")
        ),
        "turnover_includes_initial_trade": True,
        "gross_traded_notional": fill_notional,
        "buy_notional": buy_notional,
        "sell_notional": sell_notional,
        "trade_count": int(len(fills)),
        "buy_count": buy_count,
        "sell_count": sell_count,
        "fee_total": fee_total,
        "slippage_total": slippage_total,
        "cost_total": fee_total + slippage_total,
        "initial_trade_notional": initial_notional,
        "days_at_lower_bound": lower,
        "days_at_upper_bound": upper,
        "days_at_bound": lower + upper,
        "pct_days_at_bound": (lower + upper) / len(positions),
        "decision_count": int(len(decisions)),
        "fill_count": int(len(fills)),
        "final_equity": float(equity.iloc[-1]),
        "final_performance": float(result.performance.iloc[-1]),
    }


def _normalized_decision_records(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if isinstance(raw, pd.DataFrame):
        records = raw.to_dict("records")
    elif isinstance(raw, (str, bytes)):
        raise R02PipelineError("strategy.decisions must be a sequence")
    else:
        try:
            records = list(raw)
        except TypeError as exc:
            raise R02PipelineError(
                "strategy.decisions must be a sequence"
            ) from exc
    normalized: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, Mapping):
            raise R02PipelineError("strategy.decisions rows must be mappings")
        row = dict(record)
        if row.get("timestamp") is None and row.get("signal_date") is not None:
            # The r02 contract stores the decision/signal timestamp in
            # ``timestamp`` and the next-session fill in ``execution_date``.
            row["timestamp"] = row["signal_date"]
        normalized.append(row)
    return normalized


class _DecisionAdapter:
    """Expose strategy decisions to RunWriter with decision timestamps.

    r02 separates the confirmed signal (``decisions.timestamp``) from the
    next-session execution (``execution_date``/``fills.timestamp``).  The
    adapter validates/copies records without mutating the strategy's list.
    """

    def __init__(self, strategy: Any, *, defer_decisions: bool = False) -> None:
        self._strategy = strategy
        self._defer_decisions = defer_decisions

    @property
    def symbol(self) -> Any:
        return getattr(self._strategy, "symbol", None)

    @property
    def decisions(self) -> list[dict[str, Any]]:
        if self._defer_decisions:
            # PYRAMID decisions carry the signal timestamp, which may precede
            # the execution state the writer is observing.  They are inserted
            # directly after the run with their own timestamps.
            return []
        return _normalized_decision_records(
            getattr(self._strategy, "decisions", None)
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._strategy, name)


def _persist_signal_decisions(
    writer: RunWriter,
    spec: R02CaseSpec,
    decisions: Any,
) -> None:
    """Insert deferred decisions with their actual judgment timestamps.

    Used for PYRAMID, whose ``decisions.timestamp`` is the judged close and
    whose fill happens on a later ``execution_date``.  ``decisions.timestamp``
    is the real decision time and has no foreign key to ``case_state``: a
    warm-up judgment legitimately precedes the first active state and must not
    be moved to its execution session.  ``fills`` are linked afterwards
    through ``execution_date``.
    """

    records = _normalized_decision_records(decisions)
    stream = writer._streams.get(spec.case_id)
    if stream is None:
        raise R02PipelineError(f"{spec.case_id}: observer stream is missing")
    if stream.decisions_seen:
        raise R02PipelineError(
            f"{spec.case_id}: deferred decisions were already observed"
        )
    last_timestamp = stream.last_timestamp
    for index, record in enumerate(records):
        signal = _date_token(record.get("timestamp"))
        if signal is None:
            raise R02PipelineError(
                f"{spec.case_id}: decision {index} has no signal timestamp"
            )
        if spec.token == "SMA50":
            # D, previous_D and Delta are signal-frame diagnostics, not durable
            # decision details.  The frame digest/replay remains authoritative.
            record = {
                key: value for key, value in record.items()
                if key not in {"deviation", "previous_deviation", "delta"}
            }
        if last_timestamp is not None and signal > str(last_timestamp)[:10]:
            raise R02PipelineError(
                f"{spec.case_id}: decision timestamp {signal} is after the "
                f"final state {last_timestamp}"
            )
        stream._insert_decisions(signal, [record])


def _flush_unobserved_decisions(
    writer: RunWriter,
    spec: R02CaseSpec,
    decisions: Any,
) -> None:
    """Persist decisions appended during the engine's post-run finalize.

    A pending/no-fill decision at the final signal close is not visible to the
    last Runtime observer callback because it is appended by ``run_case``'s
    finalize step.  It still belongs to that final state, so insert the
    remaining records there.  Any other timestamp mismatch fails closed.
    """

    records = _normalized_decision_records(decisions)
    stream = writer._streams.get(spec.case_id)
    if stream is None:
        raise R02PipelineError(f"{spec.case_id}: observer stream is missing")
    remaining = records[stream.decisions_seen :]
    if not remaining:
        return
    last_timestamp = stream.last_timestamp
    if last_timestamp is None:
        raise R02PipelineError(f"{spec.case_id}: no observed state for decisions")
    last_date = str(last_timestamp)[:10]
    for record in remaining:
        stamp = _date_token(record.get("timestamp"))
        if stamp is None or stamp != last_date:
            raise R02PipelineError(
                f"{spec.case_id}: unobserved decision timestamp "
                f"{record.get('timestamp')!r} does not match the final state "
                f"{last_timestamp}"
            )
        stream._insert_decisions(stamp, [record])


def _date_token(value: Any) -> str | None:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if hasattr(value, "date") and not isinstance(value, str):
        try:
            return value.date().isoformat()
        except (AttributeError, TypeError, ValueError):
            pass
    text = str(value).strip()
    if not text or text.lower() in {"nat", "nan", "none"}:
        return None
    return text[:10]


def _link_execution_fills(
    writer: RunWriter,
    spec: R02CaseSpec,
    decisions: Any,
) -> None:
    """Link next-session fills to their signal-day decisions.

    The decision row keeps the signal timestamp; the fill is written on the
    execution date.  ``execution_date`` is the only link, so only unambiguous
    (one decision/date, one fill/date) links are stored.  The writer permits
    NULL links when no direct match exists.
    """

    records = _normalized_decision_records(decisions)
    if not records:
        return
    case_pk = writer.case_pk(spec.case_id)
    decision_rows = writer._connection.execute(
        "SELECT decision_id FROM decisions WHERE case_pk=? ORDER BY decision_id",
        (case_pk,),
    ).fetchall()
    if len(decision_rows) != len(records):
        # The strategy list changed after observation; do not guess a link.
        return
    by_execution: dict[str, list[int]] = {}
    for index, record in enumerate(records):
        if not isinstance(record, Mapping):
            continue
        execution = _date_token(record.get("execution_date"))
        status = str(record.get("execution_status") or "filled").lower()
        if execution is None or status != "filled":
            continue
        by_execution.setdefault(execution, []).append(int(decision_rows[index][0]))
    for execution, decision_ids in by_execution.items():
        if len(decision_ids) != 1:
            continue
        fill_rows = writer._connection.execute(
            "SELECT fill_id FROM fills WHERE case_pk=? AND timestamp=? "
            "AND decision_id IS NULL",
            (case_pk, execution),
        ).fetchall()
        if len(fill_rows) != 1:
            continue
        writer._connection.execute(
            "UPDATE fills SET decision_id=? WHERE case_pk=? AND fill_id=?",
            (decision_ids[0], case_pk, int(fill_rows[0][0])),
        )


def _safe_source_files(records: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Drop details_json keys already stored as structured source_files columns."""

    structured = {"source_id", "locator", "role", "sha256", "bytes", "rows"}
    result: list[dict[str, Any]] = []
    for record in records:
        row = dict(record)
        details = row.get("details_json")
        if isinstance(details, str) and details:
            try:
                decoded = json.loads(details)
            except json.JSONDecodeError as exc:
                raise R02PipelineError("source_files details_json is invalid") from exc
            if not isinstance(decoded, Mapping):
                raise R02PipelineError("source_files details_json must be an object")
            row["details_json"] = {
                key: value for key, value in decoded.items() if key not in structured
            }
        result.append(row)
    return result


def _register_case(
    writer: RunWriter,
    plan: R02StudyPlan,
    spec: R02CaseSpec,
) -> None:
    writer.register_case(
        _case_record(plan, spec),
        case_assets=_case_assets(spec, plan),
        benchmarks=_benchmarks(spec),
    )


# ---------------------------------------------------------------------------
# execution (library-only; blocked unless the plan is explicitly ready)


def approved_scope_marker(plan: R02StudyPlan) -> dict[str, Any]:
    """Return the approved-scope marker stored beside every r02 artifact set."""

    return {
        "marker_id": "r02_approved_scope",
        "marker_version": 2,
        "strategy_id": STRATEGY_ID,
        "revision": REVISION,
        "profile": PROFILE,
        "schema_version": SCHEMA_VERSION,
        "contract_version": CONTRACT_VERSION,
        "requested_start": plan.requested_start,
        "requested_end": plan.requested_end,
        "warmup_start": plan.warmup_start,
        "price_basis": plan.price_basis,
        "share_semantics": plan.share_semantics,
        "calendar": CALENDAR,
        "calendar_source": plan.calendar_source,
        "calendar_provider": plan.calendar_provider,
        "calendar_provider_version": plan.calendar_provider_version,
        "calendar_sha256": plan.calendar_sha256,
        "assets": list(ASSET_SYMBOLS),
        "strategies": list(STRATEGY_TOKENS),
        "expected_cases": EXPECTED_CASES,
        "fixture_mode": plan.fixture_mode,
    }


def _approved_scope_failures(marker: Mapping[str, Any]) -> list[str]:
    """Return the approved-scope names whose marker value is not the approved one."""

    expected: dict[str, Any] = {
        "requested_start": REQUESTED_START,
        "requested_end": REQUESTED_END,
        "warmup_start": WARMUP_START,
        "price_basis": APPROVED_PRICE_BASIS,
        "share_semantics": APPROVED_SHARE_SEMANTICS,
        "calendar": CALENDAR,
        "calendar_source": CALENDAR_SOURCE_APPROVED,
        "assets": list(ASSET_SYMBOLS),
        "strategies": list(STRATEGY_TOKENS),
        "expected_cases": EXPECTED_CASES,
        "fixture_mode": False,
    }
    return [
        name
        for name, value in expected.items()
        if marker.get(name) != value
    ]


def archive_tree_digest(root: str | os.PathLike[str]) -> dict[str, Any]:
    """Hash every regular file of an existing archive without modifying it."""

    path = Path(root)
    if not path.is_dir():
        return {
            "root": str(path),
            "present": False,
            "files": 0,
            "bytes": 0,
            "sha256": None,
            "entries": {},
        }
    entries: dict[str, dict[str, Any]] = {}
    total_bytes = 0
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames.sort()
        for name in sorted(filenames):
            file_path = Path(dirpath) / name
            if not file_path.is_file():
                continue
            relative = file_path.relative_to(path).as_posix()
            size = file_path.stat().st_size
            entries[relative] = {
                "bytes": size,
                "sha256": native_pipeline._sha256_file(file_path),
            }
            total_bytes += size
    return {
        "root": str(path),
        "present": True,
        "files": len(entries),
        "bytes": total_bytes,
        "sha256": native_pipeline._sha256_text(
            native_pipeline._canonical_json(entries)
        ),
        "entries": entries,
    }


def check_archive_preserved(
    before: Mapping[str, Any] | None,
    after: Mapping[str, Any],
) -> dict[str, Any]:
    """Compare two archive digests; only added/modified/missing files fail."""

    if not before or not before.get("present"):
        return {
            "status": "not_checked",
            "reason": "the preserved archive was absent before execution",
            "changes": [],
            "change_count": 0,
        }
    before_entries = before.get("entries") or {}
    after_entries = after.get("entries") or {}
    changes: list[dict[str, Any]] = []
    for name in sorted(before_entries):
        current = after_entries.get(name)
        if current is None:
            changes.append({"path": name, "problem": "missing"})
        elif current != before_entries[name]:
            changes.append({"path": name, "problem": "modified"})
    for name in sorted(set(after_entries) - set(before_entries)):
        changes.append({"path": name, "problem": "added"})
    return {
        "status": "preserved" if not changes else "changed",
        "root": before.get("root"),
        "files_before": len(before_entries),
        "files_after": len(after_entries),
        "bytes_before": before.get("bytes"),
        "bytes_after": after.get("bytes"),
        "sha256_before": before.get("sha256"),
        "sha256_after": after.get("sha256"),
        "change_count": len(changes),
        "changes": changes[:10],
    }





def _execute_r02_cases(
    context: runner_module.RunContext,
    *,
    plan: R02StudyPlan,
    snapshot: market.MarketSnapshot,
    engine: Any,
    code_hashes: Mapping[str, Any],
) -> runner_module.ExecutionResult:
    """Write the r02 cases into the Runner-provided staging database."""

    writer = context.writer
    calendar_preservation: dict[str, Any] | None = None
    if plan.calendar_path is not None:
        calendar_preservation = preserve_calendar_artifact(
            plan.calendar_path, context.workspace
        )
        if (
            plan.calendar_sha256 is not None
            and calendar_preservation["sha256"] != plan.calendar_sha256
        ):
            raise R02PipelineError(
                "the calendar artifact changed after preparation"
            )
    context.marker["calendar_artifact"] = calendar_preservation or {
        "status": "not_applicable",
    }
    context.marker["archive_preservation"] = {
        "checked_archive": plan.baseline_run_dir,
        "status": "pending",
    }
    context.save_marker()

    asset_ids = _asset_ids(plan)
    series_by_symbol = _series_from_snapshot(snapshot)
    indicator_by_case: dict[str, tuple[Any, pd.DataFrame]] = {}
    for spec in plan.cases:
        if spec.token not in {"PYRAMID", "SMA50"}:
            continue
        close = series_by_symbol[spec.asset]
        active = close.loc[close.index >= pd.Timestamp(plan.requested_start)]
        if active.empty:
            raise R02PipelineError(
                f"{spec.case_id}: no active input date for the indicator"
            )
        indicator_by_case[spec.case_id] = build_indicator_metadata(
            case_id=spec.case_id,
            asset_id=asset_ids[f"US:{spec.asset}"],
            price_basis=PRICE_BASIS_BY_TOKEN[plan.price_basis].label,
            closes=close,
            calculation_start=str(active.index[0].date()),
            calculation_end=plan.requested_end,
        )

    metadata = _writer_metadata(
        plan=plan,
        run_id=context.run_id,
        fingerprint=str(context.marker["fingerprint"]),
        code_hashes=code_hashes,
        git=native_pipeline._git_metadata(),
        snapshot=snapshot,
    )
    inputs = snapshot.as_writer_inputs(asset_ids)
    writer.initialize(
        metadata,
        inputs["assets"],
        inputs["input_prices"],
        source_files=_safe_source_files(inputs["source_files"]),
    )
    config = engine.runtime_config(TRANSACTION_COST_RATE)
    params_by_token = {
        "BH": None,
        "TREND25": None,
        "PYRAMID": dict(
            getattr(engine, "DEFAULT_PYRAMID_PARAMS", DEFAULT_PYRAMID_PARAMS)
        ),
        "SMA50": dict(
            getattr(engine, "DEFAULT_SMA50_PARAMS", DEFAULT_SMA50_PARAMS)
        ),
    }
    indicator_series_records: list[Any] = []
    indicator_links: dict[str, set[str]] = {}
    frame_digests: dict[str, dict[str, Any]] = {}
    decision_digests: dict[str, str] = {}
    finished: list[str] = []
    for spec in plan.cases:
        _register_case(writer, plan, spec)
        close = series_by_symbol[spec.asset]

        def observer_factory(
            symbol: str, strategy: Any, *, case_id: str = spec.case_id
        ) -> Callable[..., None]:
            adapter = _DecisionAdapter(
                strategy, defer_decisions=spec.token in {"PYRAMID", "SMA50"}
            )
            return writer.observer(case_id, adapter)

        payload = engine.run_case(
            spec.asset,
            close,
            spec.token,
            params=params_by_token[spec.token],
            config=config,
            start=plan.requested_start,
            end=plan.requested_end,
            observer_factory=observer_factory,
        )
        if not isinstance(payload, Mapping) or "result" not in payload:
            raise R02PipelineError(
                f"{spec.case_id}: engine returned no Runtime result"
            )
        if spec.token in {"PYRAMID", "SMA50"}:
            plan_record, method_frame = indicator_by_case[spec.case_id]
            actual_signals = getattr(payload.get("strategy"), "signals", None)
            if not isinstance(actual_signals, pd.DataFrame):
                raise R02PipelineError(
                    f"{spec.case_id}: engine signals frame is missing"
                )
            actual_summary = frame_summary(actual_signals)
            method_summary = frame_summary(method_frame)
            if actual_summary != method_summary:
                raise R02PipelineError(
                    f"{spec.case_id}: runtime signals differ from the "
                    f"registered {plan_record.indicator_name} method"
                )
            frame_digests[plan_record.fingerprint] = actual_summary
            indicator_series_records.append(plan_record)
            indicator_links[spec.case_id] = {plan_record.fingerprint}
        decisions = payload.get("decisions")
        if decisions is None and payload.get("strategy") is not None:
            decisions = getattr(payload["strategy"], "decisions", None)
        decision_digests[spec.case_id] = decision_timestamp_digest(
            [
                record["timestamp"]
                for record in _normalized_decision_records(decisions)
            ]
        )
        if spec.token in {"PYRAMID", "SMA50"}:
            _persist_signal_decisions(writer, spec, decisions)
        else:
            _flush_unobserved_decisions(writer, spec, decisions)
        _link_execution_fills(writer, spec, decisions)
        writer.finish_case(
            spec.case_id,
            payload["result"],
            _summary_metrics(payload, spec),
        )
        finished.append(spec.case_id)

    expected_cases = len(plan.cases)
    if len(finished) != expected_cases or set(finished) != {
        spec.case_id for spec in plan.cases
    }:
        raise R02PipelineError(
            f"executed {len(finished)} cases, expected {expected_cases}"
        )
    if indicator_series_records:
        writer.register_indicator_series(
            indicator_series_records, indicator_links
        )
        writer._connection.execute(
            "INSERT INTO run_metadata(key, value_json) VALUES (?,?)",
            (
                "indicator_frame_digests",
                native_pipeline._canonical_json(frame_digests),
            ),
        )
    writer._connection.execute(
        "INSERT INTO run_metadata(key, value_json) VALUES (?,?)",
        (
            "decision_timestamp_digests",
            native_pipeline._canonical_json(decision_digests),
        ),
    )
    return runner_module.ExecutionResult(
        case_ids=tuple(finished),
        expected_cases=expected_cases,
        marker={"calendar_artifact": context.marker["calendar_artifact"]},
    )


def execute_r02_run(
    plan: R02StudyPlan,
    *,
    run_root: str | os.PathLike[str] | None = None,
    requested_run_id: str | None = None,
    engine: Any | None = None,
    finalize: bool = False,
    execution_approved: bool = False,
    catalog_path: str | os.PathLike[str] | None = None,
) -> R02RunResult:
    """Execute the 20-case study through the shared FULL Runner lifecycle.

    The Runner owns Run-id allocation, durable staging, stage-level resume,
    export/validation ordering, immutable local finalization and verification-
    gated Catalog registration.  This function supplies only the r02 research
    payload and keeps the approved-scope/execution-approval guards.
    """

    if not plan.ready:
        raise R02RunBlocked(plan.blockers)
    if plan.price_basis is None or plan.share_semantics is None:
        raise R02RunBlocked(plan.blockers)
    if not plan.fixture_mode:
        scope_failures = _approved_scope_failures(approved_scope_marker(plan))
        if len(plan.cases) != EXPECTED_CASES:
            scope_failures = [
                *scope_failures,
                f"case_count:{len(plan.cases)}",
            ]
        if scope_failures:
            raise R02RunBlocked(
                [
                    R02Blocker(
                        "approved_scope_mismatch",
                        "production execution requires the approved scope; "
                        f"mismatched: {scope_failures}",
                    )
                ]
            )
    if not execution_approved:
        raise R02RunBlocked(
            [
                R02Blocker(
                    "execution_not_approved",
                    "a separate user execution approval is required; the "
                    "preparation command never starts a real run",
                )
            ]
        )
    engine = engine or load_r02_engine()

    default_root = native_pipeline.REPO_ROOT / "runs" / STRATEGY_ID / REVISION
    root = Path(run_root or default_root).resolve()
    snapshot = read_r02_market(plan)
    code_hashes = _source_hashes()
    fingerprint = _input_fingerprint(plan, snapshot, code_hashes)
    archive_before = archive_tree_digest(plan.baseline_run_dir)

    request = runner_module.RunRequest(
        strategy_id=STRATEGY_ID,
        revision=REVISION,
        run_root=root,
        requested_run_id=requested_run_id,
        purpose="user-approved 20-case FULL r02 study",
        spec_path="doc/strategies/20261202-gold-trend-research-r02.md",
        revision_purpose="user-approved 15-case FULL r02 study",
    )
    def validate_stage(context: runner_module.RunContext) -> dict[str, Any]:
        verified = verify_r02_database(
            context.db_path,
            expected_cases=len(plan.cases),
            expected_window=(plan.requested_start, plan.requested_end),
            expected_price_basis=plan.price_basis,
            expected_share_semantics=plan.share_semantics,
        )
        common_ids = {
            check["check_id"]
            for check in runner_module.default_validate(context)["checks"]
        }
        return {
            "status": verified["status"],
            "checks": [
                check for check in verified["checks"]
                if check["check_id"] not in common_ids
            ],
            "failures": verified["failures"],
            "expected_cases": len(plan.cases),
        }

    execution = runner_module.RunExecution(
        fingerprint=fingerprint,
        expected_cases=len(plan.cases),
        run=lambda context: _execute_r02_cases(
            context,
            plan=plan,
            snapshot=snapshot,
            engine=engine,
            code_hashes=code_hashes,
        ),
        marker={
            "source_db": plan.source_db,
            "baseline_run_key": plan.baseline_run_key,
            "scope": approved_scope_marker(plan),
            "archive_preservation": {
                "checked_archive": plan.baseline_run_dir,
                "status": "pending",
            },
        },
        export=lambda context: export_r02_research(
            context.db_path, context.research_dir
        ),
        validate=validate_stage,
        document=lambda context, export_payload, validation_payload: (
            _write_r02_documents(
                context=context,
                plan=plan,
                export_result=_export_result_from_stage(export_payload),
                db_result=validation_payload,
                archive_before=archive_before,
            )
        ),
    )
    try:
        result = runner_module.run_full(
            request,
            execution,
            catalog_path=catalog_path,
            register=True,
            finalize=finalize,
        )
    except runner_module.RunCatalogError as exc:
        raise R02PipelineError(
            "Catalog registration failed after the archive was finalized; "
            "the Run is blocked and recoverable with "
            "recover_catalog_registration()"
        ) from exc
    return R02RunResult(
        run_id=result.run_id,
        run_key=result.run_key,
        status=result.status,
        staging_dir=(
            None if result.staging_dir is None else str(result.staging_dir)
        ),
        final_dir=None if result.final_dir is None else str(result.final_dir),
        database=str(result.database),
        research_dir=str(result.research_dir),
        case_ids=tuple(result.case_ids),
        artifacts=dict(result.artifacts),
        verification=dict(result.verification),
        archived=bool(result.archived),
    )


# ---------------------------------------------------------------------------
# schema-v3 research export


def _open_readonly(
    db_path: Path, *, timeout_seconds: float = BASE_QUERY_TIMEOUT_SECONDS
) -> sqlite3.Connection:
    uri = db_path.resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.execute("PRAGMA query_only=ON")
    connection.execute(f"PRAGMA busy_timeout={int(timeout_seconds * 1000)}")
    market.install_statement_timeout(connection, timeout_seconds)
    return connection


def _comparison_pairs_from_archive(db_path: Path) -> list[dict[str, Any]]:
    """Return the approved r02 comparison edges from the Run database."""

    connection = _open_readonly(db_path)
    try:
        rows = connection.execute(
            "SELECT c.case_id, c.kind, a.symbol FROM cases c "
            "JOIN case_assets ca ON ca.case_pk=c.case_pk "
            "JOIN assets a ON a.asset_pk=ca.asset_pk "
            "WHERE ca.role='trade' ORDER BY a.symbol, c.case_pk"
        ).fetchall()
    finally:
        connection.close()
    by_symbol: dict[str, dict[str, str]] = {}
    for case_id, kind, symbol in rows:
        by_symbol.setdefault(str(symbol), {})[str(kind).upper()] = str(case_id)
    pairs: list[dict[str, Any]] = []
    for symbol in sorted(by_symbol):
        roles = by_symbol[symbol]
        for left_kind, right_kind in (
            ("PYRAMID", "BH"),
            ("TREND25", "BH"),
            ("PYRAMID", "TREND25"),
            ("SMA50", "BH"),
            ("SMA50", "TREND25"),
            ("SMA50", "PYRAMID"),
        ):
            left = roles.get(left_kind)
            right = roles.get(right_kind)
            if left is None or right is None:
                continue
            pairs.append(
                {
                    "comparison": f"{left_kind}_vs_{right_kind}",
                    "left_case_id": left,
                    "right_case_id": right,
                    "benchmark_type": (
                        "buy_and_hold" if right_kind == "BH" else "strategy"
                    ),
                    "is_ex_post": 0,
                    "comparison_id": f"{left}::{right}",
                    "asset_symbol": symbol,
                    "left_kind": left_kind,
                    "right_kind": right_kind,
                }
            )
    return pairs


def export_r02_research(
    db_path: str | os.PathLike[str],
    research_dir: str | os.PathLike[str],
) -> dict[str, Any]:
    """Write the approved r02 CSVs through the shared standard exporter."""

    database = Path(db_path)
    destination = Path(research_dir)
    destination.mkdir(parents=True, exist_ok=True)
    result = export_module.build_standard_research(
        database,
        destination,
        comparison=True,
        periods=True,
        comparison_pairs=_comparison_pairs_from_archive(database),
    )
    artifacts = {
        str(entry["path"]): dict(entry)
        for entry in result.get("artifacts") or ()
        if isinstance(entry, Mapping)
    }
    missing = [name for name in PUBLISHED_CSVS if name not in artifacts]
    if missing:
        raise R02ExportError(f"missing required Research Outputs: {missing}")
    if "relative_paths.csv" in artifacts:
        raise R02ExportError(
            "period analysis unexpectedly persisted relative_paths.csv"
        )
    return {
        "db_path": str(database),
        "research_dir": str(destination),
        "status": str(result.get("status") or "completed"),
        "artifacts": artifacts,
        "limitations": list(result.get("limitations") or ()),
        "cases": int(result.get("cases") or 0),
    }


def _export_result_from_stage(
    export_payload: Mapping[str, Any],
) -> dict[str, Any]:
    artifacts: dict[str, Any] = {}
    for entry in export_payload.get("artifacts") or ():
        if isinstance(entry, Mapping):
            artifacts[str(entry.get("path"))] = dict(entry)
    return {
        "status": str(export_payload.get("status") or "completed"),
        "artifacts": artifacts,
        "limitations": list(export_payload.get("limitations") or ()),
    }


def _build_r02_documents(
    *,
    run_id: str,
    plan: R02StudyPlan,
    db_path: Path,
    research_dir: Path,
    export_result: Mapping[str, Any],
    db_result: Mapping[str, Any],
    created_at_utc: str,
    archive_before: Mapping[str, Any] | None,
    calendar_preservation: Mapping[str, Any] | None,
    finalize: bool,
    catalog_registration: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build and write the r02 manifest/verification extension documents."""

    verification = _verification_payload(
        run_id=run_id,
        plan=plan,
        db_result=db_result,
        export_result=export_result,
        research_dir=research_dir,
        archive_before=archive_before,
        calendar_preservation=calendar_preservation,
    )
    # The shared writer creates and hashes verification.json.
    manifest = _manifest_payload(
        run_id=run_id,
        plan=plan,
        db_path=db_path,
        research_dir=research_dir,
        created_at_utc=created_at_utc,
        verification=verification,
        export_artifacts=export_result.get("artifacts") or {},
        export_limitations=export_result.get("limitations") or (),
        archive_preservation=verification.get("archive_preservation"),
        calendar_preservation=calendar_preservation,
    )
    manifest["status"] = (
        "completed"
        if finalize and verification["status"] == "pass"
        else ("staged" if verification["status"] == "pass" else "blocked")
    )
    manifest["archived"] = bool(finalize and verification["status"] == "pass")
    if finalize:
        manifest["integration"]["catalog_registration"] = (
            "required" if catalog_registration == "required" else "skipped"
        )
    written = runner_module.write_research_documents(
        research_dir, manifest=manifest, verification=verification
    )
    manifest["artifacts"].append(dict(written["verification"]))
    return manifest, verification


def _write_r02_documents(
    *,
    context: runner_module.RunContext,
    plan: R02StudyPlan,
    export_result: Mapping[str, Any],
    db_result: Mapping[str, Any],
    archive_before: Mapping[str, Any] | None,
) -> dict[str, Any]:
    calendar_preservation = context.marker.get("calendar_artifact")
    if not isinstance(calendar_preservation, Mapping):
        calendar_preservation = None
    if calendar_preservation and calendar_preservation.get("status") == (
        "not_applicable"
    ):
        calendar_preservation = None
    manifest, verification = _build_r02_documents(
        run_id=context.run_id,
        plan=plan,
        db_path=context.db_path,
        research_dir=context.research_dir,
        export_result=export_result,
        db_result=db_result,
        created_at_utc=str(
            context.marker.get("created_at_utc") or native_pipeline._utc_now()
        ),
        archive_before=archive_before,
        calendar_preservation=calendar_preservation,
        finalize=bool(context.marker.get("_finalize")),
        catalog_registration=str(
            (context.marker.get("integration") or {}).get(
                "catalog_registration"
            )
            or "pending"
        ),
    )
    if verification.get("archive_preservation") is not None:
        context.marker["archive_preservation"] = dict(
            verification["archive_preservation"]
        )
    return {"manifest": manifest, "verification": verification}


# ---------------------------------------------------------------------------
# verification and manifest


def _check(
    check_id: str,
    passed: bool,
    expected: Any,
    actual: Any,
    evidence: str,
) -> dict[str, Any]:
    return {
        "check_id": check_id,
        "status": "pass" if passed else "fail",
        "expected": expected,
        "actual": actual,
        "evidence": evidence[:_MAX_MESSAGE_CHARS],
    }


def _duplicate_explicit_indexes(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    """Return explicit indexes that repeat another index's table/columns."""

    seen: dict[tuple[str, int, tuple[str, ...]], str] = {}
    duplicates: list[dict[str, Any]] = []
    tables = [
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]
    for table in tables:
        table_sql = _quote_identifier(table)
        for row in connection.execute(f"PRAGMA index_list({table_sql})"):
            name = str(row[1])
            unique = int(row[2])
            origin = str(row[3])
            if origin == "pk" or name.startswith("sqlite_autoindex"):
                continue
            columns = tuple(
                str(info[2])
                for info in connection.execute(
                    f"PRAGMA index_info({_quote_identifier(name)})"
                )
                if info[2] is not None
            )
            signature = (table, unique, columns)
            if signature in seen:
                duplicates.append(
                    {
                        "table": table,
                        "index": name,
                        "duplicates": seen[signature],
                        "columns": list(columns),
                    }
                )
            else:
                seen[signature] = name
    return duplicates


def _verify_r02_specific(
    db_path: str | os.PathLike[str],
    *,
    expected_cases: int = EXPECTED_CASES,
    expected_window: tuple[str, str] | None = None,
    expected_price_basis: str | None = None,
    expected_share_semantics: str | None = None,
) -> dict[str, Any]:
    connection = _open_readonly(Path(db_path))
    checks: list[dict[str, Any]] = []
    try:
        case_count = int(connection.execute("SELECT COUNT(*) FROM cases").fetchone()[0])
        if expected_window is not None:
            bounds = connection.execute(
                "SELECT MIN(start_date), MAX(end_date), "
                "COUNT(DISTINCT start_date || '|' || end_date) FROM cases"
            ).fetchone()
            actual_window = (
                None if bounds[0] is None else str(bounds[0]),
                None if bounds[1] is None else str(bounds[1]),
            )
            distinct_windows = int(bounds[2] or 0)
            expected_pair = (str(expected_window[0]), str(expected_window[1]))
            checks.append(
                _check(
                    "run:approved_window",
                    actual_window == expected_pair and distinct_windows == 1,
                    list(expected_pair),
                    {
                        "window": list(actual_window),
                        "distinct_windows": distinct_windows,
                    },
                    "every Case uses the approved start/end date pair",
                )
            )
            horizon = connection.execute(
                "SELECT COUNT(*), "
                "SUM(CASE WHEN last_active=? THEN 1 ELSE 0 END) FROM ("
                "SELECT case_pk, MAX(timestamp) AS last_active FROM case_state "
                "WHERE is_prestart=0 GROUP BY case_pk)",
                (expected_pair[1],),
            ).fetchone()
            horizon_cases = int(horizon[0] or 0)
            horizon_end = int(horizon[1] or 0)
            checks.append(
                _check(
                    "run:state_horizon",
                    horizon_cases == case_count
                    and horizon_end == case_count,
                    {
                        "cases": case_count,
                        "last_active_state": expected_pair[1],
                    },
                    {
                        "cases_with_states": horizon_cases,
                        "cases_ending_on_approved_end": horizon_end,
                    },
                    "every Case's last active state is the approved end date",
                )
            )
        metadata_rows = dict(
            connection.execute(
                "SELECT key, value_json FROM run_metadata"
            ).fetchall()
        )
        if expected_price_basis is not None:
            raw = metadata_rows.get("price_basis")
            try:
                price_basis = json.loads(str(raw)) if raw is not None else None
            except json.JSONDecodeError:
                price_basis = "<<invalid json>>"
            checks.append(
                _check(
                    "run:price_basis",
                    price_basis == expected_price_basis,
                    expected_price_basis,
                    price_basis,
                    "run_metadata.price_basis",
                )
            )
        if expected_share_semantics is not None:
            raw = metadata_rows.get("initial_settings")
            share_semantics: Any = None
            try:
                settings = json.loads(str(raw)) if raw is not None else {}
            except json.JSONDecodeError:
                settings = "<<invalid json>>"
            if isinstance(settings, Mapping):
                share_semantics = settings.get("share_semantics")
            checks.append(
                _check(
                    "run:share_semantics",
                    share_semantics == expected_share_semantics,
                    expected_share_semantics,
                    share_semantics,
                    "run_metadata.initial_settings.share_semantics",
                )
            )
        indicator_failures: list[dict[str, Any]] = []
        replay_evidence: list[dict[str, Any]] = []
        replay_status: dict[str, Any] = {}
        indicator_rows: list[dict[str, Any]] = []
        expected_series = (
            len(ASSET_SYMBOLS) * 2
            if expected_cases == EXPECTED_CASES
            else None
        )
        try:
            from backtest_lab.strategies.gold_trend_research import (
                indicator_methods as indicator_module,
            )

            for table, expected_columns in (
                ("indicator_series", native_module.INDICATOR_SERIES_COLUMNS),
                (
                    "case_indicator_series",
                    native_module.CASE_INDICATOR_SERIES_COLUMNS,
                ),
            ):
                actual_columns = {
                    str(row[1])
                    for row in connection.execute(
                        f"PRAGMA table_info({_quote_identifier(table)})"
                    )
                }
                if actual_columns != set(expected_columns):
                    indicator_failures.append(
                        {
                            "problem": f"{table} columns",
                            "expected": sorted(expected_columns),
                            "actual": sorted(actual_columns),
                        }
                    )
            indicator_rows = native_module.read_indicator_series(connection)
            if not indicator_rows:
                indicator_failures.append(
                    {"problem": "no indicator_series rows"}
                )
            indicator_ids = sorted(
                str(row[0])
                for row in connection.execute(
                    "SELECT case_id FROM cases WHERE kind IN ('PYRAMID','SMA50')"
                )
            )
            signal_assets = connection.execute(
                "SELECT COUNT(DISTINCT a.symbol) FROM cases c "
                "JOIN case_assets ca ON ca.case_pk=c.case_pk "
                "JOIN assets a ON a.asset_pk=ca.asset_pk "
                "WHERE c.kind IN ('PYRAMID','SMA50') AND ca.role='trade'"
            ).fetchone()[0]
            signal_kinds = {
                str(row[0]) for row in connection.execute(
                    "SELECT DISTINCT kind FROM cases WHERE kind IN ('PYRAMID','SMA50')"
                )
            }
            expected_signal_series = int(signal_assets) * len(signal_kinds)
            if expected_series is not None:
                expected_signal_series = expected_series
            if expected_series is not None and len(indicator_ids) != len(indicator_rows):
                indicator_failures.append(
                    {
                        "problem": "approved case/series count",
                        "cases": len(indicator_ids),
                        "series": len(indicator_rows),
                    }
                )
            if len(indicator_rows) != expected_signal_series:
                indicator_failures.append(
                    {
                        "problem": "indicator series count",
                        "expected": expected_signal_series,
                        "actual": len(indicator_rows),
                    }
                )
            linked_cases = sorted(
                case_id
                for row in indicator_rows
                for case_id in row["case_ids"]
            )
            if linked_cases != indicator_ids:
                indicator_failures.append(
                    {
                        "problem": "case link mismatch",
                        "expected": indicator_ids,
                        "actual": linked_cases,
                    }
                )
            if expected_series is not None and len(indicator_rows) != expected_series:
                indicator_failures.append(
                    {
                        "problem": "approved series count",
                        "expected": expected_series,
                        "actual": len(indicator_rows),
                    }
                )
            prices_by_asset: dict[str, pd.Series] = {}
            for row in indicator_rows:
                price_rows = connection.execute(
                    "SELECT timestamp, close FROM input_prices "
                    "WHERE asset_pk=? ORDER BY timestamp",
                    (int(row["asset_pk"]),),
                ).fetchall()
                if not price_rows:
                    indicator_failures.append(
                        {
                            "case_ids": list(row["case_ids"]),
                            "problem": "no input prices",
                        }
                    )
                    continue
                prices_by_asset[str(row["asset_id"])] = pd.Series(
                    [float(price_row[1]) for price_row in price_rows],
                    index=pd.to_datetime(
                        [str(price_row[0]) for price_row in price_rows]
                    ),
                    name=str(row["asset_id"]),
                )
            replay_status = native_module.verify_indicator_series(
                connection, prices_by_asset
            )
            raw_digests = metadata_rows.get("indicator_frame_digests")
            try:
                frame_digests = (
                    json.loads(str(raw_digests))
                    if raw_digests is not None
                    else {}
                )
            except json.JSONDecodeError:
                frame_digests = {}
                indicator_failures.append(
                    {"problem": "indicator_frame_digests is not valid JSON"}
                )
            if not isinstance(frame_digests, Mapping):
                frame_digests = {}
                indicator_failures.append(
                    {"problem": "indicator_frame_digests is not an object"}
                )
            expected_fingerprints = {
                str(row["fingerprint"]) for row in indicator_rows
            }
            if set(frame_digests) != expected_fingerprints:
                indicator_failures.append(
                    {
                        "problem": "frame digest coverage",
                        "expected": sorted(expected_fingerprints),
                        "actual": sorted(frame_digests),
                    }
                )
            for row in indicator_rows:
                closes = prices_by_asset.get(str(row["asset_id"]))
                if closes is None:
                    continue
                frame = indicator_module.replay_indicator_series(row, closes)
                summary = frame_summary(frame)
                expected_summary = frame_digests.get(str(row["fingerprint"]))
                if expected_summary != summary:
                    expected_map = (
                        expected_summary
                        if isinstance(expected_summary, Mapping)
                        else {}
                    )
                    fields = [
                        name
                        for name in sorted(set(summary) | set(expected_map))
                        if expected_map.get(name) != summary.get(name)
                    ]
                    indicator_failures.append(
                        {
                            "case_ids": list(row["case_ids"]),
                            "fingerprint": row["fingerprint"],
                            "problem": "actual signals differ from replay",
                            "fields": fields[:8],
                        }
                    )
                replay_evidence.append(
                    {
                        "case_ids": list(row["case_ids"]),
                        "fingerprint": str(row["fingerprint"]),
                        "indicator_name": str(row["indicator_name"]),
                        "rows": summary["rows"],
                        "first_date": summary["first_date"],
                        "last_date": summary["last_date"],
                        "frame_sha256": summary["frame_sha256"],
                        "direction_positive": summary.get("direction_positive"),
                        "direction_negative": summary.get("direction_negative"),
                        "final_direction": summary.get("final_direction"),
                        "final_confirmed_lines": summary.get(
                            "final_confirmed_lines"
                        ),
                    }
                )
        except Exception as exc:  # noqa: BLE001 - surfaced as a failed check
            indicator_failures.append(
                {"problem": f"{type(exc).__name__}: {exc}"[:400]}
            )
        checks.append(
            _check(
                "run:indicator_replay",
                not indicator_failures
                and len(indicator_rows) == expected_signal_series
                and len(replay_evidence) == len(indicator_rows),
                {
                    "series": len(indicator_rows),
                    "links": len(indicator_ids),
                    "methods": ["line_break_3", "sma50_deviation"],
                    "compare": "actual execution signals vs replay "
                    "(dates, values, direction, deviation changes, confirmed blocks)",
                },
                {
                    "replay": replay_status,
                    "series": len(indicator_rows),
                    "frames": replay_evidence,
                    "failures": indicator_failures[:5],
                },
                "indicator_series/case_indicator_series metadata replays from the "
                "stored input prices and matches the execution-time signal digest",
            )
        )
        decision_failures: list[dict[str, Any]] = []
        decision_evidence: list[dict[str, Any]] = []
        try:
            raw_digests = metadata_rows.get("decision_timestamp_digests")
            try:
                stored_digests = (
                    json.loads(str(raw_digests))
                    if raw_digests is not None
                    else {}
                )
            except json.JSONDecodeError:
                stored_digests = {}
                decision_failures.append(
                    {"problem": "decision_timestamp_digests is not valid JSON"}
                )
            if not isinstance(stored_digests, Mapping):
                stored_digests = {}
                decision_failures.append(
                    {"problem": "decision_timestamp_digests is not an object"}
                )
            case_rows = connection.execute(
                "SELECT case_pk, case_id FROM cases ORDER BY case_id"
            ).fetchall()
            if set(stored_digests) != {str(row[1]) for row in case_rows}:
                decision_failures.append(
                    {"problem": "decision digest case coverage mismatch"}
                )
            for case_pk, case_id in case_rows:
                timestamps = [
                    str(row[0])
                    for row in connection.execute(
                        "SELECT timestamp FROM decisions WHERE case_pk=? "
                        "ORDER BY decision_id",
                        (int(case_pk),),
                    )
                ]
                actual_digest = decision_timestamp_digest(timestamps)
                expected_digest = stored_digests.get(str(case_id))
                if expected_digest != actual_digest:
                    decision_failures.append(
                        {
                            "case_id": str(case_id),
                            "problem": "decision timestamps differ from the "
                            "execution judgments",
                        }
                    )
                decision_evidence.append(
                    {
                        "case_id": str(case_id),
                        "decisions": len(timestamps),
                        "first": timestamps[0] if timestamps else None,
                        "last": timestamps[-1] if timestamps else None,
                        "digest": actual_digest,
                    }
                )
        except Exception as exc:  # noqa: BLE001 - failed check
            decision_failures.append(
                {"problem": f"{type(exc).__name__}: {exc}"[:400]}
            )
        checks.append(
            _check(
                "run:decision_timestamps",
                not decision_failures,
                "stored decisions.timestamp equals the execution judgments",
                {
                    "cases": len(decision_evidence),
                    "failures": decision_failures[:5],
                    "evidence": decision_evidence,
                },
                "decisions.timestamp keeps the actual judged close (it is not "
                "a case_state key); moved warm-up judgments are detected",
            )
        )
        columns = {
            str(row[1])
            for row in connection.execute("PRAGMA table_info(asset_holdings)")
        }
        checks.append(
            _check(
                "opt03:no_holdings_target_weight",
                "target_weight" not in columns,
                "column absent",
                "target_weight" if "target_weight" in columns else "absent",
                "PRAGMA table_info(asset_holdings)",
            )
        )
        duplicate_indexes = _duplicate_explicit_indexes(connection)
        checks.append(
            _check(
                "opt04:no_duplicate_indexes",
                not duplicate_indexes,
                [],
                duplicate_indexes,
                "explicit indexes have unique (table, uniqueness, columns) signatures",
            )
        )
    finally:
        connection.close()

    failures = [check for check in checks if check["status"] == "fail"]
    return {
        "status": "pass" if not failures else "fail",
        "checks": checks,
        "failures": failures,
        "expected_cases": expected_cases,
    }


def _verify_sma50_results(
    connection: sqlite3.Connection,
) -> dict[str, Any]:
    """Recompute SMA50 decision rules and integer fills from archived inputs."""

    failures: list[dict[str, Any]] = []
    evidence: list[dict[str, Any]] = []
    rows = connection.execute(
        "SELECT c.case_pk, c.case_id, c.parameters_json, a.asset_pk "
        "FROM cases c JOIN case_assets ca ON ca.case_pk=c.case_pk "
        "JOIN assets a ON a.asset_pk=ca.asset_pk "
        "WHERE c.kind='SMA50' AND ca.role='trade' ORDER BY c.case_id"
    ).fetchall()
    try:
        for case_pk, case_id, raw_parameters, asset_pk in rows:
            parameters = json.loads(str(raw_parameters))
            price_rows = connection.execute(
                "SELECT timestamp, close FROM input_prices "
                "WHERE asset_pk=? ORDER BY timestamp", (int(asset_pk),)
            ).fetchall()
            prices = pd.Series(
                [float(row[1]) for row in price_rows],
                index=pd.to_datetime([str(row[0]) for row in price_rows]),
            )
            sma50 = prices.rolling(50, min_periods=50).mean()
            deviation = 100.0 * (prices / sma50 - 1.0)
            previous = deviation.shift(1)
            delta = deviation - previous
            valid = deviation.notna() & previous.notna() & delta.notna()
            window = connection.execute(
                "SELECT start_date, end_date FROM cases WHERE case_pk=?",
                (int(case_pk),),
            ).fetchone()
            first_state = connection.execute(
                "SELECT MIN(timestamp) FROM case_state "
                "WHERE case_pk=? AND is_prestart=0", (int(case_pk),)
            ).fetchone()[0]
            first_execution = pd.Timestamp(first_state or window[0])
            judgment_start = prices.index[
                max(0, prices.index.get_loc(first_execution) - 1)
            ]
            expected_dates = list(
                prices.index[
                    deviation.notna()
                    & (prices.index >= judgment_start)
                    & (prices.index <= pd.Timestamp(window[1]))
                ].strftime("%Y-%m-%d")
            )
            decisions = connection.execute(
                "SELECT decision_id, timestamp, details_json FROM decisions "
                "WHERE case_pk=? ORDER BY decision_id", (int(case_pk),)
            ).fetchall()
            details = [
                (int(row[0]), str(row[1]), json.loads(str(row[2])))
                for row in decisions
            ]
            actual_dates = [row[1] for row in details]
            if actual_dates != expected_dates:
                failures.append({
                    "case_id": case_id,
                    "problem": "decision dates differ from finite D/Delta dates",
                    "expected": expected_dates[:3],
                    "actual": actual_dates[:3],
                })
                continue
            fills = connection.execute(
                "SELECT decision_id, timestamp, side, quantity, reference_price, "
                "fill_price, notional, fee, slippage, cost FROM fills "
                "WHERE case_pk=? ORDER BY fill_id", (int(case_pk),)
            ).fetchall()
            holdings = connection.execute(
                "SELECT h.timestamp, h.quantity FROM asset_holdings h "
                "WHERE h.case_pk=? ORDER BY h.timestamp", (int(case_pk),)
            ).fetchall()
            if any(abs(float(row[1]) - round(float(row[1]))) > 1e-9
                   or float(row[1]) < 0.0 for row in holdings):
                failures.append({"case_id": case_id, "problem": "non-integer/negative holding"})
            if any(
                float(row[3]) <= 0.0
                or abs(float(row[3]) - round(float(row[3]))) > 1e-9
                for row in fills
            ):
                failures.append({"case_id": case_id, "problem": "non-positive/non-integer fill"})
            fill_by_decision = {int(row[0]): row for row in fills if row[0] is not None}
            unit = INITIAL_CASH * float(parameters["order_ratio"])
            expected_quantity = 0
            filled_count = 0
            for decision_id, date_text, detail in details:
                stamp = pd.Timestamp(date_text)
                d_value = float(deviation.loc[stamp])
                previous_value = float(previous.loc[stamp])
                change = float(delta.loc[stamp])
                held = float(detail.get("pretrade_quantity", 0.0))
                if pd.isna(change) and pd.isna(previous_value):
                    order_type, budget = "hold", 0.0
                elif not math.isclose(float(change), d_value - previous_value, abs_tol=1e-9):
                    failures.append({"case_id": case_id, "problem": "Delta != D - previous_D"})
                    continue
                elif d_value > 0.0 and previous_value <= 0.0:
                    order_type, budget = "entry", unit
                elif d_value > 0.0 and change > 0.0:
                    if held > 0.0:
                        order_type, budget = "buy", unit
                    else:
                        order_type, budget = "entry", unit
                elif change < 0.0:
                    order_type, budget = "sell", 2.0 * unit
                else:
                    order_type, budget = "hold", 0.0
                if detail.get("order_type") != order_type:
                    failures.append({"case_id": case_id, "problem": "D/Delta order rule"})
                    continue
                if not math.isclose(float(detail.get("order_unit", -1)), unit, abs_tol=1e-9):
                    failures.append({"case_id": case_id, "problem": "order_unit is not fixed U"})
                expected_reference = float(prices.loc[stamp])
                if not math.isclose(
                    float(detail.get("reference_close", -1)), expected_reference, abs_tol=1e-9
                ):
                    failures.append({"case_id": case_id, "problem": "signal close mismatch"})
                if not math.isclose(float(detail.get("requested_budget", -1)), budget, abs_tol=1e-9):
                    failures.append({"case_id": case_id, "problem": "fixed U budget rule"})
                fill = fill_by_decision.get(decision_id)
                if order_type == "hold":
                    if fill is not None or detail.get("execution_status") != "no_fill":
                        failures.append({"case_id": case_id, "problem": "hold produced a fill"})
                    continue
                if fill is None:
                    if detail.get("execution_status") not in {"pending", "no_fill"}:
                        failures.append({"case_id": case_id, "problem": "missing fill/status"})
                    continue
                filled_count += 1
                execution = str(fill[1])
                next_date = prices.index[prices.index.get_loc(stamp) + 1].strftime("%Y-%m-%d")
                if execution != next_date:
                    failures.append({"case_id": case_id, "problem": "fill is not next close"})
                reference = float(prices.loc[pd.Timestamp(execution)])
                if order_type == "entry" or order_type == "buy":
                    if d_value <= 0.0:
                        failures.append({"case_id": case_id, "problem": "negative-deviation buy"})
                    expected_quantity = min(
                        math.floor(budget / reference + 1e-12),
                        math.floor(float(detail.get("pretrade_cash", 0.0)) /
                                   (reference * (1.0 + SLIPPAGE_RATE) * (1.0 + FEE_RATE)) + 1e-12),
                    )
                    expected_quantity = max(0, expected_quantity)
                    if str(fill[2]) != "buy":
                        failures.append({"case_id": case_id, "problem": "buy side mismatch"})
                else:
                    expected_quantity = max(0, min(
                        math.floor(budget / reference + 1e-12), int(held)
                    ))
                    if str(fill[2]) != "sell":
                        failures.append({"case_id": case_id, "problem": "sell side mismatch"})
                expected_fill_price = reference * (
                    1.0 + SLIPPAGE_RATE if str(fill[2]) == "buy" else 1.0 - SLIPPAGE_RATE
                )
                if not math.isclose(float(fill[4]), reference, abs_tol=1e-9):
                    failures.append({"case_id": case_id, "problem": "fill reference price"})
                if not math.isclose(float(fill[5]), expected_fill_price, abs_tol=1e-9):
                    failures.append({"case_id": case_id, "problem": "fill slippage price"})
                expected_notional = expected_fill_price * expected_quantity
                expected_fee = expected_notional * FEE_RATE
                expected_slippage = reference * SLIPPAGE_RATE * expected_quantity
                for actual, expected, problem in (
                    (float(fill[6]), expected_notional, "fill notional"),
                    (float(fill[7]), expected_fee, "fill fee"),
                    (float(fill[8]), expected_slippage, "fill slippage"),
                    (float(fill[9]), expected_fee + expected_slippage, "fill cost"),
                ):
                    if not math.isclose(actual, expected, abs_tol=1e-8):
                        failures.append({"case_id": case_id, "problem": problem})
                if int(detail.get("quantity", -1)) != expected_quantity or not math.isclose(
                    float(fill[3]), expected_quantity, abs_tol=1e-9
                ):
                    failures.append({"case_id": case_id, "problem": "integer quantity/holding limit"})
            evidence.append({"case_id": case_id, "decisions": len(details), "linked_fills": filled_count})
    except Exception as exc:  # noqa: BLE001 - surfaced as a failed check
        failures.append({"problem": f"{type(exc).__name__}: {exc}"[:400]})
    return {"failures": failures[:10], "cases": evidence, "failure_count": len(failures)}


def verify_r02_database(
    db_path: str | os.PathLike[str],
    *,
    expected_cases: int = EXPECTED_CASES,
    expected_window: tuple[str, str] | None = None,
    expected_price_basis: str | None = None,
    expected_share_semantics: str | None = None,
) -> dict[str, Any]:
    """Run the shared mandatory checks and r02-specific verification."""
    common = validation_module.validate_run_database(
        db_path, expected_cases=expected_cases
    )
    if any(
        check["status"] == "fail"
        and check["check_id"] in {"db:present", "db:open", "db:schema"}
        for check in common["checks"]
    ):
        return {
            **common,
            "failures": [check for check in common["checks"] if check["status"] == "fail"],
            "expected_cases": expected_cases,
        }
    specific = _verify_r02_specific(
        db_path,
        expected_cases=expected_cases,
        expected_window=expected_window,
        expected_price_basis=expected_price_basis,
        expected_share_semantics=expected_share_semantics,
    )
    sma50_connection = _open_readonly(Path(db_path))
    try:
        sma50 = _verify_sma50_results(sma50_connection)
    finally:
        sma50_connection.close()
    sma50_count = int(sma50.pop("failure_count"))
    expected_sma50 = (
        len(ASSET_SYMBOLS) if expected_cases == EXPECTED_CASES else None
    )
    sma50_passed = sma50_count == 0 and (
        expected_sma50 is None or len(sma50["cases"]) == expected_sma50
    )
    sma50_check = _check(
        "run:sma50_decision_rules",
        sma50_passed,
        "finite D/Delta decisions, fixed U budgets, next-close integer fills",
        sma50,
        "independent whole-result SMA50 decision and fill reconstruction",
    )
    checks = [*common["checks"], *specific["checks"], sma50_check]
    failures = [check for check in checks if check["status"] == "fail"]
    return {
        **specific,
        "status": "fail" if failures else "pass",
        "checks": checks,
        "failures": failures,
        "expected_cases": expected_cases,
    }




def _manifest_payload(
    *,
    run_id: str,
    plan: R02StudyPlan,
    db_path: Path,
    research_dir: Path,
    created_at_utc: str,
    verification: Mapping[str, Any],
    export_artifacts: Mapping[str, Any],
    export_limitations: Sequence[str],
    archive_preservation: Mapping[str, Any] | None = None,
    calendar_preservation: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    database_artifact = manifest_module.artifact_entry(db_path, kind="run_database")
    csv_artifacts = []
    period_outputs: dict[str, Any] = {}
    for name in PUBLISHED_CSVS:
        path = research_dir / name
        if not path.is_file():
            raise R02ExportError(f"missing Research Output: {path}")
        metadata = dict(export_artifacts.get(name) or {})
        entry = manifest_module.artifact_entry(
            path,
            kind=name.removesuffix(".csv"),
            rows=metadata.get("rows"),
        )
        entry["status"] = str(metadata.get("status") or "completed")
        if metadata.get("reason"):
            entry["reason"] = str(metadata["reason"])
        if metadata.get("columns") is not None:
            entry["columns"] = list(metadata["columns"])
        if name in {"regime.csv", "underperformance_periods.csv"}:
            coverage = metadata.get("coverage")
            entry["coverage"] = dict(coverage) if isinstance(coverage, Mapping) else {}
            period_outputs[name] = {
                "status": entry["status"],
                "coverage": entry["coverage"],
                "partial": entry["coverage"].get("partial_rows"),
                "skipped": entry["coverage"].get(
                    "skipped_windows", entry["coverage"].get("cases_without_periods")
                ),
            }
        csv_artifacts.append(entry)
    payload = {
        "scope_marker": approved_scope_marker(plan),
        "execution": {
            "requested_start": plan.requested_start,
            "requested_end": plan.requested_end,
            "warmup_start": plan.warmup_start,
            "currency": CURRENCY,
            "calendar": CALENDAR,
            "calendar_source": plan.calendar_source,
            "calendar_provider": plan.calendar_provider,
            "calendar_provider_version": plan.calendar_provider_version,
            "calendar_sha256": plan.calendar_sha256,
            "timezone": TIMEZONE,
            "initial_cash": INITIAL_CASH,
            "initial_performance": INITIAL_PERFORMANCE,
            "transaction_cost_rate": TRANSACTION_COST_RATE,
            "cash_yield": 0.0,
            "fractional_shares": False,
            "share_semantics": plan.share_semantics,
            "price_basis": plan.price_basis,
            "decision_timestamp": "signal/decision close",
            "execution_date": "next eligible close (NULL/NaT when pending)",
            "fill_timestamp": "execution close",
            "signal_execution": "confirmed 3LB block -> next eligible close",
            "trend25_execution": "first active close of each calendar month",
        },
        "inputs": {
            "source": "stock.db",
            "locator": plan.source_db,
            "read_only": True,
            "coverage": plan.coverage.as_dict(),
            "calendar_artifact": dict(
                calendar_preservation
                or {"status": "not_checked"}
            ),
            "calendar_provenance": [
                dict(item) for item in plan.coverage.calendar_provenance
            ],
        },
        "cases": {
            "count": len(plan.cases),
            "per_asset": len(STRATEGY_TOKENS),
            "strategies": list(STRATEGY_TOKENS),
            "assets": list(ASSET_SYMBOLS),
        },
        "analysis_rules": {
            "summary_metrics": (
                "Runtime performance index -> FFN calc_stats; net of the "
                "transactions cost; core metrics are not recomputed"
            ),
            "turnover": (
                "gross fill notional / mean active NAV, annualized by "
                "365.25/elapsed_days; includes the initial trade"
            ),
            "cost_total": "sum(fills.fee) + sum(fills.slippage)",
            "regime_rule_id": "regime_registry_v1",
            "underperformance_methods": ["HWM_RELATIVE", "ROLLING_RETURN"],
            "rolling_windows": [21, 63, 126, 252],
            "top_n": 3,
            "matched_comparator": "none for r02 (no ex-post fixed match case)",
            "relative_paths": "not_created",
            "period_artifacts": period_outputs,
        },
        "baseline_reuse": baseline_reuse_report(),
        "archive_preservation": dict(archive_preservation or {
            "status": "not_checked",
            "reason": "no archive digest was supplied",
        }),
        "limitations": [
            "stock.db is read-only; no fallback or source mixing is performed.",
            (
                "No approved independent trading-day calendar was supplied; the "
                "shared five-asset price-date calendar is used, no holiday is "
                "inferred and no date is dropped."
                if plan.calendar_source == CALENDAR_SOURCE_PRICE_DATES
                else "Synthetic fixture sessions are read from "
                "r02_fixture_calendar; no holiday is inferred."
                if plan.calendar_source == CALENDAR_SOURCE_FIXTURE
                else "The declared independent calendar must match the shared "
                "active price dates exactly; no holiday is inferred."
            ),
            "Integer quantities are research units of the adjusted-close "
            "series, not broker-tradable share counts.",
            "A PYRAMID judgment from the warm-up session before the first "
            "active Case state keeps its actual decisions.timestamp (it is "
            "not a case_state foreign key); its fill is linked on the next "
            "eligible session.",
            "No r02 ex-post exposure-matched comparator is defined or generated.",
            *[str(item) for item in export_limitations],
        ],
    }
    return manifest_module.build_manifest(
        run_id=run_id,
        run_key=f"{STRATEGY_ID}/{REVISION}/{run_id}",
        strategy_id=STRATEGY_ID,
        revision=REVISION,
        profile=PROFILE,
        status="staged",
        archived=False,
        created_at_utc=created_at_utc,
        schema_version=SCHEMA_VERSION,
        contract_version=CONTRACT_VERSION,
        execution=payload.pop("execution"),
        inputs=payload.pop("inputs"),
        cases=payload.pop("cases"),
        analysis_rules=payload.pop("analysis_rules"),
        limitations=payload.pop("limitations"),
        artifacts=[database_artifact, *csv_artifacts],
        verification=verification,
        extra={
            "published": False,
            "official": False,
            "integration": {
                "catalog_registration": "pending",
                "report_preview": "not_run",
                "official_promotion": "withheld",
            },
            "builder": BUILDER,
            "builder_version": BUILDER_VERSION,
            **payload,
        },
    )


def _verification_payload(
    *,
    run_id: str,
    plan: R02StudyPlan,
    db_result: Mapping[str, Any],
    export_result: Mapping[str, Any],
    research_dir: Path,
    archive_before: Mapping[str, Any] | None = None,
    calendar_preservation: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    marker = approved_scope_marker(plan)
    checks = [dict(check) for check in db_result.get("checks", ())]
    scope_failures = [] if plan.fixture_mode else _approved_scope_failures(marker)
    checks.append(
        _check(
            "verification:approved_scope_marker",
            not scope_failures,
            "approved 2013-01-01..2026-11-06 adjusted/integer scope"
            if not plan.fixture_mode
            else "fixture scope recorded",
            {
                "mismatched": scope_failures,
                "marker": marker,
            },
            "the scope marker records the executed window, price basis, "
            "unit semantics, calendar source and case universe",
        )
    )
    checks.append(
        _check(
            "preparation:stock_coverage",
            plan.coverage.ready,
            "ready",
            plan.coverage.status,
            "the approved warm-up/end window is fully covered",
        )
    )
    checks.append(
        _check(
            "preparation:case_universe",
            len(plan.cases) == int(db_result.get("expected_cases", 0)),
            db_result.get("expected_cases"),
            len(plan.cases),
            "the executed plan matches the verified case count",
        )
    )
    checks.append(
        _check(
            "preparation:warmup_indicator",
            all(
                asset.warmup_rows > 0
                and asset.warmup_direction != 0
                and asset.warmup_confirmed_lines >= MIN_WARMUP_CONFIRMED_LINES
                for asset in plan.coverage.assets
            ),
            {
                "min_confirmed_lines": MIN_WARMUP_CONFIRMED_LINES,
                "direction": "non-zero",
            },
            {
                asset.symbol: {
                    "warmup_rows": asset.warmup_rows,
                    "direction": asset.warmup_direction,
                    "confirmed_lines": asset.warmup_confirmed_lines,
                    "last_warmup_date": asset.warmup_last_date,
                }
                for asset in plan.coverage.assets
            },
            "every asset has a confirmed 3LB state before the active window",
        )
    )
    expected_calendar_sources = (
        [CALENDAR_SOURCE_FIXTURE]
        if plan.fixture_mode
        else [CALENDAR_SOURCE_APPROVED]
    )
    checks.append(
        _check(
            "preparation:calendar_source",
            plan.coverage.calendar_source in expected_calendar_sources,
            expected_calendar_sources,
            {
                "calendar_source": plan.coverage.calendar_source,
                "provider": plan.calendar_provider,
                "provider_version": plan.calendar_provider_version,
                "sha256": plan.calendar_sha256,
            },
            "a production plan must be validated by the approved independent "
            "calendar artifact; a fixture plan by its declared calendar",
        )
    )
    if archive_before is None:
        archive_result: dict[str, Any] = {
            "status": "not_checked",
            "reason": "no archive digest was supplied",
            "changes": [],
            "change_count": 0,
        }
    else:
        archive_result = check_archive_preserved(
            archive_before,
            archive_tree_digest(str(archive_before.get("root"))),
        )
    checks.append(
        _check(
            "archive:baseline_preserved",
            archive_result["status"] in {"preserved", "not_checked"},
            {
                "unchanged_files": (archive_before or {}).get("files"),
                "sha256": (archive_before or {}).get("sha256"),
            },
            archive_result,
            "the immutable framework baseline archive was unchanged before and "
            "after this Run's export",
        )
    )
    if calendar_preservation is None:
        calendar_result: dict[str, Any] = {
            "status": "not_checked",
            "reason": "no calendar artifact was preserved for this Run",
            "changes": [],
        }
    else:
        preserved_relative = str(
            calendar_preservation.get("preserved_path") or ""
        )
        preserved = research_dir.parent / preserved_relative
        actual_sha = (
            native_pipeline._sha256_file(preserved)
            if preserved.is_file()
            else None
        )
        actual_bytes = preserved.stat().st_size if preserved.is_file() else None
        ok = (
            bool(preserved_relative)
            and preserved.is_file()
            and actual_sha == calendar_preservation.get("sha256")
            and actual_bytes == calendar_preservation.get("bytes")
            and bool(calendar_preservation.get("original_locator"))
        )
        calendar_result = {
            "status": "preserved" if ok else "changed",
            "original_locator": calendar_preservation.get("original_locator"),
            "preserved_path": preserved_relative,
            "sha256_expected": calendar_preservation.get("sha256"),
            "sha256_actual": actual_sha,
            "bytes_expected": calendar_preservation.get("bytes"),
            "bytes_actual": actual_bytes,
        }
    checks.append(
        _check(
            "calendar:artifact_preserved",
            calendar_result["status"] in {"preserved", "not_checked"},
            {
                "status": "preserved",
                "sha256": (calendar_preservation or {}).get("sha256"),
            },
            calendar_result,
            "the approved calendar artifact keeps a durable hashed copy and "
            "its original locator in the Run source snapshot",
        )
    )
    provenance = [dict(item) for item in plan.coverage.calendar_provenance]
    if plan.fixture_mode:
        provenance_ok = True
        provenance_actual: dict[str, Any] = {
            "status": "fixture calendar declared in the source database",
            "assets": len(provenance),
        }
    else:
        mismatched = [
            item
            for item in provenance
            if int(item.get("missing") or 0)
            or int(item.get("unexpected") or 0)
        ]
        listing_ok = all(
            int(item.get("pre_listing_sessions") or 0) == 0
            or (
                isinstance(item.get("listing"), Mapping)
                and item.get("compared_from")
                == item["listing"].get("first_session")
            )
            for item in provenance
        )
        provenance_ok = (
            len(provenance) == len(ASSET_SYMBOLS)
            and not mismatched
            and listing_ok
        )
        provenance_actual = {
            "assets": len(provenance),
            "mismatched": mismatched[:5],
            "listing_ok": listing_ok,
            "provenance": provenance,
        }
    checks.append(
        _check(
            "calendar:warmup_provenance",
            provenance_ok,
            {
                "assets": len(ASSET_SYMBOLS),
                "missing": 0,
                "unexpected": 0,
                "pre_listing": "only before an officially documented listing date",
            },
            provenance_actual,
            "every ticker is compared to the approved calendar from its own "
            "first session (warm-up included); pre-listing gaps are recorded "
            "with the official listing provenance",
        )
    )
    checks.append(
        _check(
            "export:required_artifacts",
            all((research_dir / name).is_file() for name in PUBLISHED_CSVS),
            list(PUBLISHED_CSVS),
            sorted(path.name for path in research_dir.glob("*.csv")),
            "all five canonical CSV outputs exist",
        )
    )
    period_outputs: dict[str, Any] = {}
    for name in ("regime.csv", "underperformance_periods.csv"):
        metadata = dict(
            (export_result.get("artifacts") or {}).get(name) or {}
        )
        coverage = metadata.get("coverage")
        period_outputs[name] = {
            "status": metadata.get("status"),
            "coverage": dict(coverage) if isinstance(coverage, Mapping) else {},
            "partial": (
                coverage.get("partial_rows")
                if isinstance(coverage, Mapping)
                else None
            ),
            "skipped": (
                coverage.get("skipped_windows", coverage.get("cases_without_periods"))
                if isinstance(coverage, Mapping)
                else None
            ),
        }
        checks.append(
            _check(
                f"export:{name}:coverage",
                isinstance(coverage, Mapping)
                and bool(coverage),
                "coverage metadata present",
                "present" if isinstance(coverage, Mapping) and coverage else "missing",
                "period artifact keeps partial/skipped/case coverage",
            )
        )
    checks.append(
        _check(
            "export:period_status",
            export_result.get("status") == "completed",
            "completed",
            export_result.get("status"),
            "shared period engine completed without a blocked case",
        )
    )
    checks.append(
        _check(
            "policy:fail_closed_preparation",
            plan.ready,
            "ready plan executed",
            plan.status,
            "plan had no open coverage/policy blocker when execution started",
        )
    )
    verification = manifest_module.build_verification(
        run_id=run_id,
        run_key=f"{STRATEGY_ID}/{REVISION}/{run_id}",
        status="fail" if db_result.get("status") == "fail" else None,
        checks=checks,
        extra={
            "scope_marker": marker,
            "coverage": plan.coverage.as_dict(),
            "archive_preservation": archive_result,
            "calendar_artifact": calendar_result,
            "calendar_provenance": provenance,
            "period_outputs": period_outputs,
            "limitations": [
                *export_result.get("limitations", ()),
                "This verification does not compare against 0002 results; r02 has "
                "no approved comparator Run.",
            ],
        },
    )
    verification["failures"] = [
        check for check in verification["checks"] if check["status"] == "fail"
    ]
    return verification


def write_r02_artifacts(
    db_path: str | os.PathLike[str],
    research_dir: str | os.PathLike[str],
    *,
    run_id: str,
    plan: R02StudyPlan,
    expected_cases: int = EXPECTED_CASES,
    created_at_utc: str | None = None,
    archive_before: Mapping[str, Any] | None = None,
    calendar_preservation: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Write the five CSVs plus manifest/verification for a finished v3 DB."""

    database = Path(db_path)
    destination = Path(research_dir)
    destination.mkdir(parents=True, exist_ok=True)
    export_result = export_r02_research(database, destination)
    db_result = verify_r02_database(
        database,
        expected_cases=expected_cases,
        expected_window=(plan.requested_start, plan.requested_end),
        expected_price_basis=plan.price_basis,
        expected_share_semantics=plan.share_semantics,
    )
    manifest, verification = _build_r02_documents(
        run_id=run_id,
        plan=plan,
        db_path=database,
        research_dir=destination,
        export_result=export_result,
        db_result=db_result,
        created_at_utc=created_at_utc or native_pipeline._utc_now(),
        archive_before=archive_before,
        calendar_preservation=calendar_preservation,
        finalize=False,
        catalog_registration="pending",
    )
    return {
        "export": export_result,
        "database": db_result,
        "verification": verification,
        "manifest": manifest,
        "artifacts": {
            "database": str(database),
            "research_dir": str(destination),
            "files": sorted(PUBLISHED_ARTIFACTS),
        },
    }


# ---------------------------------------------------------------------------
# CLI (preparation only; never executes a strategy)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Inspect stock.db coverage and build the r02 20-case FULL plan. "
            "This command never executes the study or writes a Run directory."
        )
    )
    parser.add_argument("--db", default=str(DEFAULT_STOCK_DB))
    parser.add_argument(
        "--price-basis",
        default=APPROVED_PRICE_BASIS,
        help=f"approved basis is {APPROVED_PRICE_BASIS}",
    )
    parser.add_argument(
        "--share-semantics",
        default=APPROVED_SHARE_SEMANTICS,
        help=f"approved unit is {APPROVED_SHARE_SEMANTICS}",
    )
    parser.add_argument(
        "--calendar",
        default=None,
        help=(
            "declared/approved independent XNYS calendar artifact; required "
            "for the official (non-fixture) preparation"
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    plan = prepare_r02_study(
        db_path=args.db,
        price_basis=args.price_basis,
        share_semantics=args.share_semantics,
        calendar_path=args.calendar,
    )
    print(json.dumps(plan_summary(plan), indent=2, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
