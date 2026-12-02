"""Execution preparation for the Gold Trend Research r02 FULL study.

The approved r02 design is a 15-case, single-asset study: five US-listed ETFs
(SPY, GLD, MCHI, INDA, EWJ) x three strategies (Buy & Hold, the r01 Trend 2.5
carry-over and the new three-line-break pyramid).  The shared FrameWork
contract is the official FULL baseline ``gold_trend_research/r01/20261201-0002``:
schema version 3 (zero views), the 7 published research artifacts and the
existing read-only staging/verification discipline.

This module deliberately separates three concerns:

``inspect_stock_coverage`` / ``prepare_r02_study``
    Read ``stock.db`` through a read-only URI, report per-asset coverage and
    fail closed on every unresolved input/policy decision.  Preparation never
    creates a Run directory and never executes a strategy.
``execute_r02_run``
    The library-only execution path for an explicitly ready plan.  It imports
    the r02 strategy adapter lazily and is not reachable from the CLI.  A
    production plan reads the approved 2013-01-01..2026-11-06 window from
    ``stock.db`` on the approved adjusted-close basis with integer research
    units; every data/policy blocker must be cleared and execution needs a
    separate approval.
``export_r02_research`` / ``write_r02_artifacts``
    Deterministic schema-v3 Research Output generation (manifest,
    verification, summary, comparison, annual, regime,
    underperformance_periods).  It reads only the canonical physical tables
    and reuses the shared :mod:`backtest_lab.full_archive.periods` engine.

No existing Run archive, staging directory or r01 source is modified.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import shutil
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import numpy as np
import pandas as pd

from backtest_lab.analysis import average_monthly_turnover, raw_ffn_stats, stat_value
from backtest_lab.full_archive import market
from backtest_lab.full_archive import native as native_module
from backtest_lab.full_archive import native_pipeline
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
STRATEGY_TOKENS = ("BH", "TREND25", "PYRAMID")
CASE_KINDS = {"BH": "BH", "TREND25": "TREND25", "PYRAMID": "PYRAMID"}
CASE_LABELS = {
    "BH": "Buy & Hold",
    "TREND25": "Trend 2.5",
    "PYRAMID": "3LB Pyramiding",
}
EXPECTED_CASES = len(ASSET_SYMBOLS) * len(STRATEGY_TOKENS)

DEFAULT_PYRAMID_PARAMS = {
    "order_ratio": 0.10,
    "entry_multiplier": 1.0,
    "buy_multiplier": 1.2,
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

SUMMARY_HEADER = (
    "case_id",
    "asset_id",
    "strategy_label",
    "case_kind",
    "start_date",
    "end_date",
    "total_return",
    "cagr",
    "max_drawdown",
    "sharpe",
    "volatility",
    "calmar",
    "avg_actual_exposure",
    "turnover",
    "cost_total",
    "asset_symbol",
)
COMPARISON_HEADER = (
    "comparison_id",
    "left_case_id",
    "right_case_id",
    "benchmark_type",
    "is_ex_post",
    "cagr_left",
    "cagr_right",
    "cagr_diff",
    "max_drawdown_left",
    "max_drawdown_right",
    "max_drawdown_diff",
    "sharpe_left",
    "sharpe_right",
    "sharpe_diff",
    "avg_exposure_left",
    "avg_exposure_right",
    "avg_exposure_diff",
    "asset_symbol",
    "comparison",
    "left_kind",
    "right_kind",
)
ANNUAL_HEADER = (
    "case_id",
    "year",
    "start_date",
    "end_date",
    "return",
    "max_drawdown",
    "sharpe",
    "avg_exposure",
    "n_observations",
    "is_partial",
)

_TRADING_DAYS = 252.0
_DAYS_PER_YEAR = 365.25
_NUMERIC_TOLERANCE = 1e-6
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
    """Return the deterministic 15-case universe in execution order."""

    cases: list[R02CaseSpec] = []
    for asset_index, symbol in enumerate(ASSET_SYMBOLS):
        benchmark_id = f"{symbol}__BH"
        for token_index, token in enumerate(STRATEGY_TOKENS):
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
                    case_index=asset_index * len(STRATEGY_TOKENS) + token_index + 1,
                    benchmark_case_id=None if token == "BH" else benchmark_id,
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
            "r02 is a new 15-case study over a different 2012-2026 stock.db "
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
    registered method replay.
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
    """Registered ``line_break_3`` metadata plus its computed signal frame."""

    from backtest_lab.strategies.gold_trend_research import indicator_methods

    methods = indicator_methods.compute_asset_methods(asset_id, closes)
    metadata = methods.series_metadata(
        indicator_methods.INDICATOR_LINE_BREAK,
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
    return metadata, methods.frame(indicator_methods.INDICATOR_LINE_BREAK)


DEFAULT_CATALOG_PATH = native_pipeline.REPO_ROOT / "data" / "catalog.sqlite"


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


def register_r02_catalog(
    *,
    run_id: str,
    db_path: str | os.PathLike[str],
    research_dir: str | os.PathLike[str],
    run_dir: str | os.PathLike[str],
    archive_path: str | os.PathLike[str],
    catalog_path: str | os.PathLike[str],
    finished_at_utc: str,
) -> dict[str, Any]:
    """Register an archived schema-v3 Run with the standard Catalog registrar.

    The archive, its manifest and its verification must already be final and
    hashed.  A registration failure is raised so the caller marks the archive
    blocked instead of falsely claiming completion.
    """

    from backtest_lab.full_archive import catalog as catalog_module

    database = Path(db_path)
    connection = _open_readonly(database)
    connection.row_factory = sqlite3.Row
    try:
        case_rows = [
            {key: row[key] for key in row.keys()}
            for row in connection.execute("SELECT * FROM cases ORDER BY case_id")
        ]
        asset_rows = [
            {key: row[key] for key in row.keys()}
            for row in connection.execute(
                "SELECT c.case_id, c.case_pk, a.asset_key, a.symbol, a.market, "
                "ca.role "
                "FROM case_assets ca JOIN cases c ON c.case_pk=ca.case_pk "
                "JOIN assets a ON a.asset_pk=ca.asset_pk "
                "ORDER BY c.case_id, ca.role, a.symbol"
            )
        ]
        input_fingerprint = str(_run_metadata_value(connection, "input_fingerprint"))
        code_sha = str(_run_metadata_value(connection, "code_sha") or "")
        initial_settings = _run_metadata_value(connection, "initial_settings")
        execution_kind = str(
            _run_metadata_value(connection, "execution_kind") or ""
        )
    finally:
        connection.close()
    if not case_rows:
        raise R02PipelineError("cannot register a Run without cases")
    if not isinstance(initial_settings, Mapping):
        raise R02PipelineError("run_metadata.initial_settings must be an object")

    research = Path(research_dir)
    manifest_path = research / "manifest.json"
    manifest = native_pipeline._read_json(manifest_path, label="run manifest")
    execution = manifest.get("execution")
    if not isinstance(execution, Mapping):
        raise R02PipelineError("run manifest execution block is missing")
    scope_marker = manifest.get("scope_marker")
    if not isinstance(scope_marker, Mapping):
        raise R02PipelineError("run manifest scope_marker is missing")
    baseline_key = str(
        (manifest.get("baseline_reuse") or {}).get("framework_run_key") or ""
    )
    run_key = f"{STRATEGY_ID}/{REVISION}/{run_id}"
    artifacts: list[Any] = [
        catalog_module.ArtifactRecord(
            run_key=run_key,
            artifact_path="research.sqlite",
            kind="run_database",
            bytes=database.stat().st_size,
            sha256=native_pipeline._sha256_file(database),
        )
    ]
    for path in sorted(research.iterdir()):
        if not path.is_file():
            continue
        artifacts.append(
            catalog_module.ArtifactRecord(
                run_key=run_key,
                artifact_path=f"research/{path.name}",
                kind=path.stem,
                bytes=path.stat().st_size,
                sha256=native_pipeline._sha256_file(path),
            )
        )
    calendar_copy = Path(run_dir) / "source_snapshot" / "calendar"
    if calendar_copy.is_dir():
        for path in sorted(calendar_copy.iterdir()):
            if not path.is_file():
                continue
            artifacts.append(
                catalog_module.ArtifactRecord(
                    run_key=run_key,
                    artifact_path=(
                        "source_snapshot/calendar/" + path.name
                    ),
                    kind="calendar_artifact",
                    bytes=path.stat().st_size,
                    sha256=native_pipeline._sha256_file(path),
                )
            )

    manifest_hash = native_pipeline._sha256_file(manifest_path)
    settings = dict(initial_settings)
    settings["scope_marker"] = dict(scope_marker)
    if baseline_key:
        settings["framework_baseline_run_key"] = baseline_key

    registration = catalog_module.CatalogRegistration(
        strategy=catalog_module.StrategyRecord(
            strategy_id=STRATEGY_ID,
            name=STRATEGY_ID,
            description=None,
        ),
        revision=catalog_module.RevisionRecord(
            strategy_id=STRATEGY_ID,
            revision=REVISION,
            spec_path="doc/strategies/20261202-gold-trend-research-r02.md",
            purpose="user-approved 15-case FULL r02 study",
        ),
        run=catalog_module.RunRecord(
            run_key=run_key,
            strategy_id=STRATEGY_ID,
            revision=REVISION,
            run_id=run_id,
            profile=PROFILE,
            status="completed",
            execution_kind=execution_kind,
            registration_kind="native",
            purpose="user-approved 15-case FULL r02 study",
            parent_run_key=None,
            started_at=_marker_started_at(run_dir),
            finished_at=finished_at_utc,
            start_date=str(execution.get("requested_start") or "") or None,
            end_date=str(execution.get("requested_end") or "") or None,
            git_sha=code_sha or None,
            input_hash=input_fingerprint,
            schema_version=SCHEMA_VERSION,
            archive_path=str(Path(archive_path).resolve()),
            manifest_hash=manifest_hash,
            settings_json=settings,
        ),
        cases=tuple(
            catalog_module.CaseRecord(
                case_id=str(row["case_id"]),
                case_pk=int(row["case_pk"]),
                label=str(row["label"]),
                kind=row["kind"],
                parameters_json=row["parameters_json"],
                start_date=row["start_date"],
                end_date=row["end_date"],
                currency=row["currency"],
                metric_basis=row["metric_basis"],
                initial_cash=row["initial_cash"],
                total_return=row["total_return"],
                cagr=row["cagr"],
                max_drawdown=row["max_drawdown"],
                sharpe=row["sharpe"],
                volatility=row["volatility"],
                calmar=row["calmar"],
                avg_exposure=row["avg_exposure"],
                turnover=row["turnover"],
                cost_total=row["cost_total"],
                metrics_json=row["metrics_json"],
            )
            for row in case_rows
        ),
        case_assets=tuple(
            catalog_module.CaseAssetRecord(
                run_key=run_key,
                case_id=str(row["case_id"]),
                case_pk=int(row["case_pk"]),
                asset_key=str(row["asset_key"]),
                symbol=str(row["symbol"]),
                market=row["market"],
                role=str(row["role"]),
            )
            for row in asset_rows
        ),
        artifacts=tuple(artifacts),
    )
    result = catalog_module.register_run(
        catalog_path,
        registration,
        verify_artifacts_root=run_dir,
    )
    # The registration transaction already verified the inserted rows and the
    # archived artifact bytes/sha256 before COMMIT.  A later readback is
    # evidence only: a readback error must never turn a committed Run into a
    # false blocked archive.
    try:
        verified = verify_catalog_registration(
            catalog_path,
            run_key=run_key,
            expected_cases=len(case_rows),
            expected_artifacts=len(artifacts),
            manifest_path=manifest_path,
        )
        readback = {**verified, "readback": "verified"}
    except Exception as exc:  # noqa: BLE001 - post-commit evidence only
        readback = {
            "status": "readback_warning",
            "readback": "warning",
            "error": f"{type(exc).__name__}: {exc}"[:700],
        }
    return {
        "status": "registered",
        "schema_version": 2,
        "run_key": run_key,
        "run_id": run_id,
        "run_pk": int(result.run_pk),
        "created": bool(result.created),
        "noop": bool(result.noop),
        "cases": len(case_rows),
        "artifacts": len(artifacts),
        "registered_at_utc": finished_at_utc,
        "verified": readback,
    }


def _write_catalog_evidence(
    run_dir: str | os.PathLike[str], registration: Mapping[str, Any]
) -> Path:
    path = Path(run_dir) / "catalog-registration.json"
    native_pipeline._atomic_write_json(path, dict(registration))
    return path


def _write_catalog_failure(
    run_dir: str | os.PathLike[str], error: BaseException
) -> Path:
    path = Path(run_dir) / "catalog-registration.json"
    native_pipeline._atomic_write_json(
        path,
        {
            "status": "failed",
            "error": f"{type(error).__name__}: {error}"[:700],
            "archive": str(Path(run_dir).resolve()),
            "recovery": {
                "function": (
                    "backtest_lab.full_archive.r02_pipeline."
                    "recover_catalog_registration"
                ),
                "stable_manifest": "catalog-manifest.json",
                "instruction": (
                    "restore catalog-manifest.json over research/manifest.json, "
                    "then re-register with the standard Catalog registrar"
                ),
            },
            "recorded_at_utc": native_pipeline._utc_now(),
        },
    )
    return path


def _mark_archive_catalog_failed(
    run_dir: str | os.PathLike[str],
    manifest: Mapping[str, Any],
    error: BaseException,
) -> None:
    """Mark an archived Run blocked when its Catalog registration failed."""

    target = Path(run_dir)
    blocked = dict(manifest)
    blocked.update(
        {
            "status": "blocked",
            "archived": False,
            "published": False,
            "official": False,
            "integration": {
                **dict(manifest.get("integration") or {}),
                "catalog_registration": "failed",
                "error": f"{type(error).__name__}: {error}"[:700],
            },
        }
    )
    manifest_path = target / "research" / "manifest.json"
    native_pipeline._atomic_write_json(manifest_path, blocked)
    _write_catalog_failure(target, error)
    marker = native_pipeline._read_marker(target) or {}
    marker.update(
        {
            "status": "failed",
            "archived": False,
            "catalog": {
                "status": "failed",
                "error": f"{type(error).__name__}: {error}"[:700],
            },
            "integration": {
                **(dict(marker.get("integration") or {})),
                "catalog_registration": "failed",
                "error": f"{type(error).__name__}: {error}"[:700],
            },
            "manifest": {
                "path": "research/manifest.json",
                "sha256": native_pipeline._sha256_file(manifest_path),
            },
        }
    )
    native_pipeline._write_marker(target, marker)


def _catalog_run_exists(
    catalog_path: str | os.PathLike[str], run_key: str
) -> bool:
    connection = sqlite3.connect(
        Path(catalog_path).resolve().as_uri() + "?mode=ro", uri=True
    )
    connection.execute("PRAGMA query_only=ON")
    try:
        return (
            connection.execute(
                "SELECT 1 FROM runs WHERE run_key=?", (run_key,)
            ).fetchone()
            is not None
        )
    finally:
        connection.close()


def recover_catalog_registration(
    run_dir: str | os.PathLike[str],
    catalog_path: str | os.PathLike[str] | None = None,
    *,
    finished_at_utc: str | None = None,
) -> dict[str, Any]:
    """Recover an archived Run whose Catalog registration failed.

    Restores the stable completed manifest snapshot, re-verifies the archive,
    registers it with the standard schema-2 registrar and records the result.
    A repeated call is a verified no-op for the same registration.
    """

    final = Path(run_dir).resolve()
    run_id = final.name
    research = final / "research"
    database = final / "research.sqlite"
    manifest_path = research / "manifest.json"
    stable_manifest = final / "catalog-manifest.json"
    if not database.is_file() or not manifest_path.is_file():
        raise R02PipelineError(
            f"archive is incomplete and cannot be recovered: {final}"
        )
    current = native_pipeline._read_json(manifest_path, label="archive manifest")
    integration = current.get("integration") or {}
    if (
        str(current.get("status")) == "blocked"
        and str(integration.get("catalog_registration")) == "failed"
    ):
        if not stable_manifest.is_file():
            raise R02PipelineError(
                "recovery needs the stable catalog-manifest.json snapshot"
            )
        shutil.copyfile(stable_manifest, manifest_path)
        current = native_pipeline._read_json(
            manifest_path, label="restored manifest"
        )
        integration = current.get("integration") or {}
    if (
        str(current.get("status")) != "completed"
        or str(integration.get("catalog_registration")) != "required"
    ):
        raise R02PipelineError(
            "archive is not a recoverable completed Run with a required "
            f"Catalog registration (status={current.get('status')!r}, "
            f"catalog={integration.get('catalog_registration')!r})"
        )
    connection = _open_readonly(database)
    try:
        case_count = int(
            connection.execute("SELECT COUNT(*) FROM cases").fetchone()[0]
        )
    finally:
        connection.close()
    verification = verify_r02_database(database, expected_cases=case_count)
    if verification["status"] != "pass":
        raise R02PipelineError(
            "archive verification did not pass; Catalog recovery is refused"
        )
    effective_catalog = (
        Path(catalog_path).resolve()
        if catalog_path is not None
        else DEFAULT_CATALOG_PATH.resolve()
    )
    run_key = f"{STRATEGY_ID}/{REVISION}/{run_id}"
    if _catalog_run_exists(effective_catalog, run_key):
        verified = verify_catalog_registration(
            effective_catalog,
            run_key=run_key,
            expected_cases=case_count,
            expected_artifacts=None,
            manifest_path=manifest_path,
        )
        registration = {
            "status": "registered",
            "schema_version": 2,
            "run_key": run_key,
            "run_id": run_id,
            "run_pk": verified["run_pk"],
            "created": False,
            "noop": True,
            "cases": verified["cases"],
            "artifacts": verified["artifacts"],
            "registered_at_utc": native_pipeline._utc_now(),
            "verified": verified,
        }
    else:
        registration = register_r02_catalog(
            run_id=run_id,
            db_path=database,
            research_dir=research,
            run_dir=final,
            archive_path=final,
            catalog_path=effective_catalog,
            finished_at_utc=finished_at_utc or native_pipeline._utc_now(),
        )
    _write_catalog_evidence(final, registration)
    marker = native_pipeline._read_marker(final) or {}
    marker.update(
        {
            "status": "completed",
            "archived": True,
            "catalog": registration,
            "integration": {
                **(dict(marker.get("integration") or {})),
                "catalog_registration": "registered",
                "catalog": registration,
            },
            "manifest": {
                "path": "research/manifest.json",
                "sha256": native_pipeline._sha256_file(manifest_path),
            },
        }
    )
    native_pipeline._write_marker(final, marker)
    return registration


def _marker_started_at(run_dir: str | os.PathLike[str]) -> str:
    marker = native_pipeline._read_marker(Path(run_dir)) or {}
    return str(marker.get("created_at_utc") or "")


def verify_catalog_registration(
    catalog_path: str | os.PathLike[str],
    *,
    run_key: str,
    expected_cases: int,
    expected_artifacts: int | None,
    manifest_path: str | os.PathLike[str],
) -> dict[str, Any]:
    """Read the registered row back from the Catalog and verify its shape."""

    connection = sqlite3.connect(
        Path(catalog_path).resolve().as_uri() + "?mode=ro", uri=True
    )
    connection.execute("PRAGMA query_only=ON")
    try:
        run = connection.execute(
            "SELECT run_pk,status,profile,schema_version,archive_path "
            "FROM runs WHERE run_key=?",
            (run_key,),
        ).fetchone()
        if run is None:
            raise R02PipelineError(
                f"catalog registration is missing for {run_key}"
            )
        case_count = int(
            connection.execute(
                "SELECT COUNT(*) FROM cases WHERE run_pk=?", (int(run[0]),)
            ).fetchone()[0]
        )
        artifact_count = int(
            connection.execute(
                "SELECT COUNT(*) FROM artifacts WHERE run_pk=?", (int(run[0]),)
            ).fetchone()[0]
        )
        manifest_artifact = connection.execute(
            "SELECT sha256 FROM artifacts WHERE run_pk=? "
            "AND artifact_path='research/manifest.json'",
            (int(run[0]),),
        ).fetchone()
        manifest_column = connection.execute(
            "SELECT manifest_hash FROM runs WHERE run_pk=?", (int(run[0]),)
        ).fetchone()
        result = {
            "run_pk": int(run[0]),
            "status": str(run[1]),
            "profile": str(run[2]),
            "schema_version": int(run[3]),
            "archive_path": None if run[4] is None else str(run[4]),
            "cases": case_count,
            "artifacts": artifact_count,
            "manifest_hash": (
                None if manifest_column is None else manifest_column[0]
            ),
            "manifest_artifact_sha256": (
                None if manifest_artifact is None else manifest_artifact[0]
            ),
        }
    finally:
        connection.close()
    failures: list[str] = []
    if result["status"] != "completed":
        failures.append("catalog status is not completed")
    if result["profile"] != PROFILE:
        failures.append("catalog profile mismatch")
    if result["schema_version"] != SCHEMA_VERSION:
        failures.append("catalog schema_version mismatch")
    if result["cases"] != expected_cases:
        failures.append("catalog case count mismatch")
    if (
        expected_artifacts is not None
        and result["artifacts"] != expected_artifacts
    ):
        failures.append("catalog artifact count mismatch")
    actual_manifest_sha = native_pipeline._sha256_file(Path(manifest_path))
    if result["manifest_hash"] != actual_manifest_sha:
        failures.append("catalog runs.manifest_hash differs from the archive")
    if result["manifest_artifact_sha256"] != actual_manifest_sha:
        failures.append("catalog manifest artifact hash differs from the archive")
    if failures:
        raise R02PipelineError(
            "catalog registration verification failed: " + "; ".join(failures)
        )
    return result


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
    """Build the 15-case plan and fail closed on any open data/policy issue.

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
        "trend25": dict(TREND25_PARAMS),
        "framework_baseline_run_key": plan.baseline_run_key,
    }


