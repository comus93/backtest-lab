"""Native writer for FULL Run SQLite databases (approved schema version 3).

This module implements ONLY the final Baseline v2 revision 2.1 Run DDL
(commit 6019e68, spec section 5): catalog-style logical IDs are kept as
dimensions while all physical references inside the Run database are Run-local
INTEGER ``case_pk``/``asset_pk`` keys.  Holdings are sparse (never zero-quantity
rows), there is no per-holding target weight and a valuation price is stored
only as the exception-only ``valuation_price_override`` column.

The writer owns the physical Run database only.  It never assigns Run IDs,
never promotes a staging directory and never derives research results from an
older Run.  A Run is written into a sibling temporary file and atomically
renamed to ``db_path`` by :meth:`RunWriter.finish`; an existing target is never
overwritten.

Typical use::

    writer = RunWriter(staging_dir / "research.sqlite")
    writer.initialize(metadata, assets, input_prices)
    writer.register_case(case, case_assets, benchmarks)
    callback = writer.observer(case_id, strategy)
    result = Runtime(strategy, initial_cash, config).run(
        prices, external_cash_flows=flows, observer=callback
    )
    writer.finish_case(case_id, result, metrics)
    writer.finish()

The observer callback is the shared Runtime contract::

    callback(timestamp, prices, portfolio_snapshot, step_fills,
             external_flow, performance_index, is_prestart)

It is called exactly once before the first trading step and after every
post-fill/post-flow valuation.  The writer stores the authoritative
performance index supplied by Runtime; it never reconstructs it from NAV.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, is_dataclass
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

import pandas as pd

SCHEMA_VERSION = 3
CONTRACT_VERSION = "2.1"
PROFILE = "FULL"

REQUIRED_METADATA_KEYS = (
    "run_key",
    "strategy_id",
    "revision",
    "execution_kind",
    "parent_run_key",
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
)

RUN_DDL = """
PRAGMA foreign_keys=ON;
PRAGMA user_version=3;
CREATE TABLE run_metadata(
 key TEXT PRIMARY KEY, value_json TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE cases(
 case_pk INTEGER PRIMARY KEY, case_id TEXT NOT NULL UNIQUE, label TEXT NOT NULL, kind TEXT NOT NULL,
 strategy_id TEXT NOT NULL, revision TEXT NOT NULL, parameters_json TEXT NOT NULL,
 start_date TEXT NOT NULL, end_date TEXT NOT NULL CHECK(end_date>=start_date),
 currency TEXT NOT NULL, initial_cash REAL NOT NULL CHECK(initial_cash>0),
 initial_performance REAL NOT NULL CHECK(initial_performance>0),
 metric_basis TEXT NOT NULL, total_return REAL, cagr REAL, max_drawdown REAL,
 sharpe REAL, volatility REAL, calmar REAL, avg_exposure REAL, turnover REAL,
 cost_total REAL, metrics_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE assets(
 asset_pk INTEGER PRIMARY KEY, asset_id TEXT NOT NULL UNIQUE, asset_key TEXT NOT NULL, symbol TEXT NOT NULL,
 market TEXT NOT NULL, currency TEXT NOT NULL, source TEXT NOT NULL,
 source_symbol TEXT NOT NULL, price_basis TEXT NOT NULL, calendar TEXT,
 UNIQUE(asset_key,source,source_symbol,price_basis)
);
CREATE TABLE case_assets(
 case_pk INTEGER NOT NULL, asset_pk INTEGER NOT NULL, role TEXT NOT NULL
 CHECK(role IN ('signal','trade','reference')),
 PRIMARY KEY(case_pk,asset_pk,role),
 FOREIGN KEY(case_pk) REFERENCES cases(case_pk),
 FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk)
) WITHOUT ROWID;
CREATE TABLE input_prices(
 asset_pk INTEGER NOT NULL, timestamp TEXT NOT NULL, close REAL NOT NULL,
 open REAL, high REAL, low REAL, volume REAL, adj_close REAL,
 dividends REAL, stock_splits REAL, capital_gains REAL, extras_json TEXT,
 PRIMARY KEY(asset_pk,timestamp), FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk)
) WITHOUT ROWID;
CREATE TABLE case_state(
 case_pk INTEGER NOT NULL, timestamp TEXT NOT NULL, is_prestart INTEGER NOT NULL
 CHECK(is_prestart IN (0,1)), nav REAL NOT NULL, cash REAL NOT NULL,
 performance_index REAL NOT NULL, external_flow REAL NOT NULL DEFAULT 0,
 actual_exposure REAL NOT NULL, target_exposure REAL,
 PRIMARY KEY(case_pk,timestamp), FOREIGN KEY(case_pk) REFERENCES cases(case_pk)
) WITHOUT ROWID;
CREATE UNIQUE INDEX case_state_prestart ON case_state(case_pk) WHERE is_prestart=1;
CREATE TABLE asset_holdings(
 case_pk INTEGER NOT NULL, timestamp TEXT NOT NULL, asset_pk INTEGER NOT NULL,
 quantity REAL NOT NULL CHECK(quantity<>0), market_value REAL NOT NULL,
 actual_weight REAL NOT NULL, valuation_price_override REAL,
 PRIMARY KEY(case_pk,timestamp,asset_pk),
 FOREIGN KEY(case_pk,timestamp) REFERENCES case_state(case_pk,timestamp),
 FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk)
) WITHOUT ROWID;
CREATE TABLE decisions(
 case_pk INTEGER NOT NULL, decision_id INTEGER NOT NULL, timestamp TEXT NOT NULL,
 decision_type TEXT NOT NULL, reason TEXT, target_exposure REAL,
 details_json TEXT NOT NULL DEFAULT '{}',
 PRIMARY KEY(case_pk,decision_id), FOREIGN KEY(case_pk) REFERENCES cases(case_pk)
) WITHOUT ROWID;
CREATE INDEX decisions_case_time ON decisions(case_pk,timestamp,decision_id);
CREATE TABLE decision_targets(
 case_pk INTEGER NOT NULL, decision_id INTEGER NOT NULL, asset_pk INTEGER NOT NULL,
 target_weight REAL NOT NULL,
 PRIMARY KEY(case_pk,decision_id,asset_pk),
 FOREIGN KEY(case_pk,decision_id) REFERENCES decisions(case_pk,decision_id),
 FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk)
) WITHOUT ROWID;
CREATE TABLE fills(
 case_pk INTEGER NOT NULL, fill_id INTEGER NOT NULL, decision_id INTEGER,
 timestamp TEXT NOT NULL, asset_pk INTEGER NOT NULL,
 side TEXT NOT NULL CHECK(side IN ('buy','sell')),
 quantity REAL NOT NULL CHECK(quantity>0), reference_price REAL NOT NULL,
 fill_price REAL NOT NULL, notional REAL NOT NULL, fee REAL NOT NULL,
 slippage REAL NOT NULL, cost REAL NOT NULL,
 PRIMARY KEY(case_pk,fill_id),
 FOREIGN KEY(case_pk) REFERENCES cases(case_pk),
 FOREIGN KEY(case_pk,decision_id) REFERENCES decisions(case_pk,decision_id),
 FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk)
) WITHOUT ROWID;
CREATE INDEX fills_case_time ON fills(case_pk,timestamp,fill_id);
CREATE TABLE case_benchmarks(
 case_pk INTEGER NOT NULL, benchmark_case_pk INTEGER NOT NULL, benchmark_type TEXT NOT NULL,
 is_ex_post INTEGER NOT NULL DEFAULT 0 CHECK(is_ex_post IN (0,1)),
 CHECK(case_pk<>benchmark_case_pk),
 PRIMARY KEY(case_pk,benchmark_case_pk,benchmark_type),
 FOREIGN KEY(case_pk) REFERENCES cases(case_pk),
 FOREIGN KEY(benchmark_case_pk) REFERENCES cases(case_pk)
) WITHOUT ROWID;
CREATE TABLE source_files(
 source_id TEXT PRIMARY KEY, locator TEXT NOT NULL, role TEXT NOT NULL,
 sha256 TEXT, bytes INTEGER CHECK(bytes>=0), rows INTEGER CHECK(rows>=0),
 details_json TEXT NOT NULL DEFAULT '{}'
) WITHOUT ROWID;
CREATE TABLE verification(
 check_id TEXT PRIMARY KEY, status TEXT NOT NULL CHECK(status IN ('pass','fail','not_applicable')),
 expected_json TEXT, actual_json TEXT, evidence TEXT
) WITHOUT ROWID;
"""

# Optional schema-v3 indicator METHOD metadata (approved DB DDL, 2026-12-01).
# These tables are created only when a Run registers indicator methods; they
# hold no calculated indicator values and no views are ever created.
INDICATOR_SERIES_TABLES = ("indicator_series", "case_indicator_series")
INDICATOR_SERIES_TABLE_SQL = (
    """CREATE TABLE indicator_series(
 series_pk INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL UNIQUE,
 asset_pk INTEGER NOT NULL, indicator_name TEXT NOT NULL,
 parameters_json TEXT NOT NULL, input_hash TEXT NOT NULL,
 warmup_start TEXT NOT NULL, calculation_start TEXT NOT NULL,
 calculation_end TEXT NOT NULL, algorithm_version TEXT NOT NULL,
 FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk)
)""",
    """CREATE TABLE case_indicator_series(
 case_pk INTEGER NOT NULL, series_pk INTEGER NOT NULL,
 PRIMARY KEY(case_pk,series_pk),
 FOREIGN KEY(case_pk) REFERENCES cases(case_pk),
 FOREIGN KEY(series_pk) REFERENCES indicator_series(series_pk)
) WITHOUT ROWID""",
)
INDICATOR_SERIES_COLUMNS = (
    "series_pk",
    "fingerprint",
    "asset_pk",
    "indicator_name",
    "parameters_json",
    "input_hash",
    "warmup_start",
    "calculation_start",
    "calculation_end",
    "algorithm_version",
)
CASE_INDICATOR_SERIES_COLUMNS = ("case_pk", "series_pk")

_CASE_CORE_METRIC_COLUMNS = (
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

# Common structured case/performance information must live in its column and
# never be repeated inside metrics_json (OPT05).
_CASE_STRUCTURED_METRIC_KEYS = frozenset(
    {
        "case_index",
        "case_pk",
        "case_id",
        "case_label",
        "label",
        "kind",
        "strategy_id",
        "revision",
        "strategy",
        "asset",
        "asset_label",
        "symbol",
        "start_date",
        "end_date",
        "currency",
        "initial_cash",
        "initial_performance",
        "metric_basis",
        "metrics_json",
        "parameters_json",
        "run_key",
        "base_case_id",
        "match_for",
        "is_calibrated_match",
        "ex_post_full_sample_match",
        "total_return",
        "cagr",
        "max_drawdown",
        "sharpe",
        "daily_sharpe",
        "volatility",
        "daily_vol",
        "calmar",
        "avg_exposure",
        "avg_actual_exposure",
        "turnover",
        "annualized_turnover",
        "cost_total",
    }
)

# Structured decision columns and the target mapping itself must not be copied
# back into details_json (OPT05).  ``execution_date`` is the decision's own
# execution timestamp, so the decisions.timestamp column is its single stored
# form; signal timing (``signal_date``) remains a diagnostic.  Momentum
# diagnostics remain.
_STRUCTURED_DECISION_KEYS = frozenset(
    {
        "timestamp",
        "execution_date",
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
    }
)

_PARAMETER_STRUCTURED_KEYS = frozenset(
    {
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
)

_ASSET_COLUMNS = (
    "asset_pk",
    "asset_id",
    "asset_key",
    "symbol",
    "market",
    "currency",
    "source",
    "source_symbol",
    "price_basis",
    "calendar",
)

_PRICE_COLUMNS = (
    "asset_pk",
    "timestamp",
    "close",
    "open",
    "high",
    "low",
    "volume",
    "adj_close",
    "dividends",
    "stock_splits",
    "capital_gains",
    "extras_json",
)

_EXPECTED_HOLDING_COLUMNS = frozenset(
    {
        "case_pk",
        "timestamp",
        "asset_pk",
        "quantity",
        "market_value",
        "actual_weight",
        "valuation_price_override",
    }
)

_REQUIRED_INDEXES = frozenset(
    {"case_state_prestart", "decisions_case_time", "fills_case_time"}
)

_FORBIDDEN_RUN_TABLES = frozenset(
    {
        "runs",
        "case_catalog",
        "performance_metrics",
        "position_weights",
        "equity_curves",
        "equity_prestart",
        "equity_flow_index",
        "holdings",
        "holdings_single_asset",
        "holdings_multi_asset",
        "rebalance_targets",
        "rebalancing_targets",
        "wide_equity_ref",
        "prestart_ref",
    }
)

_FORBIDDEN_RUN_INDEXES = frozenset(
    {"runs_strategy_date", "case_assets_lookup", "holdings_case_time"}
)

_INTEGER_REFERENCE_COLUMNS = (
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
    ("case_benchmarks", "is_ex_post"),
    ("case_state", "is_prestart"),
)

_ROLE_VALUES = frozenset({"signal", "trade", "reference"})

# An override is stored only when the Runtime valuation price differs from the
# recorded input close by more than this narrow equality tolerance.
_PRICE_EQUAL_REL = 1e-12
_PRICE_EQUAL_ABS = 1e-9


class RunWriterError(Exception):
    """Base error for native Run writing."""


class RunWriterConflictError(RunWriterError):
    """The destination database already exists or a staging file conflicts."""


class RunWriterValidationError(RunWriterError):
    """Input or database state violates the Run data contract."""


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise RunWriterValidationError(f"{field} must be a string, got {type(value).__name__}")
    normalized = value.strip()
    if not normalized:
        raise RunWriterValidationError(f"{field} must not be empty")
    return normalized


def _date_text(value: Any, field: str) -> str:
    if value is pd.NaT:
        raise RunWriterValidationError(f"{field} must not be NaT")
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            raise RunWriterValidationError(f"{field} must be a date without timezone")
        if value.time() != time(0, 0):
            raise RunWriterValidationError(f"{field} must be a date, got a datetime")
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        raw = value.strip()
        try:
            parsed = date.fromisoformat(raw)
        except ValueError as exc:
            raise RunWriterValidationError(f"{field} must be an ISO YYYY-MM-DD date: {value!r}") from exc
        if parsed.isoformat() != raw:
            raise RunWriterValidationError(f"{field} must be an ISO YYYY-MM-DD date: {value!r}")
        return raw
    if hasattr(value, "item"):
        converted = value.item()
        if converted is not value:
            return _date_text(converted, field)
    raise RunWriterValidationError(f"{field} must be an ISO date, got {type(value).__name__}")


def _timestamp_text(value: Any, field: str) -> str:
    if value is None or value is pd.NaT:
        raise RunWriterValidationError(f"{field} must not be None/NaT")
    if isinstance(value, pd.Timestamp):
        if pd.isna(value):
            raise RunWriterValidationError(f"{field} must not be NaT")
        if value.tzinfo is not None:
            return value.isoformat()
        if value.time() == time(0, 0):
            return value.date().isoformat()
        return value.isoformat()
    if isinstance(value, datetime):
        if value.tzinfo is None and value.time() == time(0, 0):
            return value.date().isoformat()
        return value.isoformat()
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise RunWriterValidationError(f"{field} must not be empty")
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError as exc:
            raise RunWriterValidationError(f"{field} must be ISO 8601: {value!r}") from exc
        return _timestamp_text(parsed, field)
    if isinstance(value, date):
        return value.isoformat()
    if hasattr(value, "item"):
        converted = value.item()
        if converted is not value:
            return _timestamp_text(converted, field)
    raise RunWriterValidationError(
        f"{field} must be an ISO date/timestamp, got {type(value).__name__}"
    )


def _timestamp_basis(text: str) -> str:
    return "date" if len(text) == 10 else "datetime"


def _is_missing(value: Any) -> bool:
    """Return True for None/NaN/NaT/NA scalars without treating arrays as missing."""
    if value is None:
        return True
    if isinstance(value, float):
        return math.isnan(value)
    try:
        missing = pd.isna(value)
    except (TypeError, ValueError):
        return False
    if isinstance(missing, bool):
        return missing
    if hasattr(missing, "__len__"):
        return False
    try:
        return bool(missing)
    except (TypeError, ValueError):
        return False


def _finite(
    value: Any,
    field: str,
    *,
    positive: bool = False,
    nonnegative: bool = False,
    allow_none: bool = False,
) -> float | None:
    if _is_missing(value):
        if allow_none:
            return None
        raise RunWriterValidationError(f"{field} must not be None")
    if isinstance(value, bool) or isinstance(value, str) or isinstance(value, bytes):
        raise RunWriterValidationError(f"{field} must be a finite number")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise RunWriterValidationError(f"{field} must be a finite number") from exc
    if not math.isfinite(number):
        raise RunWriterValidationError(f"{field} must be finite, got {value!r}")
    if positive and number <= 0:
        raise RunWriterValidationError(f"{field} must be positive, got {number!r}")
    if nonnegative and number < 0:
        raise RunWriterValidationError(f"{field} must be non-negative, got {number!r}")
    return number


def _integer(value: Any, field: str, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or isinstance(value, str):
        raise RunWriterValidationError(f"{field} must be an integer")
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise RunWriterValidationError(f"{field} must be an integer") from exc
    if isinstance(value, float) and not value.is_integer():
        raise RunWriterValidationError(f"{field} must be an integer, got {value!r}")
    if number != value:
        raise RunWriterValidationError(f"{field} must be an integer, got {value!r}")
    if minimum is not None and number < minimum:
        raise RunWriterValidationError(f"{field} must be >= {minimum}, got {number}")
    return number


def _jsonable(value: Any, field: str, *, nonfinite_null: bool = False) -> Any:
    if _is_missing(value):
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            if nonfinite_null:
                return None
            raise RunWriterValidationError(f"{field} contains a non-finite number")
        return float(value)
    if isinstance(value, (datetime, pd.Timestamp)):
        return _timestamp_text(value, field)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise RunWriterValidationError(f"{field} JSON object keys must be strings")
            result[key] = _jsonable(item, f"{field}.{key}", nonfinite_null=nonfinite_null)
        return result
    if isinstance(value, (list, tuple)):
        return [
            _jsonable(item, f"{field}[{index}]", nonfinite_null=nonfinite_null)
            for index, item in enumerate(value)
        ]
    if is_dataclass(value) and not isinstance(value, type):
        return _jsonable(asdict(value), field, nonfinite_null=nonfinite_null)
    if hasattr(value, "item"):
        converted = value.item()
        if converted is not value:
            return _jsonable(converted, field, nonfinite_null=nonfinite_null)
    raise RunWriterValidationError(
        f"{field} is not JSON serializable ({type(value).__name__})"
    )


def _json_text(value: Any, field: str, *, nonfinite_null: bool = False) -> str:
    payload = _jsonable(value, field, nonfinite_null=nonfinite_null)
    # No writer JSON path may persist a computed SMA value.  This defensive
    # pass removes numeric/null calculated aliases everywhere while preserving
    # method/parameter metadata and string fingerprints; decision details are
    # additionally checked strictly at their own boundary.
    from backtest_lab.full_archive.sanitize_sma import clean_decoded_sma

    payload, _ = clean_decoded_sma(payload, path=field, strict_values=False)
    try:
        return json.dumps(
            payload,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError) as exc:
        raise RunWriterValidationError(f"{field} is not valid JSON") from exc


def _json_mapping(value: Any, field: str) -> dict[str, Any]:
    if _is_missing(value):
        return {}
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise RunWriterValidationError(f"{field} is not valid JSON text") from exc
    else:
        parsed = value
    if not isinstance(parsed, Mapping):
        raise RunWriterValidationError(f"{field} must be a JSON object")
    result: dict[str, Any] = {}
    for key, item in parsed.items():
        if not isinstance(key, str):
            raise RunWriterValidationError(f"{field} JSON object keys must be strings")
        result[key] = item
    return result


def _row_mapping(row: Any, field: str) -> dict[str, Any]:
    if isinstance(row, Mapping):
        return dict(row)
    if isinstance(row, pd.Series):
        return row.to_dict()
    if hasattr(row, "_asdict"):
        return dict(row._asdict())
    if is_dataclass(row) and not isinstance(row, type):
        return asdict(row)
    raise RunWriterValidationError(f"{field} must be a mapping row, got {type(row).__name__}")


def _rows(value: Any, field: str) -> list[dict[str, Any]]:
    if value is None:
        return []
    if isinstance(value, pd.DataFrame):
        records = value.to_dict("records")
    elif isinstance(value, Mapping):
        records = [dict(value)]
    elif isinstance(value, (str, bytes)):
        raise RunWriterValidationError(f"{field} must be a sequence of rows, not text")
    else:
        try:
            records = list(value)
        except TypeError as exc:
            raise RunWriterValidationError(f"{field} must be a sequence of rows") from exc
    return [_row_mapping(record, f"{field} row") for record in records]


def _attribute(obj: Any, name: str, field: str) -> Any:
    if isinstance(obj, Mapping):
        if name not in obj:
            raise RunWriterValidationError(f"{field} is missing {name!r}")
        return obj[name]
    if hasattr(obj, name):
        return getattr(obj, name)
    raise RunWriterValidationError(f"{field} is missing {name!r}")


def _close_enough(left: float, right: float, *, rel: float = 1e-9, abs_: float = 1e-6) -> bool:
    return math.isclose(left, right, rel_tol=rel, abs_tol=abs_)


def _last_number(series: Any, field: str) -> float:
    if series is None:
        raise RunWriterValidationError(f"{field} must not be None")
    try:
        if hasattr(series, "iloc"):
            value = series.iloc[-1]
        elif isinstance(series, Sequence) and not isinstance(series, (str, bytes)):
            value = series[-1]
        else:
            value = series
    except (IndexError, KeyError) as exc:
        raise RunWriterValidationError(f"{field} is empty") from exc
    return float(_finite(value, field))


def _sha256_text(value: Any, field: str) -> str:
    text = _text(value, field)
    if len(text) != 64 or any(char not in "0123456789abcdef" for char in text):
        raise RunWriterValidationError(f"{field} must be lowercase SHA-256 hex")
    return text


def _present_indicator_tables(connection: sqlite3.Connection) -> set[str]:
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN (?,?)",
        INDICATOR_SERIES_TABLES,
    ).fetchall()
    return {str(row[0]) for row in rows}


def _indicator_links(links: Any) -> dict[str, set[str]]:
    """Normalize case_id -> fingerprint links without creating extra tables."""

    result: dict[str, set[str]] = {}

    def add(case_id: Any, fingerprints: Any) -> None:
        case = _text(case_id, "indicator link case_id")
        if isinstance(fingerprints, str):
            values = [fingerprints]
        else:
            try:
                values = list(fingerprints)
            except TypeError as exc:
                raise RunWriterValidationError(
                    "indicator link fingerprints must be text or an iterable"
                ) from exc
        target = result.setdefault(case, set())
        for value in values:
            target.add(_sha256_text(value, "indicator link fingerprint"))
        if not target:
            raise RunWriterValidationError(
                f"case {case!r} has no indicator fingerprint links"
            )

    if links is None:
        return result
    if isinstance(links, Mapping):
        for case_id, fingerprints in links.items():
            add(case_id, fingerprints)
        return result
    try:
        items = list(links)
    except TypeError as exc:
        raise RunWriterValidationError(
            "indicator links must be a mapping or iterable of pairs"
        ) from exc
    for item in items:
        if isinstance(item, Mapping):
            if "case_id" not in item or "fingerprint" not in item:
                raise RunWriterValidationError(
                    "indicator link mappings need case_id and fingerprint"
                )
            add(item["case_id"], item["fingerprint"])
            continue
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            raise RunWriterValidationError(
                "indicator links must be (case_id, fingerprint) pairs"
            )
        add(item[0], item[1])
    return result


def _cursor_rows(cursor: sqlite3.Cursor, rows: Sequence[Any]) -> list[dict[str, Any]]:
    names = [description[0] for description in cursor.description or ()]
    return [dict(zip(names, row)) for row in rows]


class RunWriter:
    """Transactional writer for one native FULL Run database (schema v3)."""

    def __init__(self, db_path: str | Path) -> None:
        raw_path = Path(os.fspath(db_path))
        if not raw_path.name:
            raise RunWriterValidationError("db_path must name a SQLite file")
        if raw_path.exists():
            raise RunWriterConflictError(
                f"destination database already exists and will not be overwritten: {raw_path}"
            )
        parent = raw_path.parent if str(raw_path.parent) else Path(".")
        try:
            parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise RunWriterError(f"cannot create database directory: {parent}") from exc
        self.db_path = raw_path
        self._temp_path = parent / f".{raw_path.name}.tmp-{uuid.uuid4().hex}"
        self._connection: sqlite3.Connection | None = None
        self._closed = False
        self._finished = False
        self._initialized = False
        self._metadata: dict[str, Any] = {}
        self._assets: dict[str, dict[str, Any]] = {}
        self._cases: dict[str, dict[str, Any]] = {}
        self._case_assets: dict[str, list[dict[str, Any]]] = {}
        self._assets_by_symbol: dict[str, list[str]] = {}
        self._input_close: dict[tuple[int, str], float] = {}
        self._streams: dict[str, "_CaseStream"] = {}
        self._finished_cases: set[str] = set()
        self._source_files: set[str] = set()
        self._indicator_series: dict[str, dict[str, Any]] = {}
        self._indicator_links: set[tuple[int, int]] = set()

        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(str(self._temp_path), isolation_level=None)
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA journal_mode=DELETE")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("PRAGMA temp_store=MEMORY")
            connection.execute("PRAGMA cache_size=-65536")
            connection.executescript(RUN_DDL)
            connection.execute("BEGIN IMMEDIATE")
        except Exception as exc:
            if connection is not None:
                connection.close()
            try:
                self._temp_path.unlink(missing_ok=True)
            finally:
                raise RunWriterError(f"cannot initialize staging database: {exc}") from exc
        self._connection = connection

    # ------------------------------------------------------------------ state
    def _ensure_open(self) -> sqlite3.Connection:
        if self._closed or self._connection is None:
            raise RunWriterError("writer is closed")
        return self._connection

    def _ensure_active(self) -> sqlite3.Connection:
        connection = self._ensure_open()
        if self._finished:
            raise RunWriterError("writer is already finished")
        return connection

    def _fail(self) -> None:
        try:
            self.abort()
        except Exception:
            pass

    def abort(self) -> None:
        """Roll back all staging writes and delete the temporary database."""
        if self._closed:
            return
        connection = self._connection
        self._connection = None
        self._closed = True
        if connection is not None:
            try:
                if not self._finished:
                    connection.rollback()
            except sqlite3.Error:
                pass
            finally:
                connection.close()
        self._temp_path.unlink(missing_ok=True)

    def close(self) -> None:
        """Abort an unfinished staging database; no-op after :meth:`finish`."""
        self.abort()

    @property
    def finished(self) -> bool:
        return self._finished

    @property
    def closed(self) -> bool:
        return self._closed

    # --------------------------------------------------------------- mappings
    def case_pk(self, case_id: str) -> int:
        """Return the Run-local integer primary key for a logical case id."""
        try:
            return int(self._cases[case_id]["case_pk"])
        except KeyError as exc:
            raise RunWriterValidationError(f"unknown case_id: {case_id!r}") from exc

    def asset_pk(self, asset_id: str) -> int:
        """Return the Run-local integer primary key for a logical asset id."""
        try:
            return int(self._assets[asset_id]["asset_pk"])
        except KeyError as exc:
            raise RunWriterValidationError(f"unknown asset_id: {asset_id!r}") from exc

    @property
    def case_pk_by_id(self) -> dict[str, int]:
        return {case_id: int(case["case_pk"]) for case_id, case in self._cases.items()}

    @property
    def asset_pk_by_id(self) -> dict[str, int]:
        return {
            asset_id: int(asset["asset_pk"])
            for asset_id, asset in self._assets.items()
        }

    # ----------------------------------------------------------- initialization
    def initialize(
        self,
        metadata: Mapping[str, Any],
        assets: Any,
        input_prices: Any,
        cases: Any = (),
        case_assets: Any = (),
        benchmarks: Any = (),
        source_files: Any = (),
    ) -> None:
        connection = self._ensure_active()
        if self._initialized:
            raise RunWriterError("initialize() has already been called")
        try:
            metadata_rows = self._validate_metadata(metadata)
            metadata_inserts = [
                (key, _json_text(value, f"metadata.{key}"))
                for key, value in metadata_rows.items()
            ]
            try:
                connection.executemany(
                    "INSERT INTO run_metadata(key, value_json) VALUES (?, ?)",
                    metadata_inserts,
                )
            except sqlite3.IntegrityError as exc:
                raise RunWriterValidationError(f"run_metadata: {exc}") from exc
            self._metadata = metadata_rows
            self._insert_assets(assets)
            self._insert_input_prices(input_prices)
            self._initialized = True
            if cases or case_assets or benchmarks:
                self.register_cases(cases, case_assets, benchmarks)
            if source_files:
                self.register_source_files(source_files)
        except Exception:
            self._fail()
            raise

    def _validate_metadata(self, metadata: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(metadata, Mapping):
            raise RunWriterValidationError("metadata must be a mapping")
        result: dict[str, Any] = {}
        for key, value in metadata.items():
            name = _text(key, "metadata key")
            if name in result:
                raise RunWriterValidationError(f"duplicate metadata key: {name}")
            result[name] = value
        missing = [key for key in REQUIRED_METADATA_KEYS if key not in result]
        if missing:
            raise RunWriterValidationError(
                f"metadata missing required keys: {', '.join(missing)}"
            )
        for key in (
            "run_key",
            "strategy_id",
            "revision",
            "execution_kind",
            "contract_version",
            "input_fingerprint",
            "execution_status",
        ):
            result[key] = _text(result[key], f"metadata.{key}")
        parent_run_key = result["parent_run_key"]
        if not _is_missing(parent_run_key):
            result["parent_run_key"] = _text(
                parent_run_key, "metadata.parent_run_key"
            )
        else:
            result["parent_run_key"] = None
        for key in ("code_sha", "source_basis", "price_basis", "calendar", "timezone"):
            result[key] = _text(result[key], f"metadata.{key}")
        for key in ("dirty_source_hash", "dependency_versions",
                    "fee_slippage_flow_timing"):
            _jsonable(result[key], f"metadata.{key}")
        if _integer(result["schema_version"], "metadata.schema_version") != SCHEMA_VERSION:
            raise RunWriterValidationError(
                f"metadata.schema_version must be {SCHEMA_VERSION}"
            )
        if result["contract_version"] != CONTRACT_VERSION:
            raise RunWriterValidationError(
                f"metadata.contract_version must be {CONTRACT_VERSION!r}"
            )
        for key in ("initial_settings", "metric_definition"):
            if _is_missing(result[key]):
                raise RunWriterValidationError(f"metadata.{key} must not be null")
            _jsonable(result[key], f"metadata.{key}")
        return result

    def _insert_assets(self, assets: Any) -> None:
        connection = self._ensure_active()
        rows = _rows(assets, "assets")
        if not rows:
            raise RunWriterValidationError("assets must contain at least one row")
        inserts: list[tuple[Any, ...]] = []
        unique_keys: set[tuple[str, str, str, str]] = set()
        for index, row in enumerate(rows):
            asset_pk = len(self._assets) + 1
            asset_id = _text(row.get("asset_id"), f"assets[{index}].asset_id")
            if asset_id in self._assets:
                raise RunWriterValidationError(f"duplicate asset_id: {asset_id}")
            asset_key = _text(row.get("asset_key"), f"assets[{index}].asset_key")
            symbol = _text(row.get("symbol"), f"assets[{index}].symbol")
            market = _text(row.get("market"), f"assets[{index}].market")
            currency = _text(row.get("currency"), f"assets[{index}].currency")
            source = _text(row.get("source"), f"assets[{index}].source")
            source_symbol = _text(row.get("source_symbol"), f"assets[{index}].source_symbol")
            price_basis = _text(row.get("price_basis"), f"assets[{index}].price_basis")
            calendar = row.get("calendar")
            if not _is_missing(calendar):
                calendar = _text(calendar, f"assets[{index}].calendar")
            else:
                calendar = None
            unique_key = (asset_key, source, source_symbol, price_basis)
            if unique_key in unique_keys:
                raise RunWriterValidationError(
                    "duplicate asset identity "
                    f"(asset_key,source,source_symbol,price_basis): {unique_key}"
                )
            unique_keys.add(unique_key)
            record = dict(
                zip(
                    _ASSET_COLUMNS,
                    (
                        asset_pk,
                        asset_id,
                        asset_key,
                        symbol,
                        market,
                        currency,
                        source,
                        source_symbol,
                        price_basis,
                        calendar,
                    ),
                )
            )
            self._assets[asset_id] = record
            self._assets_by_symbol.setdefault(symbol, []).append(asset_id)
            inserts.append(tuple(record[column] for column in _ASSET_COLUMNS))
        try:
            connection.executemany(
                f"INSERT INTO assets({', '.join(_ASSET_COLUMNS)}) "
                f"VALUES ({', '.join('?' for _ in _ASSET_COLUMNS)})",
                inserts,
            )
        except sqlite3.IntegrityError as exc:
            raise RunWriterValidationError(f"assets: {exc}") from exc

    def _insert_input_prices(self, input_prices: Any) -> None:
        connection = self._ensure_active()
        rows = _rows(input_prices, "input_prices")
        if not rows:
            raise RunWriterValidationError("input_prices must contain at least one row")
        seen: set[tuple[int, str]] = set()
        last_timestamp: dict[int, str] = {}
        inserts: list[tuple[Any, ...]] = []
        extras_forbidden = set(_PRICE_COLUMNS) | {"asset_id", "timestamp"}
        for index, row in enumerate(rows):
            asset_id = _text(row.get("asset_id"), f"input_prices[{index}].asset_id")
            if asset_id not in self._assets:
                raise RunWriterValidationError(
                    f"input_prices[{index}] references unknown asset_id {asset_id!r}"
                )
            asset_pk = int(self._assets[asset_id]["asset_pk"])
            timestamp = _timestamp_text(
                row.get("timestamp"), f"input_prices[{index}].timestamp"
            )
            key = (asset_pk, timestamp)
            if key in seen:
                raise RunWriterValidationError(
                    f"duplicate input price for {asset_id} at {timestamp}"
                )
            seen.add(key)
            previous = last_timestamp.get(asset_pk)
            if previous is not None and timestamp <= previous:
                raise RunWriterValidationError(
                    f"input_prices for {asset_id} must be strictly ordered by timestamp"
                )
            last_timestamp[asset_pk] = timestamp
            close = float(
                _finite(row.get("close"), f"input_prices[{index}].close", positive=True)
            )
            open_ = _finite(row.get("open"), f"input_prices[{index}].open",
                            positive=True, allow_none=True)
            high = _finite(row.get("high"), f"input_prices[{index}].high",
                           positive=True, allow_none=True)
            low = _finite(row.get("low"), f"input_prices[{index}].low",
                          positive=True, allow_none=True)
            if high is not None and low is not None and high < low:
                raise RunWriterValidationError(
                    f"input_prices[{index}] has high below low"
                )
            volume = _finite(row.get("volume"), f"input_prices[{index}].volume",
                             nonnegative=True, allow_none=True)
            adj_close = _finite(row.get("adj_close"), f"input_prices[{index}].adj_close",
                                positive=True, allow_none=True)
            dividends = _finite(row.get("dividends"), f"input_prices[{index}].dividends",
                                allow_none=True)
            stock_splits = _finite(row.get("stock_splits"),
                                   f"input_prices[{index}].stock_splits", allow_none=True)
            capital_gains = _finite(row.get("capital_gains"),
                                    f"input_prices[{index}].capital_gains", allow_none=True)
            extras = row.get("extras_json")
            extras_json: str | None = None
            if not _is_missing(extras):
                extras_map = _json_mapping(extras, f"input_prices[{index}].extras_json")
                duplicated = sorted(set(extras_map) & extras_forbidden)
                if duplicated:
                    raise RunWriterValidationError(
                        f"input_prices[{index}].extras_json duplicates structured fields: "
                        f"{duplicated}"
                    )
                extras_json = _json_text(
                    extras_map, f"input_prices[{index}].extras_json"
                )
            inserts.append((
                asset_pk,
                timestamp,
                close,
                open_,
                high,
                low,
                volume,
                adj_close,
                dividends,
                stock_splits,
                capital_gains,
                extras_json,
            ))
            self._input_close[(asset_pk, timestamp)] = close
        try:
            connection.executemany(
                f"INSERT INTO input_prices({', '.join(_PRICE_COLUMNS)}) "
                f"VALUES ({', '.join('?' for _ in _PRICE_COLUMNS)})",
                inserts,
            )
        except sqlite3.IntegrityError as exc:
            raise RunWriterValidationError(f"input_prices: {exc}") from exc

    # ------------------------------------------------------------------- cases
    def register_cases(
        self,
        cases: Any,
        case_assets: Any = (),
        benchmarks: Any = (),
    ) -> None:
        self._ensure_initialized()
        try:
            for row in _rows(cases, "cases"):
                self._insert_case(row)
            for row in _rows(case_assets, "case_assets"):
                self._insert_case_asset(row)
            for row in _rows(benchmarks, "benchmarks"):
                self._insert_benchmark_row(row)
        except Exception:
            self._fail()
            raise

    def register_case(self, case: Any, case_assets: Any = (), benchmarks: Any = ()) -> None:
        self.register_cases([case], case_assets, benchmarks)

    def _ensure_initialized(self) -> sqlite3.Connection:
        connection = self._ensure_active()
        if not self._initialized:
            raise RunWriterError("initialize() must be called before registering cases")
        return connection

    def _insert_case(self, row: Mapping[str, Any]) -> None:
        connection = self._ensure_active()
        index = len(self._cases)
        case_pk = index + 1
        case_id = _text(row.get("case_id"), f"cases[{index}].case_id")
        if case_id in self._cases:
            raise RunWriterValidationError(f"duplicate case_id: {case_id}")
        label = _text(row.get("label"), f"cases[{index}].label")
        kind = _text(row.get("kind"), f"cases[{index}].kind")
        strategy_id = _text(row.get("strategy_id"), f"cases[{index}].strategy_id")
        revision = _text(row.get("revision"), f"cases[{index}].revision")
        if strategy_id != self._metadata["strategy_id"]:
            raise RunWriterValidationError(
                f"{case_id}: strategy_id does not match run metadata"
            )
        if revision != self._metadata["revision"]:
            raise RunWriterValidationError(
                f"{case_id}: revision does not match run metadata"
            )
        if "parameters_json" not in row or _is_missing(row.get("parameters_json")):
            raise RunWriterValidationError(
                f"cases[{index}].parameters_json is required"
            )
        parameters_map = _json_mapping(
            row.get("parameters_json"), f"cases[{index}].parameters_json"
        )
        duplicated_parameters = sorted(
            set(parameters_map) & _PARAMETER_STRUCTURED_KEYS
        )
        if duplicated_parameters:
            raise RunWriterValidationError(
                f"cases[{index}].parameters_json duplicates structured case fields: "
                f"{duplicated_parameters}"
            )
        parameters_json = _json_text(
            parameters_map, f"cases[{index}].parameters_json"
        )
        start_date = _date_text(row.get("start_date"), f"cases[{index}].start_date")
        end_date = _date_text(row.get("end_date"), f"cases[{index}].end_date")
        if end_date < start_date:
            raise RunWriterValidationError(
                f"{case_id}: end_date precedes start_date"
            )
        currency = _text(row.get("currency"), f"cases[{index}].currency")
        initial_cash = float(
            _finite(row.get("initial_cash"), f"cases[{index}].initial_cash",
                    positive=True)
        )
        initial_performance = float(
            _finite(
                row.get("initial_performance"),
                f"cases[{index}].initial_performance",
                positive=True,
            )
        )
        metric_basis = _text(row.get("metric_basis"), f"cases[{index}].metric_basis")
        record = {
            "case_pk": case_pk,
            "case_id": case_id,
            "label": label,
            "kind": kind,
            "strategy_id": strategy_id,
            "revision": revision,
            "parameters_json": parameters_json,
            "start_date": start_date,
            "end_date": end_date,
            "currency": currency,
            "initial_cash": initial_cash,
            "initial_performance": initial_performance,
            "metric_basis": metric_basis,
        }
        try:
            connection.execute(
                "INSERT INTO cases("
                "case_pk,case_id,label,kind,strategy_id,revision,parameters_json,"
                "start_date,end_date,currency,initial_cash,initial_performance,"
                "metric_basis"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    case_pk,
                    case_id,
                    label,
                    kind,
                    strategy_id,
                    revision,
                    parameters_json,
                    start_date,
                    end_date,
                    currency,
                    initial_cash,
                    initial_performance,
                    metric_basis,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise RunWriterValidationError(f"{case_id}: {exc}") from exc
        self._cases[case_id] = record
        self._case_assets[case_id] = []

    def _insert_case_asset(self, row: Mapping[str, Any]) -> None:
        connection = self._ensure_active()
        case_id = _text(row.get("case_id"), "case_assets.case_id")
        if case_id not in self._cases:
            raise RunWriterValidationError(
                f"case_assets references unknown case_id {case_id!r}"
            )
        asset_id = _text(row.get("asset_id"), "case_assets.asset_id")
        if asset_id not in self._assets:
            raise RunWriterValidationError(
                f"case_assets references unknown asset_id {asset_id!r}"
            )
        role = _text(row.get("role"), "case_assets.role").lower()
        if role not in _ROLE_VALUES:
            raise RunWriterValidationError(
                f"{case_id}/{asset_id}: role must be one of {sorted(_ROLE_VALUES)}"
            )
        if case_id in self._streams:
            raise RunWriterValidationError(
                f"{case_id}: case assets cannot change after its observer was created"
            )
        existing = self._case_assets[case_id]
        if any(item["asset_id"] == asset_id and item["role"] == role for item in existing):
            raise RunWriterValidationError(
                f"duplicate case asset role: {case_id}/{asset_id}/{role}"
            )
        case_pk = int(self._cases[case_id]["case_pk"])
        asset_pk = int(self._assets[asset_id]["asset_pk"])
        try:
            connection.execute(
                "INSERT INTO case_assets(case_pk,asset_pk,role) VALUES (?,?,?)",
                (case_pk, asset_pk, role),
            )
        except sqlite3.IntegrityError as exc:
            raise RunWriterValidationError(f"{case_id}/{asset_id}: {exc}") from exc
        existing.append({"asset_id": asset_id, "asset_pk": asset_pk, "role": role})

    def _insert_benchmark_row(self, row: Mapping[str, Any]) -> None:
        case_id = _text(row.get("case_id"), "case_benchmarks.case_id")
        benchmark_case_id = _text(
            row.get("benchmark_case_id"), "case_benchmarks.benchmark_case_id"
        )
        benchmark_type = _text(
            row.get("benchmark_type"), "case_benchmarks.benchmark_type"
        )
        is_ex_post = row.get("is_ex_post", 0)
        if _is_missing(is_ex_post):
            is_ex_post = 0
        self.register_benchmark(case_id, benchmark_case_id, benchmark_type, is_ex_post)

    def register_benchmark(
        self,
        case_id: str,
        benchmark_case_id: str,
        benchmark_type: str,
        is_ex_post: Any = False,
    ) -> None:
        connection = self._ensure_initialized()
        case_id = _text(case_id, "case_benchmarks.case_id")
        benchmark_case_id = _text(
            benchmark_case_id, "case_benchmarks.benchmark_case_id"
        )
        benchmark_type = _text(benchmark_type, "case_benchmarks.benchmark_type")
        if case_id not in self._cases:
            raise RunWriterValidationError(
                f"case_benchmarks references unknown case_id {case_id!r}"
            )
        if benchmark_case_id not in self._cases:
            raise RunWriterValidationError(
                f"case_benchmarks references unknown benchmark_case_id {benchmark_case_id!r}"
            )
        if case_id == benchmark_case_id:
            raise RunWriterValidationError("a case cannot benchmark itself")
        if _is_missing(is_ex_post):
            is_ex_post = 0
        if isinstance(is_ex_post, bool):
            flag = 1 if is_ex_post else 0
        else:
            flag = _integer(is_ex_post, "case_benchmarks.is_ex_post", minimum=0)
            if flag not in (0, 1):
                raise RunWriterValidationError(
                    "case_benchmarks.is_ex_post must be 0 or 1"
                )
        try:
            connection.execute(
                "INSERT INTO case_benchmarks("
                "case_pk,benchmark_case_pk,benchmark_type,is_ex_post"
                ") VALUES (?,?,?,?)",
                (
                    int(self._cases[case_id]["case_pk"]),
                    int(self._cases[benchmark_case_id]["case_pk"]),
                    benchmark_type,
                    flag,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise RunWriterValidationError(f"case_benchmarks: {exc}") from exc

    def register_source_files(self, source_files: Any) -> None:
        connection = self._ensure_initialized()
        try:
            rows = _rows(source_files, "source_files")
            for index, row in enumerate(rows):
                source_id = _text(row.get("source_id"), f"source_files[{index}].source_id")
                if source_id in self._source_files:
                    raise RunWriterValidationError(
                        f"duplicate source_id: {source_id}"
                    )
                locator = _text(row.get("locator"), f"source_files[{index}].locator")
                role = _text(row.get("role"), f"source_files[{index}].role")
                sha256 = row.get("sha256")
                if not _is_missing(sha256):
                    sha256 = _text(sha256, f"source_files[{index}].sha256")
                else:
                    sha256 = None
                bytes_ = row.get("bytes")
                if not _is_missing(bytes_):
                    bytes_ = _integer(bytes_, f"source_files[{index}].bytes", minimum=0)
                else:
                    bytes_ = None
                rows_ = row.get("rows")
                if not _is_missing(rows_):
                    rows_ = _integer(rows_, f"source_files[{index}].rows", minimum=0)
                else:
                    rows_ = None
                details_map = _json_mapping(
                    row.get("details_json"), f"source_files[{index}].details_json"
                )
                duplicated_details = sorted(
                    set(details_map)
                    & {"source_id", "locator", "role", "sha256", "bytes", "rows"}
                )
                if duplicated_details:
                    raise RunWriterValidationError(
                        f"source_files[{index}].details_json duplicates structured "
                        f"fields: {duplicated_details}"
                    )
                details_json = _json_text(
                    details_map, f"source_files[{index}].details_json"
                )
                connection.execute(
                    "INSERT INTO source_files("
                    "source_id,locator,role,sha256,bytes,rows,details_json"
                    ") VALUES (?,?,?,?,?,?,?)",
                    (source_id, locator, role, sha256, bytes_, rows_, details_json),
                )
                self._source_files.add(source_id)
        except sqlite3.IntegrityError as exc:
            self._fail()
            raise RunWriterValidationError(f"source_files: {exc}") from exc
        except Exception:
            self._fail()
            raise

    def register_indicator_series(self, series: Any, links: Any) -> None:
        """Register optional indicator METHOD metadata (no calculated values).

        ``series`` accepts :class:`IndicatorSeriesMetadata` objects or row
        mappings carrying the approved DDL columns plus ``asset_id`` and
        ``price_basis``.  ``links`` maps/iterates ``case_id`` to fingerprint.
        The two optional tables are created together only here; a partial
        extension schema, unknown FK, non-canonical fingerprint or conflicting
        reuse aborts the staging Run.
        """

        connection = self._ensure_active()
        if not self._initialized:
            raise RunWriterValidationError(
                "initialize() must run before register_indicator_series()"
            )
        try:
            from backtest_lab.strategies.gold_trend_research.indicator_methods import (
                IndicatorMethodError,
                IndicatorSeriesMetadata,
                method_definition,
                normalize_parameters,
                parse_algorithm_version,
            )

            records: list[IndicatorSeriesMetadata] = []
            if series is None:
                raise RunWriterValidationError("indicator series must not be empty")
            if isinstance(series, Mapping):
                raw_records = [series]
            elif isinstance(series, IndicatorSeriesMetadata):
                raw_records = [series]
            else:
                try:
                    raw_records = list(series)
                except TypeError as exc:
                    raise RunWriterValidationError(
                        "indicator series must be a sequence of metadata rows"
                    ) from exc
            if not raw_records:
                raise RunWriterValidationError("indicator series must not be empty")
            for index, record in enumerate(raw_records):
                field = f"indicator_series[{index}]"
                if isinstance(record, IndicatorSeriesMetadata):
                    metadata = record
                else:
                    row = _row_mapping(record, field)
                    try:
                        metadata = IndicatorSeriesMetadata.from_row(row)
                    except IndicatorMethodError as exc:
                        raise RunWriterValidationError(f"{field}: {exc}") from exc
                records.append(metadata)

            link_map = _indicator_links(links)
            if not link_map:
                raise RunWriterValidationError(
                    "indicator links must not be empty when series are registered"
                )
            self._ensure_indicator_tables(connection)

            prepared: dict[str, tuple[Any, ...]] = {}
            for index, metadata in enumerate(records):
                field = f"indicator_series[{index}]"
                try:
                    asset = self._assets[metadata.asset_id]
                except KeyError as exc:
                    raise RunWriterValidationError(
                        f"{field}: unknown asset_id {metadata.asset_id!r}"
                    ) from exc
                asset_pk = int(asset["asset_pk"])
                price_basis = _text(metadata.price_basis, f"{field}.price_basis")
                if price_basis != str(asset["price_basis"]):
                    raise RunWriterValidationError(
                        f"{field}: price_basis {price_basis!r} differs from asset "
                        f"{asset['price_basis']!r}"
                    )
                indicator_name = _text(
                    metadata.indicator_name, f"{field}.indicator_name"
                )
                fingerprint = _sha256_text(
                    metadata.fingerprint, f"{field}.fingerprint"
                )
                try:
                    normalized = normalize_parameters(
                        indicator_name, metadata.parameters
                    )
                except IndicatorMethodError as exc:
                    raise RunWriterValidationError(f"{field}: {exc}") from exc
                if dict(metadata.parameters) != normalized:
                    raise RunWriterValidationError(
                        f"{field}: parameters are not the approved normalization"
                    )
                try:
                    canonical = metadata.canonical_fingerprint()
                except IndicatorMethodError as exc:
                    raise RunWriterValidationError(f"{field}: {exc}") from exc
                if canonical != fingerprint:
                    raise RunWriterValidationError(
                        f"{field}: fingerprint does not match its recorded dimensions"
                    )
                parameters = _json_mapping(
                    dict(metadata.parameters), f"{field}.parameters"
                )
                parameters_json = _json_text(parameters, f"{field}.parameters_json")
                input_hash = _sha256_text(metadata.input_hash, f"{field}.input_hash")
                warmup_start = _date_text(
                    metadata.warmup_start, f"{field}.warmup_start"
                )
                calculation_start = _date_text(
                    metadata.calculation_start, f"{field}.calculation_start"
                )
                calculation_end = _date_text(
                    metadata.calculation_end, f"{field}.calculation_end"
                )
                if not (
                    warmup_start <= calculation_start <= calculation_end
                ):
                    raise RunWriterValidationError(
                        f"{field}: require warmup_start <= calculation_start "
                        "<= calculation_end"
                    )
                for label, value in (
                    ("warmup_start", warmup_start),
                    ("calculation_start", calculation_start),
                    ("calculation_end", calculation_end),
                ):
                    if (asset_pk, value) not in self._input_close:
                        raise RunWriterValidationError(
                            f"{field}: {label} {value} is not an immutable input date"
                        )
                algorithm_version = _text(
                    metadata.algorithm_version, f"{field}.algorithm_version"
                )
                try:
                    version, recorded_code, _recorded_deps = (
                        parse_algorithm_version(algorithm_version)
                    )
                    if version != method_definition(indicator_name).version:
                        raise IndicatorMethodError(
                            f"algorithm version {version!r} is not the registered "
                            f"version for {indicator_name}"
                        )
                    recorded_code = _sha256_text(
                        recorded_code, f"{field}.algorithm_version.code"
                    )
                    if metadata.code_sha and metadata.code_sha != recorded_code:
                        raise IndicatorMethodError(
                            "algorithm_version code hash differs from metadata code_sha"
                        )
                except IndicatorMethodError as exc:
                    raise RunWriterValidationError(f"{field}: {exc}") from exc
                row = (
                    fingerprint,
                    asset_pk,
                    indicator_name,
                    parameters_json,
                    input_hash,
                    warmup_start,
                    calculation_start,
                    calculation_end,
                    algorithm_version,
                )
                previous = prepared.get(fingerprint)
                if previous is not None and previous != row:
                    raise RunWriterValidationError(
                        f"{field}: fingerprint {fingerprint} reused with different "
                        "dimensions"
                    )
                prepared[fingerprint] = row

            known = set(prepared)
            linked: set[tuple[int, int]] = set()
            for case_id in sorted(link_map):
                if case_id not in self._cases:
                    raise RunWriterValidationError(
                        f"indicator link references unknown case_id {case_id!r}"
                    )
                case_pk = int(self._cases[case_id]["case_pk"])
                for fingerprint in sorted(link_map[case_id]):
                    if fingerprint not in known:
                        raise RunWriterValidationError(
                            f"indicator link references unknown fingerprint {fingerprint}"
                        )
                    linked.add((case_pk, fingerprint))
            unlinked = sorted(known - {fingerprint for _, fingerprint in linked})
            if unlinked:
                raise RunWriterValidationError(
                    "unused indicator series are forbidden: "
                    + ", ".join(unlinked[:5])
                )

            rows = [prepared[key] for key in sorted(prepared)]
            connection.executemany(
                "INSERT INTO indicator_series("
                "fingerprint,asset_pk,indicator_name,parameters_json,input_hash,"
                "warmup_start,calculation_start,calculation_end,algorithm_version"
                ") VALUES (?,?,?,?,?,?,?,?,?)",
                rows,
            )
            cursor = connection.execute(
                "SELECT fingerprint,series_pk FROM indicator_series"
            )
            series_pk_by_fingerprint = {
                str(row["fingerprint"]): int(row["series_pk"])
                for row in _cursor_rows(cursor, cursor.fetchall())
            }
            link_rows = sorted(
                (case_pk, series_pk_by_fingerprint[fingerprint])
                for case_pk, fingerprint in linked
            )
            connection.executemany(
                "INSERT INTO case_indicator_series(case_pk,series_pk) VALUES (?,?)",
                link_rows,
            )
        except sqlite3.IntegrityError as exc:
            self._fail()
            raise RunWriterValidationError(f"indicator metadata: {exc}") from exc
        except Exception:
            self._fail()
            raise

        self._indicator_series = {
            row[0]: dict(zip(INDICATOR_SERIES_COLUMNS[1:], row))
            for row in rows
        }
        for case_id, fingerprints in link_map.items():
            case_pk = int(self._cases[case_id]["case_pk"])
            for fingerprint in fingerprints:
                self._indicator_links.add(
                    (case_pk, series_pk_by_fingerprint[fingerprint])
                )

    def _ensure_indicator_tables(self, connection: sqlite3.Connection) -> None:
        present = _present_indicator_tables(connection)
        if present == set(INDICATOR_SERIES_TABLES):
            return
        if present:
            raise RunWriterValidationError(
                "indicator extension schema is incomplete: "
                f"{sorted(present)} present; both tables must exist"
            )
        for statement in INDICATOR_SERIES_TABLE_SQL:
            connection.execute(statement)

    # ---------------------------------------------------------------- observer
    def observer(self, case_id: str, strategy: Any = None) -> Callable[..., None]:
        self._ensure_initialized()
        case_id = _text(case_id, "observer case_id")
        if case_id not in self._cases:
            raise RunWriterValidationError(f"observer references unknown case {case_id!r}")
        if case_id in self._streams:
            raise RunWriterValidationError(f"observer already created for case {case_id!r}")
        if case_id in self._finished_cases:
            raise RunWriterValidationError(f"case {case_id!r} is already finished")
        stream = _CaseStream(self, case_id, strategy)
        self._streams[case_id] = stream

        def callback(
            timestamp: Any,
            prices: Any,
            portfolio_snapshot: Any,
            step_fills: Any,
            external_flow: Any,
            performance_index: Any,
            is_prestart: Any,
        ) -> None:
            try:
                stream.observe(
                    timestamp,
                    prices,
                    portfolio_snapshot,
                    step_fills,
                    external_flow,
                    performance_index,
                    is_prestart,
                )
            except Exception:
                self._fail()
                raise

        return callback

    # ------------------------------------------------------------ finish case
    def finish_case(self, case_id: str, result: Any, metrics: Mapping[str, Any]) -> None:
        connection = self._ensure_initialized()
        case_id = _text(case_id, "finish_case case_id")
        stream = self._streams.get(case_id)
        if stream is None:
            raise RunWriterValidationError(
                f"finish_case {case_id!r} has no observer stream"
            )
        if case_id in self._finished_cases:
            raise RunWriterValidationError(f"case {case_id!r} is already finished")
        try:
            stream.validate_result(result)
            metric_values, metrics_json = self._metric_values(metrics, stream)
            assignments = ", ".join(
                f"{column}=?" for column in _CASE_CORE_METRIC_COLUMNS
            )
            cursor = connection.execute(
                f"UPDATE cases SET {assignments}, metrics_json=? WHERE case_pk=?",
                (
                    *[metric_values[column] for column in _CASE_CORE_METRIC_COLUMNS],
                    metrics_json,
                    int(stream.case["case_pk"]),
                ),
            )
            if cursor.rowcount != 1:
                raise RunWriterValidationError(
                    f"case {case_id!r} was not updated exactly once"
                )
            stream.finished = True
            self._finished_cases.add(case_id)
        except Exception:
            self._fail()
            raise

    def _metric_values(
        self,
        metrics: Mapping[str, Any],
        stream: "_CaseStream",
    ) -> tuple[dict[str, float | None], str]:
        if isinstance(metrics, pd.Series):
            metrics = metrics.to_dict()
        if not isinstance(metrics, Mapping):
            raise RunWriterValidationError("metrics must be a mapping")
        if not metrics:
            raise RunWriterValidationError("metrics must not be empty")
        values: dict[str, float | None] = {}

        def read(*names: str) -> float | None:
            for name in names:
                if name not in metrics:
                    continue
                value = metrics[name]
                if _is_missing(value):
                    return None
                if isinstance(value, bool) or isinstance(value, str):
                    raise RunWriterValidationError(
                        f"metrics.{name} must be a number or null"
                    )
                try:
                    number = float(value)
                except (TypeError, ValueError) as exc:
                    raise RunWriterValidationError(
                        f"metrics.{name} must be a number or null"
                    ) from exc
                if not math.isfinite(number):
                    return None
                return number
            return None

        for column in _CASE_CORE_METRIC_COLUMNS:
            if column == "sharpe":
                values[column] = read("sharpe", "daily_sharpe")
            elif column == "volatility":
                values[column] = read("volatility", "daily_vol")
            elif column == "avg_exposure":
                values[column] = read("avg_exposure", "avg_actual_exposure")
            elif column == "turnover":
                values[column] = read("turnover", "annualized_turnover")
            elif column == "cost_total":
                values[column] = read("cost_total")
                if values[column] is None:
                    fee = read("fee_total")
                    slippage = read("slippage_total")
                    if fee is not None or slippage is not None:
                        values[column] = float(fee or 0.0) + float(slippage or 0.0)
                    else:
                        values[column] = stream.cost_total
            else:
                values[column] = read(column)
        max_drawdown = values["max_drawdown"]
        if max_drawdown is not None and max_drawdown > 0:
            raise RunWriterValidationError(
                "metrics.max_drawdown must be negative or zero"
            )
        if values["cost_total"] is not None and values["cost_total"] < 0:
            raise RunWriterValidationError("metrics.cost_total must be non-negative")

        parameters = _json_mapping(
            stream.case["parameters_json"],
            f"cases[{stream.case_id}].parameters_json",
        )
        additional: dict[str, Any] = {}
        for key, value in metrics.items():
            if not isinstance(key, str):
                raise RunWriterValidationError("metrics keys must be strings")
            if key in _CASE_STRUCTURED_METRIC_KEYS:
                continue
            if key in parameters:
                try:
                    if _jsonable(value, f"metrics.{key}") == _jsonable(
                        parameters[key], f"parameters_json.{key}"
                    ):
                        continue
                except RunWriterValidationError:
                    pass
            if key in {"strategy", "case_label"} and value == stream.case["label"]:
                continue
            additional[key] = value
        metrics_json = _json_text(
            additional,
            f"cases[{stream.case_id}].metrics_json",
            nonfinite_null=True,
        )
        return values, metrics_json

    # ---------------------------------------------------------------- finish
    def finish(self) -> Path:
        if self._finished:
            return self.db_path
        connection = self._ensure_active()
        if not self._initialized:
            raise RunWriterError("cannot finish a writer that was never initialized")
        if not self._cases:
            raise RunWriterValidationError("run contains no cases")
        missing = sorted(set(self._cases) - self._finished_cases)
        if missing:
            raise RunWriterValidationError(
                f"finish_case missing for cases: {', '.join(missing[:5])}"
                + (" ..." if len(missing) > 5 else "")
            )
        try:
            self._validate_database()
            connection.execute("COMMIT")
        except Exception:
            self._fail()
            raise
        try:
            connection.close()
        finally:
            self._connection = None
            self._closed = True
        if self.db_path.exists():
            self._temp_path.unlink(missing_ok=True)
            raise RunWriterConflictError(
                f"destination database appeared before commit and will not be overwritten: {self.db_path}"
            )
        os.replace(self._temp_path, self.db_path)
        self._finished = True
        return self.db_path

    def _validate_database(self) -> None:
        connection = self._ensure_open()
        fk_rows = connection.execute("PRAGMA foreign_key_check").fetchall()
        if fk_rows:
            raise RunWriterValidationError(
                f"foreign_key_check returned {len(fk_rows)} violation(s); first: {fk_rows[0]}"
            )
        integrity = connection.execute("PRAGMA integrity_check").fetchone()
        if integrity is None or integrity[0] != "ok":
            raise RunWriterValidationError(
                f"integrity_check failed: {None if integrity is None else integrity[0]}"
            )
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if version != SCHEMA_VERSION:
            raise RunWriterValidationError(
                f"user_version is {version}, expected {SCHEMA_VERSION}"
            )
        views = int(
            connection.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='view'"
            ).fetchone()[0]
        )
        if views:
            raise RunWriterValidationError(f"run database contains {views} view(s)")
        forbidden_tables = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
            if row[0] in _FORBIDDEN_RUN_TABLES
        ]
        if forbidden_tables:
            raise RunWriterValidationError(
                f"run database contains legacy tables: {forbidden_tables}"
            )
        indexes = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='index' "
                "AND name NOT LIKE 'sqlite_autoindex%'"
            ).fetchall()
        }
        missing_indexes = sorted(_REQUIRED_INDEXES - indexes)
        if missing_indexes:
            raise RunWriterValidationError(
                f"run database is missing required indexes: {missing_indexes}"
            )
        forbidden_indexes = sorted(indexes & _FORBIDDEN_RUN_INDEXES)
        if forbidden_indexes:
            raise RunWriterValidationError(
                f"run database contains legacy/duplicate indexes: {forbidden_indexes}"
            )
        self._validate_integer_identity(connection)
        case_pks = {int(case["case_pk"]) for case in self._cases.values()}
        for case in self._cases.values():
            self._validate_case_database(connection, case)
        benchmark_rows = connection.execute(
            "SELECT case_pk, benchmark_case_pk FROM case_benchmarks"
        ).fetchall()
        for case_pk, benchmark_case_pk in benchmark_rows:
            if case_pk not in case_pks:
                raise RunWriterValidationError(
                    "case_benchmarks references a case outside this run"
                )
            if benchmark_case_pk not in case_pks:
                raise RunWriterValidationError(
                    "case_benchmarks references a benchmark case outside this run"
                )
            if case_pk == benchmark_case_pk:
                raise RunWriterValidationError("a case cannot benchmark itself")
        self._validate_indicator_database(connection)

    def _validate_indicator_database(
        self, connection: sqlite3.Connection
    ) -> None:
        present = _present_indicator_tables(connection)
        if not present:
            return
        if present != set(INDICATOR_SERIES_TABLES):
            raise RunWriterValidationError(
                "indicator extension schema is incomplete: "
                f"{sorted(present)} present; both tables must exist"
            )
        expected_columns = {
            "indicator_series": INDICATOR_SERIES_COLUMNS,
            "case_indicator_series": CASE_INDICATOR_SERIES_COLUMNS,
        }
        for table, columns in expected_columns.items():
            info = connection.execute(f"PRAGMA table_info({table})").fetchall()
            names = tuple(str(row[1]) for row in info)
            if names != columns:
                raise RunWriterValidationError(
                    f"{table} columns differ from the approved DDL: {names}"
                )
        series_count = int(
            connection.execute("SELECT COUNT(*) FROM indicator_series").fetchone()[0]
        )
        link_count = int(
            connection.execute(
                "SELECT COUNT(*) FROM case_indicator_series"
            ).fetchone()[0]
        )
        if series_count == 0 or link_count == 0:
            raise RunWriterValidationError(
                "unused indicator extension tables are forbidden"
            )
        orphans = int(
            connection.execute(
                "SELECT COUNT(*) FROM indicator_series s WHERE NOT EXISTS ("
                "SELECT 1 FROM case_indicator_series l WHERE l.series_pk=s.series_pk)"
            ).fetchone()[0]
        )
        if orphans:
            raise RunWriterValidationError(
                f"{orphans} indicator series have no case link"
            )
        try:
            from backtest_lab.strategies.gold_trend_research.indicator_methods import (
                IndicatorMethodError,
                IndicatorSeriesMetadata,
                method_definition,
                normalize_parameters,
                parse_algorithm_version,
            )

            cursor = connection.execute(
                "SELECT s.fingerprint,a.asset_id,s.indicator_name,s.parameters_json,"
                "s.input_hash,s.warmup_start,s.calculation_start,s.calculation_end,"
                "s.algorithm_version,a.price_basis "
                "FROM indicator_series s JOIN assets a USING(asset_pk) "
                "ORDER BY s.series_pk"
            )
            rows = _cursor_rows(cursor, cursor.fetchall())
            dimensions: set[tuple[Any, ...]] = set()
            for row in rows:
                fingerprint = str(row["fingerprint"])
                try:
                    metadata = IndicatorSeriesMetadata.from_row(row)
                    normalized = normalize_parameters(
                        metadata.indicator_name, metadata.parameters
                    )
                    if dict(metadata.parameters) != normalized:
                        raise IndicatorMethodError(
                            "parameters are not the approved normalization"
                        )
                    if metadata.canonical_fingerprint() != fingerprint:
                        raise IndicatorMethodError(
                            "fingerprint does not match recorded dimensions"
                        )
                except IndicatorMethodError as exc:
                    raise RunWriterValidationError(
                        f"indicator_series {fingerprint}: {exc}"
                    ) from exc
                if not (
                    metadata.warmup_start
                    <= metadata.calculation_start
                    <= metadata.calculation_end
                ):
                    raise RunWriterValidationError(
                        f"indicator_series {fingerprint}: inconsistent windows"
                    )
                dimensions.add(
                    (
                        row["asset_id"],
                        metadata.indicator_name,
                        metadata.parameters_json,
                        metadata.input_hash,
                        metadata.warmup_start,
                        metadata.calculation_start,
                        metadata.calculation_end,
                        metadata.algorithm_version,
                    )
                )
            if len(dimensions) != series_count:
                raise RunWriterValidationError(
                    "identical indicator dimensions must share exactly one row"
                )
        except RunWriterValidationError:
            raise
        except Exception as exc:
            raise RunWriterValidationError(
                f"indicator metadata validation failed: {exc}"
            ) from exc

    def _validate_integer_identity(self, connection: sqlite3.Connection) -> None:
        for table, column in (("cases", "case_pk"), ("assets", "asset_pk")):
            info = connection.execute(f"PRAGMA table_info({table})").fetchall()
            primary = [(row[1], row[2]) for row in info if row[5]]
            if primary != [(column, "INTEGER")]:
                raise RunWriterValidationError(
                    f"{table} primary key must be INTEGER {column}, got {primary}"
                )
        holding_columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(asset_holdings)").fetchall()
        }
        if holding_columns != _EXPECTED_HOLDING_COLUMNS:
            missing = sorted(_EXPECTED_HOLDING_COLUMNS - holding_columns)
            extra = sorted(holding_columns - _EXPECTED_HOLDING_COLUMNS)
            raise RunWriterValidationError(
                "asset_holdings has non-approved columns "
                f"(missing={missing}, extra={extra})"
            )
        for table, column in _INTEGER_REFERENCE_COLUMNS:
            bad = int(
                connection.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE typeof({column})<>'integer'"
                ).fetchone()[0]
            )
            if bad:
                raise RunWriterValidationError(
                    f"{table}.{column} contains {bad} non-INTEGER reference(s)"
                )
        bad_nullable_link = int(
            connection.execute(
                "SELECT COUNT(*) FROM fills WHERE decision_id IS NOT NULL "
                "AND typeof(decision_id)<>'integer'"
            ).fetchone()[0]
        )
        if bad_nullable_link:
            raise RunWriterValidationError(
                f"fills.decision_id contains {bad_nullable_link} non-INTEGER link(s)"
            )

    def _validate_case_database(
        self,
        connection: sqlite3.Connection,
        case: Mapping[str, Any],
    ) -> None:
        case_id = str(case["case_id"])
        case_pk = int(case["case_pk"])
        initial_cash = float(case["initial_cash"])
        initial_performance = float(case["initial_performance"])
        prestart_count = int(
            connection.execute(
                "SELECT COUNT(*) FROM case_state WHERE case_pk=? AND is_prestart=1",
                (case_pk,),
            ).fetchone()[0]
        )
        if prestart_count != 1:
            raise RunWriterValidationError(
                f"{case_id}: expected exactly one prestart state row, got {prestart_count}"
            )
        prestart = connection.execute(
            "SELECT timestamp,is_prestart,nav,cash,performance_index,external_flow,"
            "actual_exposure,target_exposure FROM case_state "
            "WHERE case_pk=? AND is_prestart=1",
            (case_pk,),
        ).fetchone()
        if prestart is None:
            raise RunWriterValidationError(f"{case_id}: missing prestart state")
        prestart_timestamp, _, nav, cash, performance, flow, exposure, target = prestart
        if not _close_enough(float(nav), initial_cash) or not _close_enough(
            float(cash), initial_cash
        ):
            raise RunWriterValidationError(
                f"{case_id}: prestart NAV/cash must equal initial_cash"
            )
        if not _close_enough(float(performance), initial_performance):
            raise RunWriterValidationError(
                f"{case_id}: prestart performance_index must equal initial_performance"
            )
        if float(flow) != 0.0 or float(exposure) != 0.0 or target is not None:
            raise RunWriterValidationError(
                f"{case_id}: prestart flow/exposure must be zero and target_exposure NULL"
            )
        prestart_holdings = int(
            connection.execute(
                "SELECT COUNT(*) FROM asset_holdings h JOIN case_state s "
                "ON s.case_pk=h.case_pk AND s.timestamp=h.timestamp "
                "WHERE h.case_pk=? AND s.is_prestart=1",
                (case_pk,),
            ).fetchone()[0]
        )
        if prestart_holdings:
            raise RunWriterValidationError(
                f"{case_id}: prestart rows must not have holdings"
            )
        daily_count = int(
            connection.execute(
                "SELECT COUNT(*) FROM case_state WHERE case_pk=? AND is_prestart=0",
                (case_pk,),
            ).fetchone()[0]
        )
        if daily_count < 1:
            raise RunWriterValidationError(f"{case_id}: no post-start state rows")
        timestamps = [
            row[0]
            for row in connection.execute(
                "SELECT timestamp FROM case_state WHERE case_pk=? ORDER BY timestamp",
                (case_pk,),
            ).fetchall()
        ]
        daily_timestamps = [
            value for value in timestamps if value != prestart_timestamp
        ]
        if not daily_timestamps:
            raise RunWriterValidationError(f"{case_id}: no active state timestamps")
        basis = _timestamp_basis(daily_timestamps[0])
        if any(_timestamp_basis(value) != basis for value in daily_timestamps):
            raise RunWriterValidationError(
                f"{case_id}: mixed date and datetime timestamp bases"
            )
        if timestamps[0] != prestart_timestamp:
            raise RunWriterValidationError(
                f"{case_id}: prestart state is not the first state timestamp"
            )
        state_rows = connection.execute(
            "SELECT s.timestamp,s.nav,s.cash,s.actual_exposure,s.target_exposure,"
            "COALESCE(SUM(h.market_value),0),COALESCE(SUM(h.actual_weight),0),"
            "COUNT(h.asset_pk) "
            "FROM case_state s LEFT JOIN asset_holdings h "
            "ON h.case_pk=s.case_pk AND h.timestamp=s.timestamp "
            "WHERE s.case_pk=? GROUP BY s.timestamp ORDER BY s.timestamp",
            (case_pk,),
        ).fetchall()
        for (timestamp, nav, cash, exposure, target, market_value,
             weight_sum, holding_count) in state_rows:
            nav_f = float(nav)
            if not _close_enough(float(cash) + float(market_value), nav_f):
                raise RunWriterValidationError(
                    f"{case_id}/{timestamp}: NAV does not equal cash + sum(market_value)"
                )
            if not _close_enough(float(exposure), float(weight_sum), abs_=1e-12):
                raise RunWriterValidationError(
                    f"{case_id}/{timestamp}: actual_exposure does not equal holdings weight sum"
                )
            if holding_count and nav_f <= 0:
                raise RunWriterValidationError(
                    f"{case_id}/{timestamp}: NAV must be positive with holdings"
                )
        holding_violations = int(
            connection.execute(
                "SELECT COUNT(*) FROM asset_holdings h "
                "JOIN case_state s ON s.case_pk=h.case_pk AND s.timestamp=h.timestamp "
                "LEFT JOIN input_prices p ON p.asset_pk=h.asset_pk "
                "AND p.timestamp=h.timestamp "
                "WHERE h.case_pk=? AND ("
                "h.quantity=0 "
                "OR ABS(h.market_value - h.quantity*COALESCE("
                "h.valuation_price_override,p.close)) "
                "> 1e-6 + 1e-9*ABS(h.market_value) "
                "OR ABS(h.actual_weight - (h.market_value / s.nav)) > 1e-12 "
                "OR (h.valuation_price_override IS NULL AND p.close IS NULL) "
                "OR (h.valuation_price_override IS NOT NULL AND p.close IS NOT NULL "
                "AND ABS(h.valuation_price_override - p.close) "
                "<= 1e-9 + 1e-12*ABS(p.close))"
                ")",
                (case_pk,),
            ).fetchone()[0]
        )
        if holding_violations:
            raise RunWriterValidationError(
                f"{case_id}: {holding_violations} sparse holding row(s) fail "
                "valuation/accounting/override rules"
            )
        non_trade_holdings = int(
            connection.execute(
                "SELECT COUNT(*) FROM asset_holdings h WHERE h.case_pk=? "
                "AND NOT EXISTS (SELECT 1 FROM case_assets ca "
                "WHERE ca.case_pk=h.case_pk AND ca.asset_pk=h.asset_pk "
                "AND ca.role='trade')",
                (case_pk,),
            ).fetchone()[0]
        )
        if non_trade_holdings:
            raise RunWriterValidationError(
                f"{case_id}: holdings include assets without a trade role"
            )
        non_trade_targets = int(
            connection.execute(
                "SELECT COUNT(*) FROM decision_targets t WHERE t.case_pk=? "
                "AND NOT EXISTS (SELECT 1 FROM case_assets ca "
                "WHERE ca.case_pk=t.case_pk AND ca.asset_pk=t.asset_pk "
                "AND ca.role='trade')",
                (case_pk,),
            ).fetchone()[0]
        )
        if non_trade_targets:
            raise RunWriterValidationError(
                f"{case_id}: decision_targets include assets without a trade role"
            )
        bad_target_weights = int(
            connection.execute(
                "SELECT COUNT(*) FROM decision_targets WHERE case_pk=? "
                "AND (target_weight<0 OR target_weight>1)",
                (case_pk,),
            ).fetchone()[0]
        )
        if bad_target_weights:
            raise RunWriterValidationError(
                f"{case_id}: decision_targets weight outside [0,1]"
            )
        non_trade_fills = int(
            connection.execute(
                "SELECT COUNT(*) FROM fills f WHERE f.case_pk=? "
                "AND NOT EXISTS (SELECT 1 FROM case_assets ca "
                "WHERE ca.case_pk=f.case_pk AND ca.asset_pk=f.asset_pk "
                "AND ca.role='trade')",
                (case_pk,),
            ).fetchone()[0]
        )
        if non_trade_fills:
            raise RunWriterValidationError(
                f"{case_id}: fills include assets without a trade role"
            )
        missing_decision_time = connection.execute(
            "SELECT COUNT(*) FROM decisions d LEFT JOIN case_state s "
            "ON s.case_pk=d.case_pk AND s.timestamp=d.timestamp "
            "WHERE d.case_pk=? AND s.case_pk IS NULL",
            (case_pk,),
        ).fetchone()[0]
        if missing_decision_time:
            raise RunWriterValidationError(
                f"{case_id}: decisions exist outside recorded state timestamps"
            )
        missing_fill_time = connection.execute(
            "SELECT COUNT(*) FROM fills f LEFT JOIN case_state s "
            "ON s.case_pk=f.case_pk AND s.timestamp=f.timestamp "
            "WHERE f.case_pk=? AND s.case_pk IS NULL",
            (case_pk,),
        ).fetchone()[0]
        if missing_fill_time:
            raise RunWriterValidationError(
                f"{case_id}: fills exist outside recorded state timestamps"
            )
        self._validate_decision_asof(connection, case_id, case_pk, state_rows)

    def _validate_decision_asof(
        self,
        connection: sqlite3.Connection,
        case_id: str,
        case_pk: int,
        state_rows: Sequence[Sequence[Any]],
    ) -> None:
        decision_rows = connection.execute(
            "SELECT timestamp,decision_id,target_exposure FROM decisions "
            "WHERE case_pk=? ORDER BY timestamp,decision_id",
            (case_pk,),
        ).fetchall()
        target_rows = connection.execute(
            "SELECT decision_id,asset_pk,target_weight FROM decision_targets "
            "WHERE case_pk=? ORDER BY decision_id,asset_pk",
            (case_pk,),
        ).fetchall()
        targets_by_decision: dict[int, list[tuple[int, float]]] = {}
        for decision_id, asset_pk, weight in target_rows:
            targets_by_decision.setdefault(int(decision_id), []).append(
                (int(asset_pk), float(weight))
            )
        current: dict[int, float] = {}
        decision_index = 0
        for state in state_rows:
            timestamp = str(state[0])
            state_target = state[4]
            while (
                decision_index < len(decision_rows)
                and str(decision_rows[decision_index][0]) <= timestamp
            ):
                _, decision_id, decision_target = decision_rows[decision_index]
                for asset_pk, weight in targets_by_decision.get(
                    int(decision_id), []
                ):
                    current[asset_pk] = weight
                aggregate = sum(current.values()) if current else None
                if decision_target is None:
                    if aggregate is not None:
                        raise RunWriterValidationError(
                            f"{case_id}: decision {decision_id} has target_exposure "
                            "NULL but as-of decision targets exist"
                        )
                elif aggregate is None or not _close_enough(
                    float(decision_target), float(aggregate),
                    rel=1e-12, abs_=1e-12,
                ):
                    raise RunWriterValidationError(
                        f"{case_id}: decision {decision_id} target_exposure does not "
                        "match its as-of decision targets"
                    )
                decision_index += 1
            aggregate = sum(current.values()) if current else None
            if state_target is None:
                if aggregate is not None:
                    raise RunWriterValidationError(
                        f"{case_id}/{timestamp}: state target_exposure NULL but "
                        "as-of decision targets exist"
                    )
            elif aggregate is None or not _close_enough(
                float(state_target), float(aggregate), rel=1e-12, abs_=1e-12
            ):
                raise RunWriterValidationError(
                    f"{case_id}/{timestamp}: state target_exposure does not match "
                    "as-of decision targets"
                )
        if decision_index != len(decision_rows):
            raise RunWriterValidationError(
                f"{case_id}: decisions exist after the final recorded state"
            )


class _CaseStream:
    """One case's observer state: prestart plus post-fill/post-flow valuations."""

    def __init__(self, writer: RunWriter, case_id: str, strategy: Any) -> None:
        self.writer = writer
        self.case_id = case_id
        self.case = writer._cases[case_id]
        self.case_pk = int(self.case["case_pk"])
        self.strategy = strategy
        self.initial_cash = float(self.case["initial_cash"])
        self.initial_performance = float(self.case["initial_performance"])
        self.roles: dict[str, set[str]] = {}
        self.trade_assets: list[str] = []
        for item in writer._case_assets[case_id]:
            asset_id = item["asset_id"]
            self.roles.setdefault(asset_id, set()).add(item["role"])
            if item["role"] == "trade" and asset_id not in self.trade_assets:
                self.trade_assets.append(asset_id)
        self.targets: dict[str, float] = {}
        self.decision_id = 0
        self.fill_id = 0
        self.decisions_seen = 0
        self.decision_count = 0
        self.fill_count = 0
        self.daily_state_count = 0
        self.cost_total = 0.0
        self.prestart_done = False
        self.observed = False
        self.finished = False
        self.last_timestamp: str | None = None
        self.timestamp_basis: str | None = None
        self.last_state: dict[str, Any] | None = None
        self.last_quantities: dict[str, float] = {}
        self.last_performance: float | None = None
        self.last_nav: float | None = None
        self.last_cash: float | None = None

    # -------------------------------------------------------------- utilities
    def _strategy_decisions(self) -> list[dict[str, Any]]:
        if self.strategy is None:
            return []
        decisions = getattr(self.strategy, "decisions", None)
        if decisions is None:
            return []
        if isinstance(decisions, pd.DataFrame):
            return decisions.to_dict("records")
        if isinstance(decisions, (str, bytes)):
            raise RunWriterValidationError(
                f"{self.case_id}: strategy.decisions must be a sequence"
            )
        try:
            return list(decisions)
        except TypeError as exc:
            raise RunWriterValidationError(
                f"{self.case_id}: strategy.decisions must be a sequence"
            ) from exc

    def _strategy_symbol(self) -> str | None:
        if self.strategy is None:
            return None
        symbol = getattr(self.strategy, "symbol", None)
        if symbol is None:
            return None
        if not isinstance(symbol, str) or not symbol.strip():
            raise RunWriterValidationError(
                f"{self.case_id}: strategy.symbol must be a non-empty string"
            )
        return symbol.strip()

    def _resolve_asset(self, key: Any, field: str, *, require_trade: bool) -> str:
        if not isinstance(key, str) or not key.strip():
            raise RunWriterValidationError(
                f"{self.case_id}: {field} asset must be a string"
            )
        candidate = key.strip()
        if candidate in self.roles:
            asset_id = candidate
        else:
            global_matches = self.writer._assets_by_symbol.get(candidate, [])
            matches = [
                asset_id for asset_id in global_matches if asset_id in self.roles
            ]
            if not matches:
                raise RunWriterValidationError(
                    f"{self.case_id}: {field} references unregistered asset {candidate!r}"
                )
            if len(matches) > 1:
                raise RunWriterValidationError(
                    f"{self.case_id}: {field} symbol {candidate!r} is ambiguous; use asset_id"
                )
            asset_id = matches[0]
        if asset_id not in self.roles:
            raise RunWriterValidationError(
                f"{self.case_id}: asset {asset_id!r} is not registered for this case"
            )
        if require_trade and "trade" not in self.roles[asset_id]:
            raise RunWriterValidationError(
                f"{self.case_id}: asset {asset_id!r} has no trade role"
            )
        return asset_id

    def _decision_targets(self, decision: Mapping[str, Any]) -> dict[str, float]:
        payload: Any = None
        for key in ("targets", "target_weights", "decision_targets"):
            if key in decision and decision[key] is not None:
                payload = decision[key]
                break
        if payload is None:
            symbol = self._strategy_symbol()
            if symbol is None and len(self.trade_assets) == 1:
                symbol = self.trade_assets[0]
            if symbol is not None:
                for key in ("new_target", "target_weight", "target"):
                    if decision.get(key) is not None:
                        payload = {symbol: decision[key]}
                        break
        if payload is None:
            return {}
        if isinstance(payload, pd.Series):
            payload = payload.to_dict()
        if not isinstance(payload, Mapping):
            raise RunWriterValidationError(
                f"{self.case_id}: decision targets must be a mapping"
            )
        targets: dict[str, float] = {}
        for key, value in payload.items():
            asset_id = self._resolve_asset(key, "decision target", require_trade=True)
            weight = float(
                _finite(
                    value,
                    f"{self.case_id}: decision target for {asset_id}",
                    nonnegative=True,
                )
            )
            if weight > 1.0 + 1e-12:
                raise RunWriterValidationError(
                    f"{self.case_id}: target_weight for {asset_id} exceeds 1"
                )
            if asset_id in targets:
                raise RunWriterValidationError(
                    f"{self.case_id}: duplicate decision target for {asset_id}"
                )
            targets[asset_id] = weight
        return targets

    def _snapshot(self, portfolio_snapshot: Any) -> tuple[float, dict[str, float]]:
        if portfolio_snapshot is None:
            raise RunWriterValidationError(f"{self.case_id}: portfolio_snapshot is None")
        cash = float(
            _finite(
                _attribute(portfolio_snapshot, "cash", "portfolio_snapshot"),
                f"{self.case_id}: portfolio cash",
            )
        )
        positions = _attribute(portfolio_snapshot, "positions", "portfolio_snapshot")
        if not isinstance(positions, Mapping):
            raise RunWriterValidationError(
                f"{self.case_id}: portfolio positions must be a mapping"
            )
        quantities: dict[str, float] = {}
        for symbol, value in positions.items():
            name = _text(symbol, f"{self.case_id}: portfolio position symbol")
            quantity = float(_finite(value, f"{self.case_id}: position {name}"))
            if quantity != 0.0:
                quantities[name] = quantity
        return cash, quantities

    def _prices(self, prices: Any) -> dict[str, float]:
        if isinstance(prices, pd.Series):
            items = prices.items()
        elif isinstance(prices, Mapping):
            items = prices.items()
        else:
            raise RunWriterValidationError(
                f"{self.case_id}: prices must be a mapping of symbol to price"
            )
        result: dict[str, float] = {}
        for symbol, value in items:
            name = _text(symbol, f"{self.case_id}: price symbol")
            result[name] = float(
                _finite(value, f"{self.case_id}: price for {name}", positive=True)
            )
        if not result:
            raise RunWriterValidationError(f"{self.case_id}: prices must not be empty")
        return result

    def _fills(self, step_fills: Any) -> list[Any]:
        if step_fills is None:
            return []
        if isinstance(step_fills, pd.DataFrame):
            return list(step_fills.to_dict("records"))
        if isinstance(step_fills, (str, bytes, Mapping)):
            raise RunWriterValidationError(
                f"{self.case_id}: step_fills must be a sequence"
            )
        try:
            return list(step_fills)
        except TypeError as exc:
            raise RunWriterValidationError(
                f"{self.case_id}: step_fills must be a sequence"
            ) from exc

    def _normalize_fill(self, fill: Any, timestamp: str) -> dict[str, Any]:
        if isinstance(fill, Mapping) or isinstance(fill, pd.Series):
            row = _row_mapping(fill, f"{self.case_id}: fill")
        else:
            row = {
                "timestamp": getattr(fill, "timestamp", None),
                "symbol": getattr(fill, "symbol", None),
                "side": getattr(fill, "side", None),
                "quantity": getattr(fill, "quantity", None),
                "reference_price": getattr(fill, "reference_price", None),
                "fill_price": getattr(fill, "fill_price", None),
                "fee": getattr(fill, "fee", None),
            }
        fill_timestamp = _timestamp_text(
            row.get("timestamp"), f"{self.case_id}: fill timestamp"
        )
        if fill_timestamp != timestamp:
            raise RunWriterValidationError(
                f"{self.case_id}: fill timestamp {fill_timestamp} does not match state {timestamp}"
            )
        symbol = row.get("symbol")
        if _is_missing(symbol):
            symbol = row.get("asset_id")
        asset_id = self._resolve_asset(symbol, "fill", require_trade=True)
        side = _text(row.get("side"), f"{self.case_id}: fill side").lower()
        if side not in {"buy", "sell"}:
            raise RunWriterValidationError(f"{self.case_id}: invalid fill side {side!r}")
        quantity = float(
            _finite(row.get("quantity"), f"{self.case_id}: fill quantity", positive=True)
        )
        reference_price = float(
            _finite(
                row.get("reference_price"),
                f"{self.case_id}: fill reference_price",
                positive=True,
            )
        )
        fill_price = float(
            _finite(
                row.get("fill_price"),
                f"{self.case_id}: fill fill_price",
                positive=True,
            )
        )
        fee_value = row.get("fee", 0.0)
        fee = float(
            _finite(fee_value, f"{self.case_id}: fill fee", nonnegative=True)
            if not _is_missing(fee_value)
            else 0.0
        )
        notional = fill_price * quantity
        slippage = abs(fill_price - reference_price) * quantity
        supplied_notional = row.get("notional")
        if not _is_missing(supplied_notional):
            supplied = float(
                _finite(supplied_notional, f"{self.case_id}: fill notional")
            )
            if not _close_enough(supplied, notional, abs_=1e-9):
                raise RunWriterValidationError(
                    f"{self.case_id}: fill notional does not equal fill_price*quantity"
                )
            notional = supplied
        supplied_slippage = row.get("slippage")
        if not _is_missing(supplied_slippage):
            slippage = float(
                _finite(
                    supplied_slippage,
                    f"{self.case_id}: fill slippage",
                    nonnegative=True,
                )
            )
        cost = fee + slippage
        supplied_cost = row.get("cost")
        if not _is_missing(supplied_cost):
            cost = float(
                _finite(supplied_cost, f"{self.case_id}: fill cost", nonnegative=True)
            )
            if not _close_enough(cost, fee + slippage, abs_=1e-9):
                raise RunWriterValidationError(
                    f"{self.case_id}: fill cost does not equal fee+slippage"
                )
        return {
            "asset_id": asset_id,
            "side": side,
            "quantity": quantity,
            "reference_price": reference_price,
            "fill_price": fill_price,
            "notional": notional,
            "fee": fee,
            "slippage": slippage,
            "cost": cost,
        }

    # -------------------------------------------------------------- observation
    def observe(
        self,
        timestamp: Any,
        prices: Any,
        portfolio_snapshot: Any,
        step_fills: Any,
        external_flow: Any,
        performance_index: Any,
        is_prestart: Any,
    ) -> None:
        if self.finished:
            raise RunWriterValidationError(
                f"{self.case_id}: observation after finish_case"
            )
        if isinstance(is_prestart, bool):
            prestart = is_prestart
        elif isinstance(is_prestart, int) and is_prestart in (0, 1):
            prestart = bool(is_prestart)
        else:
            raise RunWriterValidationError(
                f"{self.case_id}: is_prestart must be a bool"
            )
        stamp = _timestamp_text(timestamp, f"{self.case_id}: state timestamp")
        if not prestart:
            basis = _timestamp_basis(stamp)
            if self.timestamp_basis is None:
                self.timestamp_basis = basis
            elif basis != self.timestamp_basis:
                raise RunWriterValidationError(
                    f"{self.case_id}: mixed date and datetime state timestamps"
                )
        if self.last_timestamp is not None and stamp <= self.last_timestamp:
            raise RunWriterValidationError(
                f"{self.case_id}: state timestamps must be strictly increasing"
            )
        if not self.prestart_done and not prestart:
            raise RunWriterValidationError(
                f"{self.case_id}: first observer call must be prestart"
            )
        if self.prestart_done and prestart:
            raise RunWriterValidationError(
                f"{self.case_id}: prestart observer called more than once"
            )
        cash, quantities = self._snapshot(portfolio_snapshot)
        price_map = {} if prestart else self._prices(prices)
        flow_value = _finite(
            external_flow,
            f"{self.case_id}: external_flow",
            allow_none=True,
        )
        flow = 0.0 if flow_value is None else float(flow_value)
        performance = float(
            _finite(
                performance_index,
                f"{self.case_id}: performance_index",
                positive=True,
            )
        )
        fill_rows = self._fills(step_fills)

        if prestart:
            if fill_rows:
                raise RunWriterValidationError(
                    f"{self.case_id}: prestart must not contain fills"
                )
            if quantities:
                raise RunWriterValidationError(
                    f"{self.case_id}: prestart must not contain positions"
                )
            if not _close_enough(cash, self.initial_cash):
                raise RunWriterValidationError(
                    f"{self.case_id}: prestart cash must equal initial_cash"
                )
            if flow != 0.0:
                raise RunWriterValidationError(
                    f"{self.case_id}: prestart external_flow must be 0"
                )
            if not _close_enough(performance, self.initial_performance):
                raise RunWriterValidationError(
                    f"{self.case_id}: prestart performance_index must equal initial_performance"
                )
            self._insert_state(
                stamp,
                nav=self.initial_cash,
                cash=self.initial_cash,
                performance=self.initial_performance,
                flow=0.0,
                exposure=0.0,
                target=None,
                is_prestart=True,
            )
            self.prestart_done = True
            self.observed = True
            self.last_timestamp = stamp
            self.last_state = {
                "timestamp": stamp,
                "nav": self.initial_cash,
                "cash": self.initial_cash,
                "performance": self.initial_performance,
            }
            self.last_performance = self.initial_performance
            self.last_nav = self.initial_cash
            self.last_cash = self.initial_cash
            self.last_quantities = {}
            return

        # ---------------------------------------------------------- trade state
        new_decisions = self._strategy_decisions()
        if len(new_decisions) < self.decisions_seen:
            raise RunWriterValidationError(
                f"{self.case_id}: strategy.decisions was truncated"
            )
        step_decisions = new_decisions[self.decisions_seen:]
        for record in step_decisions:
            if not isinstance(record, Mapping):
                raise RunWriterValidationError(
                    f"{self.case_id}: strategy decision must be a mapping"
                )
            decision_stamp = _timestamp_text(
                record.get("timestamp"), f"{self.case_id}: decision timestamp"
            )
            if decision_stamp != stamp:
                raise RunWriterValidationError(
                    f"{self.case_id}: decision timestamp {decision_stamp} "
                    f"does not match state {stamp}"
                )

        # Accounting: Runtime positions plus the supplied prices define NAV.
        computed_nav = cash
        for symbol, quantity in quantities.items():
            if symbol not in price_map:
                raise RunWriterValidationError(
                    f"{self.case_id}: missing valuation price for held {symbol}"
                )
            computed_nav += quantity * price_map[symbol]
        observed_nav = _finite(
            _attribute(portfolio_snapshot, "nav", "portfolio_snapshot")
            if isinstance(portfolio_snapshot, Mapping) and "nav" in portfolio_snapshot
            else computed_nav,
            f"{self.case_id}: NAV",
            positive=True,
        )
        if not _close_enough(float(observed_nav), computed_nav):
            raise RunWriterValidationError(
                f"{self.case_id}: NAV {observed_nav} does not equal "
                f"cash + holdings value {computed_nav}"
            )
        nav = float(observed_nav)

        pending_targets = dict(self.targets)
        for record in step_decisions:
            pending_targets.update(self._decision_targets(record))
        target_exposure = (
            sum(pending_targets.values()) if pending_targets else None
        )

        holdings: dict[str, dict[str, Any]] = {}
        for symbol, quantity in quantities.items():
            asset_id = self._resolve_asset(
                symbol, "held position", require_trade=True
            )
            price = price_map[symbol]
            asset_pk = int(self.writer._assets[asset_id]["asset_pk"])
            input_close = self.writer._input_close.get((asset_pk, stamp))
            override: float | None
            if input_close is None or not _close_enough(
                price,
                input_close,
                rel=_PRICE_EQUAL_REL,
                abs_=_PRICE_EQUAL_ABS,
            ):
                override = price
            else:
                override = None
            market_value = quantity * price
            holdings[asset_id] = {
                "asset_pk": asset_pk,
                "quantity": quantity,
                "market_value": market_value,
                "actual_weight": market_value / nav,
                "valuation_price_override": override,
            }

        total_market_value = sum(
            item["market_value"] for item in holdings.values()
        )
        actual_exposure = total_market_value / nav

        self._insert_state(
            stamp,
            nav=nav,
            cash=cash,
            performance=performance,
            flow=flow,
            exposure=actual_exposure,
            target=target_exposure,
            is_prestart=False,
        )
        self._insert_holdings(stamp, holdings)
        step_decision_ids = self._insert_decisions(stamp, step_decisions)
        self._insert_fills(
            stamp, fill_rows, step_decisions, step_decision_ids
        )

        self.observed = True
        self.daily_state_count += 1
        self.last_timestamp = stamp
        self.last_performance = performance
        self.last_nav = nav
        self.last_cash = cash
        self.last_quantities = dict(quantities)
        self.last_state = {
            "timestamp": stamp,
            "nav": nav,
            "cash": cash,
            "performance": performance,
        }

    def _insert_state(
        self,
        timestamp: str,
        *,
        nav: float,
        cash: float,
        performance: float,
        flow: float,
        exposure: float,
        target: float | None,
        is_prestart: bool,
    ) -> None:
        try:
            self.writer._connection.execute(
                "INSERT INTO case_state("
                "case_pk,timestamp,is_prestart,nav,cash,performance_index,"
                "external_flow,actual_exposure,target_exposure"
                ") VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    self.case_pk,
                    timestamp,
                    1 if is_prestart else 0,
                    nav,
                    cash,
                    performance,
                    flow,
                    exposure,
                    target,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise RunWriterValidationError(
                f"{self.case_id}/{timestamp}: state insert failed: {exc}"
            ) from exc

    def _insert_holdings(
        self, timestamp: str, holdings: Mapping[str, dict[str, Any]]
    ) -> None:
        if not holdings:
            return
        rows = [
            (
                self.case_pk,
                timestamp,
                int(item["asset_pk"]),
                item["quantity"],
                item["market_value"],
                item["actual_weight"],
                item["valuation_price_override"],
            )
            for item in holdings.values()
        ]
        try:
            self.writer._connection.executemany(
                "INSERT INTO asset_holdings("
                "case_pk,timestamp,asset_pk,quantity,market_value,actual_weight,"
                "valuation_price_override"
                ") VALUES (?,?,?,?,?,?,?)",
                rows,
            )
        except sqlite3.IntegrityError as exc:
            raise RunWriterValidationError(
                f"{self.case_id}/{timestamp}: holdings insert failed: {exc}"
            ) from exc

    def _insert_decisions(
        self, timestamp: str, decisions: Sequence[Mapping[str, Any]]
    ) -> list[int]:
        inserted: list[int] = []
        for record in decisions:
            targets = self._decision_targets(record)
            candidate = dict(self.targets)
            candidate.update(targets)
            aggregate = sum(candidate.values()) if candidate else None
            explicit_target = record.get("target_exposure")
            if explicit_target is not None:
                target_exposure = float(
                    _finite(
                        explicit_target,
                        f"{self.case_id}: decision target_exposure",
                        nonnegative=True,
                    )
                )
                if aggregate is None or not _close_enough(
                    target_exposure, float(aggregate),
                    rel=1e-12, abs_=1e-12,
                ):
                    raise RunWriterValidationError(
                        f"{self.case_id}: decision target_exposure does not match "
                        "decision targets"
                    )
            else:
                target_exposure = aggregate

            explicit_type = record.get("decision_type")
            trigger_type = record.get("trigger_type")
            decision_type_value = explicit_type if explicit_type is not None else trigger_type
            decision_type = _text(
                decision_type_value if decision_type_value is not None else "target_update",
                f"{self.case_id}: decision_type",
            )
            reason = record.get("reason")
            if reason is not None:
                reason = _text(reason, f"{self.case_id}: decision reason")

            details: dict[str, Any] = {}
            for key, value in record.items():
                if key in _STRUCTURED_DECISION_KEYS:
                    continue
                if key == "trigger_type" and (
                    explicit_type is None or trigger_type == decision_type
                ):
                    continue
                details[key] = value
            if "target_change" not in details:
                previous = record.get("previous_target")
                new = record.get("new_target")
                if previous is not None and new is not None:
                    details["target_change"] = float(
                        _finite(new, f"{self.case_id}: new_target")
                    ) - float(
                        _finite(previous, f"{self.case_id}: previous_target")
                    )
            details_json = _json_text(
                details, f"{self.case_id}: decision details_json"
            )
            # Computed SMA values are never persisted, in any JSON path or
            # alias.  The shared sanitizer removes numeric/null calculated
            # members and fails closed (strict) on an alias carrying any other
            # value, while decision direction/signal dates/order and all
            # sibling fields remain byte-identical.
            from backtest_lab.full_archive.sanitize_sma import (
                SmaSanitizerUnsupportedResidueError,
                sanitize_sma_json,
            )

            try:
                details_json, _ = sanitize_sma_json(
                    details_json,
                    path=f"{self.case_id}: decision details_json",
                    strict_values=True,
                )
            except SmaSanitizerUnsupportedResidueError as exc:
                raise RunWriterValidationError(
                    f"{self.case_id}: decision details_json contains an "
                    f"unsupported SMA value: {exc}"
                ) from exc
            self.decision_id += 1
            decision_id = self.decision_id
            try:
                self.writer._connection.execute(
                    "INSERT INTO decisions("
                    "case_pk,decision_id,timestamp,decision_type,reason,"
                    "target_exposure,details_json"
                    ") VALUES (?,?,?,?,?,?,?)",
                    (
                        self.case_pk,
                        decision_id,
                        timestamp,
                        decision_type,
                        reason,
                        target_exposure,
                        details_json,
                    ),
                )
                if targets:
                    self.writer._connection.executemany(
                        "INSERT INTO decision_targets("
                        "case_pk,decision_id,asset_pk,target_weight"
                        ") VALUES (?,?,?,?)",
                        [
                            (
                                self.case_pk,
                                decision_id,
                                int(self.writer._assets[asset_id]["asset_pk"]),
                                weight,
                            )
                            for asset_id, weight in targets.items()
                        ],
                    )
            except sqlite3.IntegrityError as exc:
                raise RunWriterValidationError(
                    f"{self.case_id}/{timestamp}: decision insert failed: {exc}"
                ) from exc
            for asset_id, weight in targets.items():
                self.targets[asset_id] = float(weight)
            self.decision_count += 1
            inserted.append(decision_id)
        self.decisions_seen += len(decisions)
        return inserted

    def _link_decision(
        self,
        asset_id: str,
        step_decisions: Sequence[Mapping[str, Any]],
        decision_ids: Sequence[int],
    ) -> int | None:
        if len(decision_ids) == 1:
            return decision_ids[0]
        if len(decision_ids) > 1:
            matches: list[int] = []
            for record, decision_id in zip(step_decisions, decision_ids):
                targets = self._decision_targets(record)
                if asset_id in targets:
                    matches.append(decision_id)
            if len(matches) == 1:
                return matches[0]
        return None

    def _insert_fills(
        self,
        timestamp: str,
        fills: Sequence[Any],
        step_decisions: Sequence[Mapping[str, Any]] | None = None,
        decision_ids: Sequence[int] | None = None,
    ) -> None:
        if not fills:
            return
        if step_decisions is None:
            step_decisions = []
        if decision_ids is None:
            decision_ids = []
        for fill in fills:
            normalized = self._normalize_fill(fill, timestamp)
            decision_id = self._link_decision(
                normalized["asset_id"], step_decisions, decision_ids
            )
            self.fill_id += 1
            try:
                self.writer._connection.execute(
                    "INSERT INTO fills("
                    "case_pk,fill_id,decision_id,timestamp,asset_pk,side,quantity,"
                    "reference_price,fill_price,notional,fee,slippage,cost"
                    ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        self.case_pk,
                        self.fill_id,
                        decision_id,
                        timestamp,
                        int(self.writer._assets[normalized["asset_id"]]["asset_pk"]),
                        normalized["side"],
                        normalized["quantity"],
                        normalized["reference_price"],
                        normalized["fill_price"],
                        normalized["notional"],
                        normalized["fee"],
                        normalized["slippage"],
                        normalized["cost"],
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise RunWriterValidationError(
                    f"{self.case_id}/{timestamp}: fill insert failed: {exc}"
                ) from exc
            self.fill_count += 1
            self.cost_total += normalized["cost"]

    # ------------------------------------------------------------- result check
    def validate_result(self, result: Any) -> None:
        if self.last_state is None or not self.prestart_done:
            raise RunWriterValidationError(
                f"{self.case_id}: result supplied before complete observation"
            )
        if self.daily_state_count < 1:
            raise RunWriterValidationError(
                f"{self.case_id}: result supplied without a post-start state"
            )
        portfolio = _attribute(result, "portfolio", "BacktestResult")
        portfolio_cash = float(
            _finite(
                _attribute(portfolio, "cash", "result.portfolio"),
                f"{self.case_id}: result cash",
            )
        )
        if not _close_enough(portfolio_cash, float(self.last_cash), abs_=1e-6):
            raise RunWriterValidationError(
                f"{self.case_id}: result cash does not match final observed cash"
            )
        positions = _attribute(portfolio, "positions", "result.portfolio")
        if not isinstance(positions, Mapping):
            raise RunWriterValidationError(
                f"{self.case_id}: result positions must be a mapping"
            )
        result_quantities: dict[str, float] = {}
        for symbol, value in positions.items():
            quantity = float(
                _finite(value, f"{self.case_id}: result position {symbol}")
            )
            if quantity != 0.0:
                result_quantities[str(symbol)] = quantity
        if set(result_quantities) != set(self.last_quantities):
            raise RunWriterValidationError(
                f"{self.case_id}: result positions differ from final observed holdings"
            )
        for symbol, quantity in result_quantities.items():
            if not _close_enough(
                quantity, float(self.last_quantities[symbol]), abs_=1e-9
            ):
                raise RunWriterValidationError(
                    f"{self.case_id}: result quantity for {symbol} differs from final state"
                )
        fills = _attribute(result, "fills", "BacktestResult")
        try:
            fill_count = len(fills)
        except TypeError as exc:
            raise RunWriterValidationError(
                f"{self.case_id}: result fills must be sized"
            ) from exc
        if fill_count != self.fill_count:
            raise RunWriterValidationError(
                f"{self.case_id}: result has {fill_count} fills but observer "
                f"recorded {self.fill_count}"
            )
        performance = _last_number(
            _attribute(result, "performance", "BacktestResult"),
            f"{self.case_id}: result performance",
        )
        if not _close_enough(
            performance, float(self.last_performance), abs_=1e-9
        ):
            raise RunWriterValidationError(
                f"{self.case_id}: result performance does not match final state"
            )
        equity = _last_number(
            _attribute(result, "equity", "BacktestResult"),
            f"{self.case_id}: result equity",
        )
        if not _close_enough(equity, float(self.last_nav)):
            raise RunWriterValidationError(
                f"{self.case_id}: result equity does not match final state NAV"
            )


# ---------------------------------------------------------------------------
# optional indicator METHOD metadata: host read / replay verification
# ---------------------------------------------------------------------------


def _open_indicator_source(
    source: sqlite3.Connection | str | Path,
) -> tuple[sqlite3.Connection, bool]:
    if isinstance(source, sqlite3.Connection):
        return source, False
    path = Path(os.fspath(source))
    if not path.exists():
        raise RunWriterValidationError(f"run database does not exist: {path}")
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    connection.execute("PRAGMA query_only=ON")
    return connection, True


def read_indicator_series(
    source: sqlite3.Connection | str | Path,
) -> list[dict[str, Any]]:
    """Read-only indicator method rows; returns ``[]`` without the tables.

    Values are never stored, so this returns metadata plus linked case ids and
    the asset price basis needed to replay the method from immutable prices.
    """

    connection, should_close = _open_indicator_source(source)
    try:
        present = _present_indicator_tables(connection)
        if not present:
            return []
        if present != set(INDICATOR_SERIES_TABLES):
            raise RunWriterValidationError(
                "indicator extension schema is incomplete: "
                f"{sorted(present)} present; both tables must exist"
            )
        cursor = connection.execute(
            "SELECT s.series_pk,s.fingerprint,a.asset_id,a.asset_pk,"
            "s.indicator_name,s.parameters_json,s.input_hash,s.warmup_start,"
            "s.calculation_start,s.calculation_end,s.algorithm_version,"
            "a.price_basis FROM indicator_series s "
            "JOIN assets a USING(asset_pk) ORDER BY s.series_pk"
        )
        series_rows = _cursor_rows(cursor, cursor.fetchall())
        if not series_rows:
            raise RunWriterValidationError(
                "unused indicator extension tables are forbidden"
            )
        cursor = connection.execute(
            "SELECT l.series_pk,c.case_id FROM case_indicator_series l "
            "JOIN cases c USING(case_pk) ORDER BY l.series_pk,c.case_id"
        )
        links: dict[int, list[str]] = {}
        for row in _cursor_rows(cursor, cursor.fetchall()):
            links.setdefault(int(row["series_pk"]), []).append(str(row["case_id"]))
        if not links:
            raise RunWriterValidationError(
                "indicator series have no case links"
            )
        result: list[dict[str, Any]] = []
        for row in series_rows:
            try:
                parameters = json.loads(str(row["parameters_json"]))
            except json.JSONDecodeError as exc:
                raise RunWriterValidationError(
                    f"indicator_series {row['fingerprint']}: parameters_json is invalid"
                ) from exc
            if not isinstance(parameters, dict):
                raise RunWriterValidationError(
                    f"indicator_series {row['fingerprint']}: parameters_json must be an object"
                )
            result.append(
                {
                    "series_pk": int(row["series_pk"]),
                    "fingerprint": str(row["fingerprint"]),
                    "asset_id": str(row["asset_id"]),
                    "asset_pk": int(row["asset_pk"]),
                    "indicator_name": str(row["indicator_name"]),
                    "parameters": parameters,
                    "parameters_json": str(row["parameters_json"]),
                    "input_hash": str(row["input_hash"]),
                    "warmup_start": str(row["warmup_start"]),
                    "calculation_start": str(row["calculation_start"]),
                    "calculation_end": str(row["calculation_end"]),
                    "algorithm_version": str(row["algorithm_version"]),
                    "price_basis": str(row["price_basis"]),
                    "case_ids": tuple(links.get(int(row["series_pk"]), ())),
                }
            )
        return result
    finally:
        if should_close:
            connection.close()


def verify_indicator_series(
    source: sqlite3.Connection | str | Path,
    prices_by_asset: Mapping[str, Any],
    *,
    expected_frames: Mapping[str, Any] | None = None,
    dependency_versions: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Replay every registered series from immutable prices and verify all rows.

    ``prices_by_asset`` must provide the frozen reference Close Series for each
    recorded asset (from the Run's immutable input, never a new download).
    ``expected_frames`` is keyed by fingerprint; when supplied, every stored
    series must have an original frame and every date/value/block is compared.
    Only bounded summary metadata is returned.
    """

    rows = read_indicator_series(source)
    if not rows:
        return {"status": "not_applicable", "series": 0, "links": 0}
    if not isinstance(prices_by_asset, Mapping):
        raise RunWriterValidationError("prices_by_asset must be a mapping")
    from backtest_lab.strategies.gold_trend_research.indicator_methods import (
        IndicatorMethodError,
        replay_indicator_series,
    )

    fingerprints = [str(row["fingerprint"]) for row in rows]
    if expected_frames is not None:
        if not isinstance(expected_frames, Mapping):
            raise RunWriterValidationError("expected_frames must be a mapping")
        missing = sorted(set(fingerprints) - set(expected_frames))
        if missing:
            raise RunWriterValidationError(
                "expected_frames is missing original series: "
                + ", ".join(missing[:5])
            )
    link_count = 0
    assets: set[str] = set()
    names: set[str] = set()
    for row in rows:
        asset_id = str(row["asset_id"])
        if asset_id not in prices_by_asset:
            raise RunWriterValidationError(
                f"prices_by_asset is missing asset {asset_id!r}"
            )
        closes = prices_by_asset[asset_id]
        if not isinstance(closes, pd.Series):
            raise RunWriterValidationError(
                f"prices_by_asset[{asset_id!r}] must be a pandas Series"
            )
        if not row["case_ids"]:
            raise RunWriterValidationError(
                f"indicator series {row['fingerprint']} has no case link"
            )
        expected = (
            expected_frames.get(row["fingerprint"])
            if expected_frames is not None
            else None
        )
        try:
            replay_indicator_series(
                row,
                closes,
                expected_frame=expected,
                dependency_versions=dependency_versions,
            )
        except IndicatorMethodError as exc:
            raise RunWriterValidationError(
                f"indicator replay failed for {asset_id}/{row['indicator_name']}: {exc}"
            ) from exc
        link_count += len(row["case_ids"])
        assets.add(asset_id)
        names.add(str(row["indicator_name"]))
    return {
        "status": "pass",
        "series": len(rows),
        "links": link_count,
        "assets": len(assets),
        "indicator_names": sorted(names),
    }