def _metric_definition() -> dict[str, Any]:
    definition = native_pipeline._metric_definition()
    definition["series"] = "Runtime performance index (initial_performance=100)"
    return definition


def _source_hashes() -> dict[str, Any]:
    paths = [
        Path(__file__).resolve(),
        Path(native_pipeline.__file__).resolve(),
        Path(market.__file__).resolve(),
        Path(build_period_analysis.__code__.co_filename).resolve(),
    ]
    r02_path = (
        Path(__file__).resolve().parents[1]
        / "strategies"
        / "gold_trend_research"
        / "r02.py"
    )
    line_break_path = (
        Path(__file__).resolve().parents[1]
        / "strategies"
        / "multi_asset_weekly_sma"
        / "line_break.py"
    )
    indicator_methods_path = (
        Path(__file__).resolve().parents[1]
        / "strategies"
        / "gold_trend_research"
        / "indicator_methods.py"
    )
    result: dict[str, Any] = {}
    for path in paths:
        result[path.name] = native_pipeline._sha256_file(path)
    if r02_path.is_file():
        result["r02.py"] = native_pipeline._sha256_file(r02_path)
    else:
        result["r02.py"] = "missing"
    if line_break_path.is_file():
        result["line_break.py"] = native_pipeline._sha256_file(line_break_path)
    else:
        result["line_break.py"] = "missing"
    if indicator_methods_path.is_file():
        result["indicator_methods.py"] = native_pipeline._sha256_file(
            indicator_methods_path
        )
    else:
        result["indicator_methods.py"] = "missing"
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
        "execution_kind": "native_r02_15_case_stockdb",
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
            "r02 CASE_LABELS must cover exactly BH/TREND25/PYRAMID"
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


def _marker_payload(
    *,
    plan: R02StudyPlan,
    run_id: str,
    fingerprint: str,
    run_key: str,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "builder": BUILDER,
        "builder_version": BUILDER_VERSION,
        "job_id": f"backtest-lab-{STRATEGY_ID}-{REVISION}",
        "run_id": run_id,
        "run_key": run_key,
        "fingerprint": fingerprint,
        "status": "building",
        "created_at_utc": native_pipeline._utc_now(),
        "source_db": plan.source_db,
        "baseline_run_key": plan.baseline_run_key,
        "scope": approved_scope_marker(plan),
        "archive_preservation": {
            "checked_archive": plan.baseline_run_dir,
            "status": "pending",
        },
        "published": False,
        "official": False,
        "archived": False,
        "publication": {"status": "withheld", "pages": False, "deploy": False},
        "integration": {
            "catalog_registration": "pending",
            "report_preview": "not_run",
            "official_promotion": "withheld",
        },
    }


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
    """Execute the 15-case study into a new v3 staging Run.

    The function is intentionally not exposed by the CLI.  It refuses to start
    unless every coverage and policy blocker is cleared and a separate
    execution approval is supplied.  A production plan must additionally match
    the approved 2013-01-01..2026-11-06 adjusted/integer 15-case scope.
    ``finalize`` registers the verified Run with the standard schema-v2
    Catalog registrar, then performs the local atomic rename.  Registration
    failure leaves the Run blocked in staging; it is never marked completed.
    Publication/promotion stay withheld.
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

    default_root = (
        native_pipeline.REPO_ROOT / "runs" / STRATEGY_ID / REVISION
    )
    root = Path(run_root or default_root).resolve()
    run_id = native_pipeline.allocate_run_id(
        requested=requested_run_id, run_root=root
    )
    final_dir = root / run_id
    if final_dir.exists():
        raise R02PipelineError(f"refusing to overwrite existing run: {final_dir}")
    run_key = f"{STRATEGY_ID}/{REVISION}/{run_id}"
    catalog_file = (
        Path(catalog_path).resolve()
        if catalog_path is not None
        else DEFAULT_CATALOG_PATH.resolve()
    )
    archive_before = archive_tree_digest(plan.baseline_run_dir)

    snapshot = read_r02_market(plan)
    asset_ids = _asset_ids(plan)
    code_hashes = _source_hashes()
    fingerprint = _input_fingerprint(plan, snapshot, code_hashes)
    staging_dir, existing = native_pipeline._prepare_staging(
        root, run_id=run_id, fingerprint=fingerprint
    )
    if existing is not None:
        raise R02PipelineError(
            f"a completed staging directory already exists for {run_id}; "
            "refusing to reuse or overwrite it"
        )
    staging_dir.mkdir(parents=True, exist_ok=False)
    marker = _marker_payload(
        plan=plan, run_id=run_id, fingerprint=fingerprint, run_key=run_key
    )
    native_pipeline._write_marker(staging_dir, marker)
    db_path = staging_dir / "research.sqlite"
    writer: RunWriter | None = None
    finished: list[str] = []
    calendar_preservation: dict[str, Any] | None = None
    try:
        if plan.calendar_path is not None:
            calendar_preservation = preserve_calendar_artifact(
                plan.calendar_path, staging_dir
            )
            if (
                plan.calendar_sha256 is not None
                and calendar_preservation["sha256"] != plan.calendar_sha256
            ):
                raise R02PipelineError(
                    "the calendar artifact changed after preparation"
                )
        marker["calendar_artifact"] = calendar_preservation or {
            "status": "not_applicable",
        }
        native_pipeline._write_marker(staging_dir, marker)

        series_by_symbol = _series_from_snapshot(snapshot)
        indicator_by_case: dict[str, tuple[Any, pd.DataFrame]] = {}
        for spec in plan.cases:
            if spec.token != "PYRAMID":
                continue
            close = series_by_symbol[spec.asset]
            active = close.loc[
                close.index >= pd.Timestamp(plan.requested_start)
            ]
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

        writer = RunWriter(db_path)
        metadata = _writer_metadata(
            plan=plan,
            run_id=run_id,
            fingerprint=fingerprint,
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
            "PYRAMID": dict(getattr(engine, "DEFAULT_PYRAMID_PARAMS", DEFAULT_PYRAMID_PARAMS)),
        }
        indicator_series_records: list[Any] = []
        indicator_links: dict[str, set[str]] = {}
        frame_digests: dict[str, dict[str, Any]] = {}
        decision_digests: dict[str, str] = {}
        for spec in plan.cases:
            _register_case(writer, plan, spec)
            close = series_by_symbol[spec.asset]

            def observer_factory(
                symbol: str, strategy: Any, *, case_id: str = spec.case_id
            ) -> Callable[..., None]:
                adapter = _DecisionAdapter(
                    strategy, defer_decisions=spec.token == "PYRAMID"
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
            if spec.token == "PYRAMID":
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
                        "registered line_break_3 method"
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
            if spec.token == "PYRAMID":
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
        writer.finish()
        writer = None

        artifacts = write_r02_artifacts(
            db_path,
            staging_dir / "research",
            run_id=run_id,
            plan=plan,
            expected_cases=expected_cases,
            created_at_utc=str(marker["created_at_utc"]),
            archive_before=archive_before,
            calendar_preservation=calendar_preservation,
        )
        verification_payload = artifacts["verification"]
        marker.update(
            {
                "status": "staged",
                "archive_preservation": dict(
                    verification_payload.get("archive_preservation") or {}
                ),
                "database": {
                    "path": "research.sqlite",
                    "bytes": db_path.stat().st_size,
                    "sha256": native_pipeline._sha256_file(db_path),
                },
                "manifest": {
                    "path": "research/manifest.json",
                    "sha256": native_pipeline._sha256_file(
                        staging_dir / "research" / "manifest.json"
                    ),
                },
                "verification": {
                    "path": "research/verification.json",
                    "sha256": native_pipeline._sha256_file(
                        staging_dir / "research" / "verification.json"
                    ),
                },
            }
        )
        native_pipeline._write_marker(staging_dir, marker)
        if verification_payload.get("status") != "pass":
            raise R02PipelineError("Run verification did not pass; staging is blocked")
        if finalize:
            manifest_path = staging_dir / "research" / "manifest.json"
            manifest = native_pipeline._read_json(
                manifest_path, label="staged manifest"
            )
            manifest.update(
                {
                    "status": "completed",
                    "archived": True,
                    "published": False,
                    "official": False,
                    "publication": {
                        "status": "withheld",
                        "pages": False,
                        "deploy": False,
                        "reason": (
                            "official promotion requires separate user/GPT approval"
                        ),
                    },
                    "integration": {
                        **dict(manifest.get("integration") or {}),
                        "catalog_registration": "required",
                        "registration_authority": "catalog",
                    },
                }
            )
            native_pipeline._atomic_write_json(manifest_path, manifest)
            stable_manifest = staging_dir / "catalog-manifest.json"
            shutil.copyfile(manifest_path, stable_manifest)
            marker["manifest"] = {
                "path": "research/manifest.json",
                "sha256": native_pipeline._sha256_file(manifest_path),
            }
            marker["catalog_manifest"] = {
                "path": "catalog-manifest.json",
                "sha256": native_pipeline._sha256_file(stable_manifest),
            }
            marker["integration"] = {
                "catalog_registration": "required",
                "report_preview": "not_run",
                "official_promotion": "withheld",
            }
            native_pipeline._write_marker(staging_dir, marker)
            try:
                native_pipeline._finalize_archive(
                    staging_dir, final_dir, marker
                )
            except Exception as exc:  # noqa: BLE001 - rename is required
                _mark_archive_catalog_failed(staging_dir, manifest, exc)
                raise
            try:
                registration = register_r02_catalog(
                    run_id=run_id,
                    db_path=final_dir / "research.sqlite",
                    research_dir=final_dir / "research",
                    run_dir=final_dir,
                    archive_path=final_dir,
                    catalog_path=catalog_file,
                    finished_at_utc=native_pipeline._utc_now(),
                )
            except Exception as exc:  # noqa: BLE001 - registration is required
                _mark_archive_catalog_failed(final_dir, manifest, exc)
                raise R02PipelineError(
                    "Catalog registration failed after the archive was "
                    "finalized; the Run is blocked and recoverable with "
                    "recover_catalog_registration()"
                ) from exc
            _write_catalog_evidence(final_dir, registration)
            final_marker = native_pipeline._read_marker(final_dir) or dict(
                marker
            )
            final_marker.update(
                {
                    "status": "completed",
                    "archived": True,
                    "catalog": registration,
                    "integration": {
                        **dict(final_marker.get("integration") or {}),
                        "catalog_registration": "registered",
                        "catalog": registration,
                    },
                    "manifest": {
                        "path": "research/manifest.json",
                        "sha256": native_pipeline._sha256_file(
                            final_dir / "research" / "manifest.json"
                        ),
                    },
                }
            )
            native_pipeline._write_marker(final_dir, final_marker)
            return R02RunResult(
                run_id=run_id,
                run_key=run_key,
                status="completed",
                staging_dir=str(final_dir),
                final_dir=str(final_dir),
                database=str(final_dir / "research.sqlite"),
                research_dir=str(final_dir / "research"),
                case_ids=tuple(finished),
                artifacts=artifacts["artifacts"],
                verification=verification_payload,
                archived=True,
            )
        return R02RunResult(
            run_id=run_id,
            run_key=run_key,
            status="staged",
            staging_dir=str(staging_dir),
            final_dir=None,
            database=str(db_path),
            research_dir=str(staging_dir / "research"),
            case_ids=tuple(finished),
            artifacts=artifacts["artifacts"],
            verification=verification_payload,
        )
    except Exception:
        if writer is not None:
            writer.abort()
        native_pipeline._mark_failed(staging_dir, sys.exc_info()[1])
        raise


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


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, float):
        if not math.isfinite(value):
            return ""
        return repr(value)
    if isinstance(value, (np.floating,)):
        number = float(value)
        if not math.isfinite(number):
            return ""
        return repr(number)
    if isinstance(value, (np.integer,)):
        return str(int(value))
    return str(value)


def _write_csv_atomic(
    path: Path,
    header: Sequence[str],
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    with temp.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=list(header),
            extrasaction="ignore",
            lineterminator="\n",
        )
        writer.writeheader()
        for row in rows:
            writer.writerow({name: _cell(row.get(name)) for name in header})
    os.replace(temp, path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return {
        "path": path.name,
        "columns": list(header),
        "rows": len(rows),
        "bytes": path.stat().st_size,
        "sha256": digest,
        "status": "completed",
    }


def _summary_cases(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = connection.execute(
        "SELECT c.case_pk, c.case_id, c.label, c.kind, c.start_date, c.end_date, "
        "c.total_return, c.cagr, c.max_drawdown, c.sharpe, c.volatility, "
        "c.calmar, c.avg_exposure, c.turnover, c.cost_total, c.metrics_json, "
        "(SELECT a.asset_id FROM case_assets ca JOIN assets a "
        " ON a.asset_pk=ca.asset_pk WHERE ca.case_pk=c.case_pk "
        " ORDER BY CASE ca.role WHEN 'trade' THEN 0 ELSE 1 END, a.asset_id "
        " LIMIT 1), "
        "(SELECT a.symbol FROM case_assets ca JOIN assets a "
        " ON a.asset_pk=ca.asset_pk WHERE ca.case_pk=c.case_pk "
        " ORDER BY CASE ca.role WHEN 'trade' THEN 0 ELSE 1 END, a.asset_id "
        " LIMIT 1) "
        "FROM cases c ORDER BY c.case_pk"
    ).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        metrics: dict[str, Any] = {}
        if row[15]:
            try:
                decoded = json.loads(str(row[15]))
            except json.JSONDecodeError as exc:
                raise R02ExportError("cases.metrics_json is not valid JSON") from exc
            if isinstance(decoded, Mapping):
                metrics = dict(decoded)
        record = {
            "case_pk": int(row[0]),
            "case_id": str(row[1]),
            "strategy_label": str(row[2]),
            "case_kind": str(row[3]),
            "start_date": str(row[4]),
            "end_date": str(row[5]),
            "total_return": row[6],
            "cagr": row[7],
            "max_drawdown": row[8],
            "sharpe": row[9],
            "volatility": row[10],
            "calmar": row[11],
            "avg_actual_exposure": row[12],
            "turnover": row[13],
            "cost_total": row[14],
            "asset_id": str(row[16] or ""),
            "asset_symbol": str(row[17] or ""),
            "metrics_json": metrics,
        }
        result.append(record)
    return result


def _summary_rows(cases: Sequence[Mapping[str, Any]]) -> tuple[tuple[str, ...], list[dict[str, Any]]]:
    extra: list[str] = []
    for record in cases:
        for key in sorted(record["metrics_json"]):
            if key not in SUMMARY_HEADER and key not in extra:
                extra.append(str(key))
    header = SUMMARY_HEADER + tuple(extra)
    rows: list[dict[str, Any]] = []
    for record in cases:
        row = {name: record.get(name) for name in SUMMARY_HEADER}
        row.update(
            {key: record["metrics_json"].get(key) for key in extra if key in record["metrics_json"]}
        )
        rows.append(row)
    return header, rows


def _number(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float("nan")
    return number if math.isfinite(number) else float("nan")


def _comparison_rows(
    cases: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    by_asset: dict[str, dict[str, Mapping[str, Any]]] = {}
    for record in cases:
        by_asset.setdefault(str(record["asset_symbol"]), {})[
            str(record["case_kind"]).upper()
        ] = record
    pairs = (
        ("PYRAMID", "BH"),
        ("TREND25", "BH"),
        ("PYRAMID", "TREND25"),
    )
    rows: list[dict[str, Any]] = []
    for asset in sorted(by_asset):
        roles = by_asset[asset]
        for left_kind, right_kind in pairs:
            left = roles.get(left_kind)
            right = roles.get(right_kind)
            if left is None or right is None:
                continue
            if (
                str(left["start_date"]) != str(right["start_date"])
                or str(left["end_date"]) != str(right["end_date"])
            ):
                continue
            left_cagr = _number(left["cagr"])
            right_cagr = _number(right["cagr"])
            left_mdd = _number(left["max_drawdown"])
            right_mdd = _number(right["max_drawdown"])
            left_sharpe = _number(left["sharpe"])
            right_sharpe = _number(right["sharpe"])
            left_exposure = _number(left["avg_actual_exposure"])
            right_exposure = _number(right["avg_actual_exposure"])
            rows.append(
                {
                    "comparison_id": f"{left['case_id']}::{right['case_id']}",
                    "left_case_id": str(left["case_id"]),
                    "right_case_id": str(right["case_id"]),
                    "benchmark_type": "buy_and_hold" if right_kind == "BH" else "strategy",
                    "is_ex_post": 0,
                    "cagr_left": left_cagr,
                    "cagr_right": right_cagr,
                    "cagr_diff": left_cagr - right_cagr,
                    "max_drawdown_left": left_mdd,
                    "max_drawdown_right": right_mdd,
                    "max_drawdown_diff": left_mdd - right_mdd,
                    "sharpe_left": left_sharpe,
                    "sharpe_right": right_sharpe,
                    "sharpe_diff": left_sharpe - right_sharpe,
                    "avg_exposure_left": left_exposure,
                    "avg_exposure_right": right_exposure,
                    "avg_exposure_diff": left_exposure - right_exposure,
                    "asset_symbol": asset,
                    "comparison": f"{left_kind}_vs_{right_kind}",
                    "left_kind": left_kind,
                    "right_kind": right_kind,
                }
            )
    return rows


def _annual_rows(
    connection: sqlite3.Connection,
    cases: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for record in cases:
        case_pk = int(record["case_pk"])
        states = connection.execute(
            "SELECT timestamp, nav, performance_index, actual_exposure, is_prestart "
            "FROM case_state WHERE case_pk=? ORDER BY timestamp",
            (case_pk,),
        ).fetchall()
        if not states:
            continue
        parsed = [
            (
                str(row[0]),
                float(row[1]),
                float(row[2]),
                float(row[3]),
                int(row[4]),
            )
            for row in states
        ]
        years = sorted(
            {
                int(stamp[:4])
                for stamp, _nav, _pi, _exposure, prestart in parsed
                if not prestart
                and str(record["start_date"]) <= stamp <= str(record["end_date"])
            }
        )
        for year in years:
            year_start = f"{year:04d}-01-01"
            window = [
                item
                for item in parsed
                if not item[4]
                and year_start <= item[0] <= f"{year}-12-31"
                and str(record["start_date"]) <= item[0] <= str(record["end_date"])
            ]
            if not window:
                continue
            prior = [item for item in parsed if item[0] < year_start]
            first_year = year == years[0]
            if first_year and parsed and parsed[0][4]:
                # The prestart reference row is always the first-year anchor,
                # even when its timestamp falls inside the calendar year
                # (e.g. 2013-01-01 with the first active session on 01-02).
                anchor = parsed[0]
            elif prior:
                anchor = prior[-1]
            else:
                anchor = window[0]
            path = np.array([anchor[2], *[item[2] for item in window]], dtype=float)
            running_max = np.maximum.accumulate(path)
            drawdown = path / running_max - 1.0
            daily = path[1:] / path[:-1] - 1.0
            daily = daily[np.isfinite(daily)]
            sharpe = (
                float(np.mean(daily) / np.std(daily, ddof=1) * np.sqrt(_TRADING_DAYS))
                if len(daily) >= 2 and np.std(daily, ddof=1) > 0
                else float("nan")
            )
            exposures = [item[3] for item in window if not item[4]]
            tolerance = pd.Timedelta(days=7)
            is_partial = (
                pd.Timestamp(year=year, month=1, day=1)
                < pd.Timestamp(window[0][0]) - tolerance
                or pd.Timestamp(year=year, month=12, day=31)
                > pd.Timestamp(window[-1][0]) + tolerance
            )
            rows.append(
                {
                    "case_id": str(record["case_id"]),
                    "year": int(year),
                    "start_date": window[0][0],
                    "end_date": window[-1][0],
                    "return": float(path[-1] / path[0] - 1.0),
                    "max_drawdown": float(np.min(drawdown)),
                    "sharpe": sharpe,
                    "avg_exposure": (
                        float(np.mean(exposures)) if exposures else float("nan")
                    ),
                    "n_observations": len(window),
                    "is_partial": 1 if is_partial else 0,
                }
            )
    rows.sort(key=lambda item: (item["case_id"], item["year"]))
    return rows


def export_r02_research(
    db_path: str | os.PathLike[str],
    research_dir: str | os.PathLike[str],
) -> dict[str, Any]:
    """Write summary/comparison/annual plus the shared period outputs."""

    database = Path(db_path)
    destination = Path(research_dir)
    destination.mkdir(parents=True, exist_ok=True)
    connection = _open_readonly(database)
    try:
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if version != SCHEMA_VERSION:
            raise R02ExportError(
                f"Run user_version is {version}, expected {SCHEMA_VERSION}"
            )
        cases = _summary_cases(connection)
        if not cases:
            raise R02ExportError("Run contains no cases")
        summary_header, summary_rows = _summary_rows(cases)
        comparison_rows = _comparison_rows(cases)
        annual_rows = _annual_rows(connection, cases)
    finally:
        connection.close()

    artifacts: dict[str, Any] = {}
    artifacts["summary.csv"] = _write_csv_atomic(
        destination / "summary.csv", summary_header, summary_rows
    )
    artifacts["comparison.csv"] = _write_csv_atomic(
        destination / "comparison.csv", COMPARISON_HEADER, comparison_rows
    )
    artifacts["annual.csv"] = _write_csv_atomic(
        destination / "annual.csv", ANNUAL_HEADER, annual_rows
    )

    periods_result = build_period_analysis(
        database, destination, write_relative_paths=False
    )
    if "relative_paths.csv" in (periods_result.get("artifacts") or {}):
        raise R02ExportError("period analysis unexpectedly persisted relative_paths.csv")
    for name, payload in (periods_result.get("artifacts") or {}).items():
        if name not in {"regime.csv", "underperformance_periods.csv"}:
            continue
        artifacts[name] = payload

    status = "completed"
    if periods_result.get("status") != "completed":
        status = "partial"
    missing = [name for name in PUBLISHED_CSVS if name not in artifacts]
    if missing:
        raise R02ExportError(f"missing required Research Outputs: {missing}")
    return {
        "db_path": str(database),
        "research_dir": str(destination),
        "status": status,
        "artifacts": artifacts,
        "limitations": list(periods_result.get("limitations", ())),
        "cases": len(cases),
    }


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


def verify_r02_database(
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
        integrity = connection.execute("PRAGMA integrity_check").fetchone()
        checks.append(
            _check(
                "db:integrity_check",
                integrity is not None and integrity[0] == "ok",
                "ok",
                None if integrity is None else integrity[0],
                "SQLite integrity_check",
            )
        )
        fk_rows = connection.execute("PRAGMA foreign_key_check").fetchall()
        checks.append(
            _check(
                "db:foreign_key_check",
                not fk_rows,
                0,
                len(fk_rows),
                "PRAGMA foreign_key_check",
            )
        )
        views = int(
            connection.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='view'"
            ).fetchone()[0]
        )
        checks.append(
            _check("db:zero_views", views == 0, 0, views, "schema has no views")
        )
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        checks.append(
            _check(
                "db:user_version",
                version == SCHEMA_VERSION,
                SCHEMA_VERSION,
                version,
                "PRAGMA user_version",
            )
        )
        case_count = int(connection.execute("SELECT COUNT(*) FROM cases").fetchone()[0])
        checks.append(
            _check(
                "run:case_count",
                case_count == expected_cases,
                expected_cases,
                case_count,
                "one row per planned Case",
            )
        )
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
        pyramid_expected = max(1, expected_cases // len(STRATEGY_TOKENS))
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
            pyramid_ids = sorted(
                str(row[0])
                for row in connection.execute(
                    "SELECT case_id FROM cases WHERE kind='PYRAMID'"
                )
            )
            if len(pyramid_ids) != pyramid_expected:
                indicator_failures.append(
                    {
                        "problem": "pyramid case count",
                        "expected": pyramid_expected,
                        "actual": len(pyramid_ids),
                    }
                )
            if len(indicator_rows) != pyramid_expected:
                indicator_failures.append(
                    {
                        "problem": "indicator series count",
                        "expected": pyramid_expected,
                        "actual": len(indicator_rows),
                    }
                )
            linked_cases = sorted(
                case_id
                for row in indicator_rows
                for case_id in row["case_ids"]
            )
            if linked_cases != pyramid_ids:
                indicator_failures.append(
                    {
                        "problem": "case link mismatch",
                        "expected": pyramid_ids,
                        "actual": linked_cases,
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
                and len(indicator_rows) == pyramid_expected
                and len(replay_evidence) == len(indicator_rows),
                {
                    "series": pyramid_expected,
                    "links": pyramid_expected,
                    "method": "line_break_3",
                    "compare": "actual execution signals vs replay "
                    "(dates, values, direction, confirmed blocks)",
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
        prestart = connection.execute(
            "SELECT case_pk, SUM(is_prestart) FROM case_state GROUP BY case_pk"
        ).fetchall()
        prestart_bad = [
            int(row[0]) for row in prestart if int(row[1] or 0) != 1
        ]
        checks.append(
            _check(
                "run:prestart_per_case",
                not prestart_bad and len(prestart) == case_count,
                "1 prestart per Case",
                {"cases": len(prestart), "bad": prestart_bad[:5]},
                "unique partial index and grouped count",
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
        zero_holdings = int(
            connection.execute(
                "SELECT COUNT(*) FROM asset_holdings WHERE quantity=0"
            ).fetchone()[0]
        )
        checks.append(
            _check(
                "opt06:sparse_holdings",
                zero_holdings == 0,
                0,
                zero_holdings,
                "asset_holdings stores non-zero quantities only",
            )
        )
        accounting = connection.execute(
            "SELECT COUNT(*) FROM case_state s "
            "LEFT JOIN (SELECT case_pk, timestamp, SUM(market_value) AS mv "
            " FROM asset_holdings GROUP BY case_pk, timestamp) h "
            " ON h.case_pk=s.case_pk AND h.timestamp=s.timestamp "
            "WHERE ABS(s.nav - (s.cash + COALESCE(h.mv, 0))) > ?",
            (_NUMERIC_TOLERANCE,),
        ).fetchone()[0]
        checks.append(
            _check(
                "accounting:nav_cash_holdings",
                int(accounting) == 0,
                0,
                int(accounting),
                "nav = cash + sum(market_value) per stored Case/timestamp",
            )
        )
        exposure = connection.execute(
            "SELECT COUNT(*) FROM case_state s "
            "LEFT JOIN (SELECT h.case_pk, h.timestamp, "
            " SUM(h.market_value) / NULLIF(s2.nav, 0) AS exposure "
            " FROM asset_holdings h JOIN case_state s2 "
            " ON s2.case_pk=h.case_pk AND s2.timestamp=h.timestamp "
            " GROUP BY h.case_pk, h.timestamp) x "
            " ON x.case_pk=s.case_pk AND x.timestamp=s.timestamp "
            "WHERE ABS(s.actual_exposure - COALESCE(x.exposure, 0)) > ?",
            (_NUMERIC_TOLERANCE,),
        ).fetchone()[0]
        checks.append(
            _check(
                "accounting:aggregate_exposure",
                int(exposure) == 0,
                0,
                int(exposure),
                "actual_exposure = sum(market_value)/nav per stored Case/timestamp",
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

    failures = [check for check in checks if check["status"] != "pass"]
    return {
        "status": "pass" if not failures else "fail",
        "checks": checks,
        "failures": failures,
        "expected_cases": expected_cases,
    }


def _artifact_entry(path: Path, *, kind: str, rows: int | None = None) -> dict[str, Any]:
    return {
        "kind": kind,
        "path": path.name,
        "bytes": path.stat().st_size,
        "sha256": native_pipeline._sha256_file(path),
        "rows": rows,
    }


def _manifest_payload(
    *,
    run_id: str,
    plan: R02StudyPlan,
    db_path: Path,
    research_dir: Path,
    created_at_utc: str,
    verification_path: Path,
    export_artifacts: Mapping[str, Any],
    export_limitations: Sequence[str],
    archive_preservation: Mapping[str, Any] | None = None,
    calendar_preservation: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    database_artifact = _artifact_entry(db_path, kind="run_database")
    csv_artifacts = []
    period_outputs: dict[str, Any] = {}
    for name in PUBLISHED_CSVS:
        path = research_dir / name
        if not path.is_file():
            raise R02ExportError(f"missing Research Output: {path}")
        metadata = dict(export_artifacts.get(name) or {})
        entry = _artifact_entry(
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
    verification_artifact = _artifact_entry(
        verification_path, kind="verification_document"
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "contract_version": CONTRACT_VERSION,
        "run_id": run_id,
        "run_key": f"{STRATEGY_ID}/{REVISION}/{run_id}",
        "strategy_id": STRATEGY_ID,
        "revision": REVISION,
        "profile": PROFILE,
        "status": "staged",
        "archived": False,
        "published": False,
        "official": False,
        "integration": {
            "catalog_registration": "pending",
            "report_preview": "not_run",
            "official_promotion": "withheld",
        },
        "builder": BUILDER,
        "builder_version": BUILDER_VERSION,
        "created_at_utc": created_at_utc,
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
        "artifacts": [database_artifact, *csv_artifacts, verification_artifact],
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
    failures = [check for check in checks if check["status"] != "pass"]
    return {
        "run_id": run_id,
        "contract_version": CONTRACT_VERSION,
        "scope_marker": marker,
        "status": "pass" if not failures else "fail",
        "checks": checks,
        "failures": failures,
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
    }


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
    verification = _verification_payload(
        run_id=run_id,
        plan=plan,
        db_result=db_result,
        export_result=export_result,
        research_dir=destination,
        archive_before=archive_before,
        calendar_preservation=calendar_preservation,
    )
    verification_path = destination / "verification.json"
    native_pipeline._atomic_write_json(verification_path, verification)
    manifest = _manifest_payload(
        run_id=run_id,
        plan=plan,
        db_path=database,
        research_dir=destination,
        created_at_utc=created_at_utc or native_pipeline._utc_now(),
        verification_path=verification_path,
        export_artifacts=export_result.get("artifacts") or {},
        export_limitations=export_result.get("limitations") or (),
        archive_preservation=verification.get("archive_preservation"),
        calendar_preservation=calendar_preservation,
    )
    manifest["status"] = "staged" if verification["status"] == "pass" else "blocked"
    native_pipeline._atomic_write_json(destination / "manifest.json", manifest)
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
            "Inspect stock.db coverage and build the r02 15-case FULL plan. "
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
