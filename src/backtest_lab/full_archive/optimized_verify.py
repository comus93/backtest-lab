"""Independent verification of the optimized FULL baseline archive (0007).

The verifier is read-only and deliberately independent from the optimized
writer.  It compares the canonical tables/views of the optimized database
against the immutable 0006 comparator database, reconciles the preserved
original 0005 source archive through the ``source_files`` locator table, and
validates every research output (summary/comparison/annual plus the regime and
underperformance analyses) against the database and the source archive.

Context contract: no raw rows are returned.  Checks carry clipped scalar
samples only; the caller receives aggregate counts and metadata.

Public entry point: :func:`verify`.
"""

from __future__ import annotations

import csv
import datetime as _dt
import json
import math
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from .validate import (
    _Report,
    _clip,
    _connect_readonly,
    _csv_header,
    _csv_rows_and_header,
    _num_equal,
    _quote_ident,
    _sha256_file,
    _table_column_names,
    _table_columns,
    _table_exists,
    _actual_table_name,
)

CONTRACT_VERSION = "1.2"
SCHEMA_VERSION = 1
EXPECTED_RUN_ID = "20261129-0007"
SOURCE_RUN_ID = "20261129-0005"
COMPARATOR_RUN_ID = "20261129-0006"
REGIME_RULE_ID = "regime_registry_v1"
METHOD_HWM = "HWM_RELATIVE"
METHOD_ROLLING = "ROLLING_RETURN"

NUMERIC_REL_TOL = 1e-12
NUMERIC_ABS_TOL = 1e-12
FLOW_INDEX_REL_TOL = 1e-9
FLOW_INDEX_ABS_TOL = 1e-9
PERIOD_REL_TOL = 1e-9
PERIOD_ABS_TOL = 1e-9
PLATEAU_TOL = 1e-12

MAX_SAMPLES = 5
MAX_DB_MISMATCHES = 1000
MAX_SCALAR_CHARS = 220

# Canonical schema v1 required columns (physical DDL may append columns).
CANONICAL_SCHEMA: dict[str, tuple[str, ...]] = {
    "run_metadata": ("key", "value_json"),
    "assets": ("asset_id", "symbol", "currency", "source", "calendar", "price_basis"),
    "input_prices": ("asset_id", "timestamp", "close", "open", "high", "low", "volume"),
    "case_catalog": (
        "case_id",
        "strategy_id",
        "revision",
        "label",
        "parameters_json",
        "start_date",
        "end_date",
        "currency",
        "asset_id",
        "benchmark_case_id",
        "case_kind",
    ),
    "position_weights": (
        "case_id",
        "timestamp",
        "equity",
        "cash",
        "target_weight",
        "actual_weight",
    ),
    "holdings": (
        "case_id",
        "timestamp",
        "asset_id",
        "quantity",
        "market_value",
        "actual_weight",
    ),
    "equity_curves": ("case_id", "timestamp", "equity", "performance_index"),
    "rebalance_targets": (
        "case_id",
        "decision_id",
        "timestamp",
        "prior_ref_close",
        "close",
        "sampled_return",
        "previous_target",
        "new_target",
        "pretrade_weight",
        "trigger_type",
    ),
    "fills": (
        "case_id",
        "fill_id",
        "timestamp",
        "asset_id",
        "side",
        "quantity",
        "reference_price",
        "fill_price",
        "notional",
        "fee",
        "slippage",
        "cost",
    ),
    "performance_metrics": (
        "case_id",
        "total_return",
        "cagr",
        "max_drawdown",
        "sharpe",
        "volatility",
        "calmar",
        "avg_actual_exposure",
        "turnover",
        "cost_total",
    ),
    "verification": ("check_id", "status", "expected_json", "actual_json", "evidence"),
}

LOGICAL_KEYS: dict[str, tuple[str, ...]] = {
    "assets": ("asset_id",),
    "input_prices": ("asset_id", "timestamp"),
    "case_catalog": ("case_id",),
    "position_weights": ("case_id", "timestamp"),
    "holdings": ("case_id", "timestamp", "asset_id"),
    "equity_curves": ("case_id", "timestamp"),
    "rebalance_targets": ("case_id", "decision_id"),
    "fills": ("case_id", "fill_id"),
    "performance_metrics": ("case_id",),
}

DB_COMPARE_TABLES = (
    "assets",
    "input_prices",
    "case_catalog",
    "position_weights",
    "holdings",
    "equity_curves",
    "rebalance_targets",
    "fills",
    "performance_metrics",
)

JSON_COLUMNS = {
    "parameters_json",
    "value_json",
    "expected_json",
    "actual_json",
    "header_json",
}

# Real 0005/0007 dataset contract counts.
EXPECTED_COUNTS = {
    "assets": 8,
    "input_prices": 40032,
    "case_catalog": 72,
    "position_weights": 360288,
    "holdings": 360288,
    "equity_curves": 360360,
    "rebalance_targets": 15304,
    "fills": 14314,
    "performance_metrics": 72,
}

# User-approved descriptive event windows (inclusive), regime_registry_v1.
EVENT_REGISTRY: tuple[dict[str, str], ...] = (
    {"regime_id": "E01", "label": "Global Financial Crisis", "requested_start": "2007-01-01", "requested_end": "2009-12-31"},
    {"regime_id": "E02", "label": "European debt crisis", "requested_start": "2010-01-01", "requested_end": "2012-12-31"},
    {"regime_id": "E03", "label": "Metals complex", "requested_start": "2011-01-01", "requested_end": "2015-12-31"},
    {"regime_id": "E04", "label": "Taper, full calendar year", "requested_start": "2013-01-01", "requested_end": "2013-12-31"},
    {"regime_id": "E05", "label": "Oil decline", "requested_start": "2014-01-01", "requested_end": "2016-12-31"},
    {"regime_id": "E06", "label": "Trade conflict", "requested_start": "2018-01-01", "requested_end": "2018-12-31"},
    {"regime_id": "E07", "label": "COVID selloff", "requested_start": "2020-02-20", "requested_end": "2020-03-23"},
    {"regime_id": "E08", "label": "COVID rebound", "requested_start": "2020-03-24", "requested_end": "2020-08-18"},
    {"regime_id": "E09", "label": "Inflation", "requested_start": "2022-01-01", "requested_end": "2022-12-31"},
    {"regime_id": "E10", "label": "AI observation (data end)", "requested_start": "2023-01-01", "requested_end": "2026-11-20"},
)
EVENT_BY_ID = {item["regime_id"]: item for item in EVENT_REGISTRY}

REGIME_HEADER = (
    "case_id",
    "regime_id",
    "rule_id",
    "n_observations",
    "start_date",
    "end_date",
    "asset_return",
    "strategy_return",
    "benchmark_return",
    "relative_return",
    "avg_exposure",
    "requested_start",
    "requested_end",
    "is_partial",
    "anchor_date",
    "coverage_status",
    "excess_return",
    "max_drawdown",
    "benchmark_max_drawdown",
    "relative_max_drawdown",
    "start_exposure",
    "end_exposure",
    "fill_count",
    "turnover",
    "cost_total",
    "cost_ratio",
)

UNDERPERFORMANCE_HEADER = (
    "case_id",
    "benchmark_case_id",
    "method",
    "rank",
    "window_sessions",
    "period_id",
    "start_date",
    "trough_date",
    "end_date",
    "recovery_date",
    "is_open",
    "relative_return",
    "strategy_return",
    "benchmark_return",
    "asset_return",
    "excess_return",
    "max_drawdown",
    "benchmark_max_drawdown",
    "relative_max_drawdown",
    "mdd_improvement",
    "start_exposure",
    "avg_exposure",
    "end_exposure",
    "n_observations",
    "fill_count",
    "turnover",
    "cost_total",
    "cost_ratio",
    "is_ex_post_match",
)

RELATIVE_PATHS_HEADER = (
    "case_id",
    "benchmark_case_id",
    "timestamp",
    "strategy_drawdown",
    "benchmark_drawdown",
    "relative_performance",
    "relative_drawdown",
)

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

SOURCE_ANNUAL_HEADER = (
    "case_id",
    "asset",
    "kind",
    "year",
    "period_label",
    "start",
    "end",
    "return",
    "cagr",
    "max_drawdown",
    "sharpe",
    "avg_exposure",
    "n_days",
    "n_months",
    "is_partial",
)

MANDATORY_RESEARCH = (
    "manifest.json",
    "verification.json",
    "summary.csv",
    "comparison.csv",
    "annual.csv",
    "regime.csv",
    "underperformance_periods.csv",
)

REQUIRED_SOURCE_CSVS = (
    "annual.csv",
    "case_catalog.csv",
    "comparative.csv",
    "equity_curves.csv",
    "exposure_capture.csv",
    "exposure_return_covariance.csv",
    "fills.csv",
    "fills_by_return_sign.csv",
    "performance_summary.csv",
    "position_weights.csv",
    "rebalance_targets.csv",
    "segments.csv",
    "yearly_performance.csv",
)
SNAPSHOT_SYMBOLS = ("EEM", "EWJ", "EWY", "GLD", "QQQ", "SLV", "SPY", "USO")

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_NUM_RE = re.compile(r"^[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?$")


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _numeric(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        text = str(value).strip()
        if text.lower() in ("true", "false"):
            return 1.0 if text.lower() == "true" else 0.0
        if text == "" or not _NUM_RE.match(text):
            return None
        try:
            number = float(text)
        except ValueError:
            return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def _csv_number(value: Any) -> float | None:
    return _numeric(value)


def _csv_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return None if text == "" else text


def _coerce_json_scalar(value: Any) -> Any:
    """Normalise a CSV cell for comparison with a JSON parameter value."""

    if value is None:
        return None
    text = str(value).strip()
    if text == "":
        return None
    lowered = text.lower()
    if lowered in {"true", "false"}:
        return lowered == "true"
    if _NUM_RE.match(text):
        try:
            if re.match(r"^[+-]?\d+$", text):
                return int(text)
            return float(text)
        except ValueError:
            pass
    return text


def _json_value(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _json_equal(left: Any, right: Any) -> bool:
    if isinstance(left, str) and isinstance(right, str):
        try:
            left = json.loads(left)
            right = json.loads(right)
        except ValueError:
            return left == right
    if isinstance(left, bool) or isinstance(right, bool):
        return bool(left) == bool(right) if left is not None and right is not None else left is right
    if _is_number(left) and _is_number(right):
        return _num_equal(left, right, NUMERIC_REL_TOL, NUMERIC_ABS_TOL)
    if isinstance(left, dict) and isinstance(right, dict):
        if set(left) != set(right):
            return False
        return all(_json_equal(left[k], right[k]) for k in left)
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        if len(left) != len(right):
            return False
        return all(_json_equal(a, b) for a, b in zip(left, right))
    return left == right


def _value_equal(expected: Any, actual: Any, *, numeric: bool, rel_tol: float, abs_tol: float, json_column: bool = False) -> bool:
    if json_column:
        return _json_equal(expected, actual)
    if expected is None or actual is None:
        return expected is None and actual is None
    if numeric:
        ev, av = _numeric(expected), _numeric(actual)
        if ev is None or av is None:
            return False
        return math.isclose(ev, av, rel_tol=rel_tol, abs_tol=abs_tol)
    if isinstance(expected, bytes) or isinstance(actual, bytes):
        try:
            expected = expected.decode("utf-8") if isinstance(expected, bytes) else expected
            actual = actual.decode("utf-8") if isinstance(actual, bytes) else actual
        except UnicodeDecodeError:
            return False
    return str(expected) == str(actual)


def _parse_date(value: Any) -> _dt.date | None:
    if value is None:
        return None
    text = str(value)
    if not _DATE_RE.match(text):
        return None
    try:
        return _dt.date.fromisoformat(text)
    except ValueError:
        return None


def _date_between(date_text: str, start: str, end: str) -> bool:
    return start <= date_text <= end


def _fmt(value: Any) -> Any:
    return _clip(value, MAX_SCALAR_CHARS)


class _Audit:
    """Accumulates mismatches for one comparison and emits one check."""

    def __init__(self, check_id: str, description: str) -> None:
        self.check_id = check_id
        self.description = description
        self.rows = 0
        self.mismatches = 0
        self.samples: list[Any] = []
        self.truncated = False
        self.extra: dict[str, Any] = {}

    def mismatch(self, evidence: Any) -> None:
        self.mismatches += 1
        if len(self.samples) < MAX_SAMPLES:
            self.samples.append(evidence)

    def add_row(self) -> None:
        self.rows += 1

    def result(self, report: _Report) -> bool:
        ok = self.mismatches == 0
        expected = {
            "rows": self.rows,
            "mismatches": 0,
            **self.extra,
        }
        actual = {
            "rows": self.rows,
            "mismatches": self.mismatches,
            "samples": self.samples,
            **({"truncated": True} if self.truncated else {}),
        }
        evidence = self.description
        if not ok:
            evidence = f"{self.description}; first mismatches: {self.samples}"
        if ok:
            report.passed(self.check_id, expected, actual, evidence)
        else:
            report.failed(self.check_id, expected, actual, evidence)
        return ok


def _table_type(conn: sqlite3.Connection, name: str) -> str | None:
    row = conn.execute(
        "SELECT type FROM sqlite_master WHERE type IN ('table','view') AND lower(name)=lower(?)",
        (name,),
    ).fetchone()
    return str(row[0]) if row else None


def _iter_rows(conn: sqlite3.Connection, table: str, order: Sequence[str]) -> Iterator[tuple[Any, ...]]:
    actual = _actual_table_name(conn, table)
    if actual is None:
        return iter(())
    columns = _table_column_names(conn, actual)
    order_by = ", ".join(_quote_ident(name) for name in order if name in columns)
    sql = f"SELECT * FROM {_quote_ident(actual)}"
    if order_by:
        sql += " ORDER BY " + order_by
    return iter(conn.execute(sql))


def _count(conn: sqlite3.Connection, table: str) -> int | None:
    actual = _actual_table_name(conn, table)
    if actual is None:
        return None
    return int(conn.execute(f"SELECT COUNT(*) FROM {_quote_ident(actual)}").fetchone()[0])


def _column_types(conn: sqlite3.Connection, table: str) -> dict[str, str]:
    return {name: declared for name, declared in _table_columns(conn, table)}


def _is_numeric_declared(declared: str) -> bool:
    upper = (declared or "").upper()
    return any(token in upper for token in ("INT", "REAL", "FLOA", "DOUB", "NUM", "DEC"))


def _metadata(conn: sqlite3.Connection) -> dict[str, Any]:
    if not _table_exists(conn, "run_metadata"):
        return {}
    result: dict[str, Any] = {}
    for key, value_json in conn.execute("SELECT key, value_json FROM run_metadata"):
        try:
            result[str(key)] = json.loads(value_json)
        except (TypeError, ValueError):
            result[str(key)] = value_json
    return result


def _metadata_text(metadata: Mapping[str, Any]) -> str:
    try:
        return json.dumps(metadata, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return str(metadata)


def _contains_hash(metadata: Mapping[str, Any], digest: str) -> bool:
    needle = digest.lower()
    for value in metadata.values():
        try:
            text = json.dumps(value, ensure_ascii=False).lower()
        except (TypeError, ValueError):
            text = str(value).lower()
        if needle in text:
            return True
    return False


# ---------------------------------------------------------------------------
# database comparison
# ---------------------------------------------------------------------------


def _compare_database(
    report: _Report,
    source: sqlite3.Connection,
    dest: sqlite3.Connection,
    *,
    max_mismatches: int,
) -> None:
    for table in DB_COMPARE_TABLES:
        required = CANONICAL_SCHEMA[table]
        if not _table_exists(source, table) or not _table_exists(dest, table):
            report.failed(
                f"table_present:{table}",
                "table/view in source and destination",
                {"source": _table_exists(source, table), "destination": _table_exists(dest, table)},
                f"required canonical table {table} is missing on one side",
            )
            continue
        source_columns = _table_column_names(source, table)
        dest_columns = _table_column_names(dest, table)
        missing = [column for column in required if column not in dest_columns]
        if missing:
            report.failed(
                f"schema_columns:{table}",
                list(required),
                {"missing": missing, "destination_columns": dest_columns},
                f"destination {table} lacks required canonical columns",
            )
            continue
        common = [column for column in source_columns if column in dest_columns]
        source_count = _count(source, table)
        dest_count = _count(dest, table)
        if source_count != dest_count:
            report.failed(
                f"row_count:{table}",
                source_count,
                dest_count,
                f"{table} row count differs between 0006 and 0007",
            )
            continue
        if source_count == 0:
            report.passed(f"rows:{table}", {"rows": 0}, {"rows": 0}, f"{table} is empty on both sides")
            continue

        source_types = _column_types(source, table)
        dest_types = _column_types(dest, table)
        flow_cases: set[str] = set()
        if table == "equity_curves":
            try:
                flow_cases = {
                    str(row[0])
                    for row in source.execute(
                        "SELECT DISTINCT case_id FROM equity_curves WHERE external_flow IS NOT NULL"
                    )
                }
            except sqlite3.Error:
                flow_cases = set()

        audit = _Audit(
            f"rows:{table}",
            f"every common canonical field of {table} matches between 0006 and 0007",
        )
        audit.extra["columns"] = len(common)
        order = LOGICAL_KEYS.get(table, ())
        source_cursor = source.execute(
            f"SELECT {', '.join(_quote_ident(c) for c in common)} FROM {_quote_ident(_actual_table_name(source, table) or table)}"
            + (" ORDER BY " + ", ".join(_quote_ident(c) for c in order) if order else "")
        )
        dest_cursor = dest.execute(
            f"SELECT {', '.join(_quote_ident(c) for c in common)} FROM {_quote_ident(_actual_table_name(dest, table) or table)}"
            + (" ORDER BY " + ", ".join(_quote_ident(c) for c in order) if order else "")
        )
        source_names = [c[0] for c in source_cursor.description]
        dest_names = [c[0] for c in dest_cursor.description]
        key_indexes = [source_names.index(c) for c in order if c in source_names]
        while True:
            source_row = source_cursor.fetchone()
            dest_row = dest_cursor.fetchone()
            if source_row is None and dest_row is None:
                break
            if source_row is None or dest_row is None:
                audit.mismatch({"row": audit.rows, "problem": "one side ended early"})
                break
            audit.add_row()
            key = {source_names[i]: source_row[i] for i in key_indexes}
            case_id = str(key.get("case_id")) if "case_id" in key else None
            for index, column in enumerate(source_names):
                if index >= len(dest_names):
                    audit.mismatch({"key": key, "field": column, "problem": "missing destination column"})
                    continue
                expected = source_row[index]
                actual = dest_row[index]
                declared = source_types.get(column) or dest_types.get(column) or ""
                numeric = _is_numeric_declared(declared)
                rel_tol = NUMERIC_REL_TOL
                abs_tol = NUMERIC_ABS_TOL
                if table == "equity_curves" and column == "performance_index" and case_id in flow_cases:
                    rel_tol = FLOW_INDEX_REL_TOL
                    abs_tol = FLOW_INDEX_ABS_TOL
                if not _value_equal(
                    expected,
                    actual,
                    numeric=numeric,
                    rel_tol=rel_tol,
                    abs_tol=abs_tol,
                    json_column=column in JSON_COLUMNS,
                ):
                    audit.mismatch(
                        {
                            "key": key,
                            "field": column,
                            "source": _fmt(expected),
                            "destination": _fmt(actual),
                        }
                    )
                    if audit.mismatches > max_mismatches:
                        audit.truncated = True
                        break
            if audit.truncated:
                break
        audit.result(report)


def _check_database_integrity(report: _Report, source: sqlite3.Connection, dest: sqlite3.Connection) -> None:
    for label, conn in (("source", source), ("destination", dest)):
        try:
            integrity = conn.execute("PRAGMA integrity_check").fetchall()
        except sqlite3.Error as exc:
            report.failed(f"{label}_integrity", "ok", f"{type(exc).__name__}: {_clip(exc)}", "integrity_check failed to run")
            integrity = []
        values = [row[0] for row in integrity]
        ok = values == ["ok"]
        (report.passed if ok else report.failed)(
            f"{label}_integrity",
            ["ok"],
            values[:5],
            f"{label} SQLite integrity_check",
        )
        try:
            violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        except sqlite3.Error as exc:
            violations = [(f"{type(exc).__name__}: {_clip(exc)}",)]
        (report.passed if not violations else report.failed)(
            f"{label}_foreign_keys",
            [],
            [list(row) for row in violations[:5]],
            f"{label} foreign_key_check",
        )

    # Required keys are unique (view row multiplicity is caught by row counts).
    for table, key in LOGICAL_KEYS.items():
        if table not in DB_COMPARE_TABLES:
            continue
        if not _table_exists(dest, table):
            continue
        actual = _actual_table_name(dest, table)
        expressions = ", ".join(_quote_ident(column) for column in key)
        try:
            total, distinct = dest.execute(
                f"SELECT (SELECT COUNT(*) FROM {_quote_ident(actual)}), "
                f"(SELECT COUNT(*) FROM (SELECT DISTINCT {expressions} FROM {_quote_ident(actual)}))"
            ).fetchone()
            duplicate_free = total == distinct
        except sqlite3.Error as exc:
            duplicate_free = False
            total = distinct = f"{type(exc).__name__}: {_clip(exc)}"
        (report.passed if duplicate_free else report.failed)(
            f"unique_key:{table}",
            "unique",
            {"rows": total, "distinct": distinct},
            f"logical key {key} is unique in destination {table}",
        )

    # Required FK relationships are declared on physical canonical tables.
    required_fks = {
        "input_prices": (("asset_id", "assets"),),
        "case_catalog": (("asset_id", "assets"),),
        "position_weights": (("case_id", "case_catalog"),),
        "rebalance_targets": (("case_id", "case_catalog"),),
        "fills": (("case_id", "case_catalog"), ("asset_id", "assets")),
        "performance_metrics": (("case_id", "case_catalog"),),
    }
    for table, relationships in required_fks.items():
        if not _table_exists(dest, table):
            continue
        actual = _actual_table_name(dest, table) or table
        try:
            declared = {
                (row[3], row[2])
                for row in dest.execute(f"PRAGMA foreign_key_list({_quote_ident(actual)})")
            }
        except sqlite3.Error:
            declared = set()
        missing = [pair for pair in relationships if pair not in declared]
        (report.passed if not missing else report.failed)(
            f"foreign_key_declared:{table}",
            list(relationships),
            {"missing": missing},
            f"{table} declares canonical FK relationships",
        )

    # Stable case/time lookup access must be backed by an index on the leading
    # lookup column (views inherit the underlying canonical table index).
    for table in ("position_weights", "fills", "rebalance_targets", "input_prices"):
        if not _table_exists(dest, table):
            continue
        actual = _actual_table_name(dest, table) or table
        columns = _table_column_names(dest, table)
        leading = "case_id" if "case_id" in columns else "asset_id" if "asset_id" in columns else None
        if leading is None:
            continue
        indexed: list[str] = []
        try:
            for index_row in dest.execute(f"PRAGMA index_list({_quote_ident(actual)})"):
                index_name = str(index_row[1])
                info = list(dest.execute(f"PRAGMA index_info({_quote_ident(index_name)})"))
                if info and str(info[0][2]) == leading:
                    indexed.append(index_name)
        except sqlite3.Error:
            indexed = []
        (report.passed if indexed else report.failed)(
            f"lookup_index:{table}",
            f"index leading with {leading}",
            indexed[:10],
            f"{table} supports stable case/time lookup through an index",
        )


def _check_expected_counts(
    report: _Report,
    dest: sqlite3.Connection,
    metadata: Mapping[str, Any],
) -> None:
    is_real = metadata.get("source_run_id") == SOURCE_RUN_ID or metadata.get("run_id") == EXPECTED_RUN_ID
    if not is_real:
        report.not_applicable(
            "expected_dataset_counts",
            EXPECTED_COUNTS,
            "synthetic or non-0005 dataset",
            "exact 0005 dataset counts are enforced only for the real migration",
        )
        return
    actual = {table: _count(dest, table) for table in EXPECTED_COUNTS}
    ok = actual == EXPECTED_COUNTS
    (report.passed if ok else report.failed)(
        "expected_dataset_counts",
        EXPECTED_COUNTS,
        actual,
        "exact canonical counts for the 72-case 0005 dataset",
    )


# ---------------------------------------------------------------------------
# optimized structure (views, anchors, coverage)
# ---------------------------------------------------------------------------


def _check_optimized_structure(
    report: _Report,
    source: sqlite3.Connection,
    dest: sqlite3.Connection,
    metadata: Mapping[str, Any],
) -> None:
    uses_optimized = (
        metadata.get("run_id") == EXPECTED_RUN_ID
        or _table_exists(dest, "source_files")
        or _table_exists(dest, "holdings_single_asset")
    )
    for view in ("holdings", "equity_curves"):
        kind = _table_type(dest, view)
        if uses_optimized:
            (report.passed if kind == "view" else report.failed)(
                f"view:{view}",
                "view",
                kind,
                f"optimized archive exposes {view} as a view",
            )
        else:
            report.not_applicable(
                f"view:{view}",
                "view",
                kind,
                "synthetic destination does not declare the optimized storage layout",
            )

    holding_kind = _table_type(dest, "holdings")
    if holding_kind == "view":
        holdings_ok = True
        samples: list[Any] = []
        try:
            mismatch_count = dest.execute(
                """
                SELECT COUNT(*) FROM holdings h
                JOIN position_weights p
                  ON p.case_id = h.case_id AND p.timestamp = h.timestamp
                JOIN case_catalog c ON c.case_id = h.case_id
                WHERE h.asset_id IS NOT c.asset_id
                   OR ABS(h.actual_weight - p.actual_weight) > 1e-12
                   OR ABS(h.target_weight - p.target_weight) > 1e-12
                   OR ABS(h.price - p.price) > 1e-12
                   OR ABS(h.quantity - p.quantity) > 1e-12
                   OR ABS(h.market_value - (h.quantity * h.price)) > 1e-9
                """
            ).fetchone()[0]
            total = _count(dest, "holdings")
            position_total = _count(dest, "position_weights")
        except sqlite3.Error as exc:
            mismatch_count = -1
            total = position_total = 0
            samples.append(f"{type(exc).__name__}: {_clip(exc)}")
        holdings_ok = mismatch_count == 0 and total == position_total
        (report.passed if holdings_ok else report.failed)(
            "holdings_view_semantics",
            {"mismatches": 0, "rows": position_total},
            {"mismatches": mismatch_count, "rows": total, "samples": samples},
            "holdings view is derived exactly from position rows and the case asset mapping",
        )

    # Equity pre-start anchor and per-case coverage.
    if _table_exists(dest, "equity_prestart"):
        audit = _Audit(
            "equity_prestart_anchor",
            "one pre-start anchor per case with initial equity and performance_index 100",
        )
        try:
            rows = dest.execute(
                "SELECT case_id, timestamp, equity, performance_index, external_flow FROM equity_prestart ORDER BY case_id"
            ).fetchall()
        except sqlite3.Error:
            rows = []
        case_ids = {str(row[0]) for row in dest.execute("SELECT case_id FROM case_catalog")}
        seen: set[str] = set()
        for case_id, timestamp, equity, performance_index, external_flow in rows:
            audit.add_row()
            seen.add(str(case_id))
            if not _parse_date(timestamp):
                audit.mismatch({"case_id": case_id, "problem": "non-ISO pre-start timestamp", "value": _fmt(timestamp)})
            if not _num_equal(performance_index, 100.0, NUMERIC_REL_TOL, NUMERIC_ABS_TOL):
                audit.mismatch({"case_id": case_id, "field": "performance_index", "value": _fmt(performance_index)})
            if equity is None:
                audit.mismatch({"case_id": case_id, "field": "equity", "value": "NULL"})
            if external_flow is not None:
                # Flow anchors are allowed to carry a flow value only when the
                # source case actually has external flows.
                source_flow = source.execute(
                    "SELECT 1 FROM equity_curves WHERE case_id=? AND external_flow IS NOT NULL LIMIT 1",
                    (case_id,),
                ).fetchone()
                if source_flow is None:
                    audit.mismatch({"case_id": case_id, "field": "external_flow", "value": _fmt(external_flow)})
        if seen != case_ids:
            audit.mismatch({"missing": sorted(case_ids - seen)[:5], "extra": sorted(seen - case_ids)[:5]})
        audit.extra["cases"] = len(seen)
        audit.result(report)
    elif uses_optimized:
        report.failed(
            "equity_prestart_anchor",
            "equity_prestart table",
            "missing",
            "optimized archive must preserve the exact pre-start valuation anchor",
        )

    # No-flow performance index identity: 100 * equity / anchor equity.
    if uses_optimized and _table_exists(dest, "equity_prestart"):
        audit = _Audit(
            "equity_index_identity",
            "no-flow cases derive performance_index exactly from equity and the pre-start anchor; flow cases are tolerance-checked",
        )
        try:
            flow_cases = {
                str(row[0])
                for row in dest.execute(
                    "SELECT DISTINCT case_id FROM equity_curves WHERE external_flow IS NOT NULL"
                )
            }
            anchors = {
                str(row[0]): float(row[1])
                for row in dest.execute("SELECT case_id, equity FROM equity_prestart")
                if row[1] is not None
            }
            rows = dest.execute(
                "SELECT case_id, timestamp, equity, performance_index FROM equity_curves ORDER BY case_id, timestamp"
            )
            for case_id, timestamp, equity, performance_index in rows:
                audit.add_row()
                anchor = anchors.get(str(case_id))
                if anchor in (None, 0) or equity is None or performance_index is None:
                    audit.mismatch({"case_id": case_id, "timestamp": timestamp, "problem": "missing value"})
                    continue
                expected = 100.0 * float(equity) / anchor
                rel_tol = FLOW_INDEX_REL_TOL if str(case_id) in flow_cases else NUMERIC_REL_TOL
                abs_tol = FLOW_INDEX_ABS_TOL if str(case_id) in flow_cases else NUMERIC_ABS_TOL
                if not _num_equal(expected, performance_index, rel_tol, abs_tol):
                    audit.mismatch(
                        {
                            "case_id": case_id,
                            "timestamp": timestamp,
                            "expected": expected,
                            "actual": _fmt(performance_index),
                        }
                    )
                    if audit.mismatches > MAX_DB_MISMATCHES:
                        audit.truncated = True
                        break
        except (sqlite3.Error, ValueError) as exc:
            audit.mismatch(f"{type(exc).__name__}: {_clip(exc)}")
        audit.extra["flow_cases"] = len(flow_cases) if "flow_cases" in locals() else 0
        audit.result(report)

    # Every input price series must cover exactly the original 0005 sessions.
    if uses_optimized:
        audit = _Audit(
            "input_price_coverage",
            "each asset has the same ordered session coverage as the original snapshot",
        )
        try:
            source_cover = {
                str(row[0]): int(row[1])
                for row in source.execute(
                    "SELECT asset_id, COUNT(*) FROM input_prices GROUP BY asset_id"
                )
            }
            dest_cover = {
                str(row[0]): int(row[1])
                for row in dest.execute(
                    "SELECT asset_id, COUNT(*) FROM input_prices GROUP BY asset_id"
                )
            }
            audit.extra["assets"] = len(dest_cover)
            if source_cover != dest_cover:
                audit.mismatch({"source": source_cover, "destination": dest_cover})
            for asset_id in dest_cover:
                first = dest.execute(
                    "SELECT MIN(timestamp), MAX(timestamp) FROM input_prices WHERE asset_id=?",
                    (asset_id,),
                ).fetchone()
                audit.add_row()
                if not first or not _parse_date(first[0]) or not _parse_date(first[1]):
                    audit.mismatch({"asset_id": asset_id, "coverage": first})
        except sqlite3.Error as exc:
            audit.mismatch(f"{type(exc).__name__}: {_clip(exc)}")
        audit.result(report)


# ---------------------------------------------------------------------------
# provenance and source locators
# ---------------------------------------------------------------------------


def _source_csv_rows(path: Path) -> int:
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle)
        next(reader, None)
        return sum(1 for _ in reader)


def _collect_source_files(source_root: Path) -> dict[str, Path]:
    result: dict[str, Path] = {}
    for path in sorted((p for p in source_root.rglob("*") if p.is_file()), key=lambda p: p.as_posix()):
        relative = path.relative_to(source_root).as_posix()
        if relative.startswith("."):
            continue
        result[relative] = path
    return result


def _verify_source_locator(
    report: _Report,
    dest: sqlite3.Connection,
    source: sqlite3.Connection,
    source_root: Path,
    metadata: Mapping[str, Any],
) -> None:
    actual_files = _collect_source_files(source_root)
    expected_csvs = set(REQUIRED_SOURCE_CSVS) | {
        f"source_snapshot/{symbol}.csv" for symbol in SNAPSHOT_SYMBOLS
    }
    missing_csvs = sorted(expected_csvs - set(actual_files))
    (report.passed if not missing_csvs else report.failed)(
        "source_archive_files",
        sorted(expected_csvs),
        {"missing": missing_csvs, "files": len(actual_files)},
        "immutable 0005 source archive contains every required CSV",
    )

    has_locator = _table_exists(dest, "source_files")
    entries: dict[str, dict[str, Any]] = {}
    if has_locator:
        columns = set(_table_column_names(dest, "source_files"))
        required = {"relative_path", "sha256", "bytes", "rows", "columns", "header_json", "locator", "present"}
        missing = sorted(required - columns)
        (report.passed if not missing else report.failed)(
            "source_files_schema",
            sorted(required),
            {"missing": missing, "columns": sorted(columns)},
            "source_files locator table exposes the preservation contract",
        )
        if not missing:
            for row in dest.execute(
                "SELECT relative_path, sha256, bytes, rows, columns, header_json, locator, present "
                "FROM source_files"
            ):
                entries[str(row[0])] = {
                    "sha256": row[1],
                    "bytes": row[2],
                    "rows": row[3],
                    "columns": row[4],
                    "header_json": row[5],
                    "locator": row[6],
                    "present": row[7],
                }
    else:
        # Fall back to the 0006-compatible source metadata for synthetic sites.
        source_files_json = metadata.get("source_files_json")
        if isinstance(source_files_json, dict):
            for relative, entry in source_files_json.items():
                if isinstance(entry, dict):
                    entries[str(relative)] = {
                        "sha256": entry.get("sha256"),
                        "bytes": entry.get("bytes"),
                        "rows": entry.get("rows"),
                        "columns": entry.get("columns"),
                        "header_json": json.dumps(entry.get("header", [])),
                        "locator": relative,
                        "present": 1,
                    }
        report.not_applicable(
            "source_files_table",
            "source_files locator table",
            "source_files_json metadata fallback",
            "destination has no physical source_files table; metadata locator used",
        )

    audit = _Audit(
        "source_locator_hashes",
        "every source locator resolves to the immutable file with identical bytes, rows and header",
    )
    audit.extra["entries"] = len(entries)
    for relative in sorted(expected_csvs):
        entry = entries.get(relative)
        path = actual_files.get(relative)
        if entry is None:
            audit.mismatch({"file": relative, "problem": "no locator entry"})
            continue
        if path is None:
            audit.mismatch({"file": relative, "problem": "missing source file"})
            continue
        audit.add_row()
        if not entry.get("present"):
            audit.mismatch({"file": relative, "problem": "locator present flag is false"})
            continue
        try:
            digest = _sha256_file(path)
            size = path.stat().st_size
        except OSError as exc:
            audit.mismatch({"file": relative, "problem": f"{type(exc).__name__}: {_clip(exc)}"})
            continue
        if entry.get("sha256") != digest:
            audit.mismatch({"file": relative, "field": "sha256", "expected": entry.get("sha256"), "actual": digest})
        if int(entry.get("bytes") or -1) != size:
            audit.mismatch({"file": relative, "field": "bytes", "expected": entry.get("bytes"), "actual": size})
        try:
            header = _csv_header(path)
            rows = _source_csv_rows(path)
        except (OSError, csv.Error) as exc:
            audit.mismatch({"file": relative, "problem": f"{type(exc).__name__}: {_clip(exc)}"})
            continue
        stored_rows = entry.get("rows")
        if stored_rows is None or int(stored_rows) != rows:
            audit.mismatch({"file": relative, "field": "rows", "expected": entry.get("rows"), "actual": rows})
        if int(entry.get("columns") or -1) != len(header):
            audit.mismatch({"file": relative, "field": "columns", "expected": entry.get("columns"), "actual": len(header)})
        try:
            stored_header = json.loads(entry.get("header_json") or "[]")
        except (TypeError, ValueError):
            stored_header = entry.get("header_json")
        if stored_header != header:
            audit.mismatch({"file": relative, "field": "header", "expected": stored_header, "actual": header[:12]})
    audit.result(report)

    # Locator path must stay inside the declared immutable source root.
    if has_locator:
        audit = _Audit("source_locator_paths", "locator values point at the declared immutable 0005 root")
        root_text = str(source_root.resolve()).casefold()
        for relative, entry in entries.items():
            locator = str(entry.get("locator") or "")
            resolved = (source_root / locator).resolve() if locator and not os.path.isabs(locator) else Path(locator)
            try:
                resolved_text = str(resolved.resolve()).casefold()
            except OSError:
                resolved_text = str(resolved).casefold()
            audit.add_row()
            if not resolved_text.startswith(root_text):
                audit.mismatch({"file": relative, "locator": _fmt(locator)})
        audit.result(report)

    # Redundant physical source_* data copies must be gone, except source_files.
    source_tables = [
        str(row[0])
        for row in dest.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND lower(name) LIKE 'source\\_%' ESCAPE '\\'"
        )
        if str(row[0]) != "source_files"
    ]
    if has_locator:
        (report.passed if not source_tables else report.failed)(
            "redundant_source_copies_removed",
            [],
            source_tables[:20],
            "optimized archive stores immutable originals by locator, not physical source_* copies",
        )
    else:
        report.not_applicable(
            "redundant_source_copies_removed",
            [],
            source_tables[:20],
            "synthetic destination has no optimized locator table",
        )

    # Cross-check the source hashes recorded by the 0006 comparator itself.
    comparator_files = None
    if _table_exists(source, "run_metadata"):
        try:
            comparator_files = json.loads(
                source.execute(
                    "SELECT value_json FROM run_metadata WHERE key='source_files_json'"
                ).fetchone()[0]
            )
        except (sqlite3.Error, TypeError, ValueError, IndexError):
            comparator_files = None
    if isinstance(comparator_files, dict) and comparator_files:
        audit = _Audit(
            "source_hash_lineage",
            "0005 source hashes recorded in 0006 and 0007 agree with the immutable files",
        )
        for relative, recorded in sorted(comparator_files.items()):
            audit.add_row()
            path = actual_files.get(relative)
            if path is None:
                audit.mismatch({"file": relative, "problem": "missing source file"})
                continue
            digest = _sha256_file(path)
            if recorded.get("sha256") != digest:
                audit.mismatch(
                    {"file": relative, "field": "sha256", "0006": recorded.get("sha256"), "actual": digest}
                )
            entry = entries.get(relative)
            if entry is not None and entry.get("sha256") != digest:
                audit.mismatch(
                    {"file": relative, "field": "sha256", "0007": entry.get("sha256"), "actual": digest}
                )
        audit.result(report)


def _check_metadata_provenance(
    report: _Report,
    source: sqlite3.Connection,
    dest: sqlite3.Connection,
    metadata: Mapping[str, Any],
    source_db_path: Path,
    source_root: Path,
    research_root: Path,
) -> None:
    required = ("run_id", "profile", "schema_version", "contract_version", "source_run_id")
    missing = [key for key in required if key not in metadata]
    (report.passed if not missing else report.failed)(
        "destination_metadata",
        list(required),
        {"missing": missing, "run_id": metadata.get("run_id")},
        "destination run metadata declares identity and lineage",
    )
    run_id = metadata.get("run_id")
    expected_run = EXPECTED_RUN_ID if metadata.get("source_run_id") == SOURCE_RUN_ID else run_id
    (report.passed if run_id == expected_run else report.failed)(
        "destination_run_id",
        expected_run,
        run_id,
        "new independent 0007 archive identity",
    )
    real_lineage = run_id == EXPECTED_RUN_ID or metadata.get("source_run_id") == SOURCE_RUN_ID
    if real_lineage:
        (report.passed if metadata.get("source_run_id") == SOURCE_RUN_ID else report.failed)(
            "lineage_source_run",
            SOURCE_RUN_ID,
            metadata.get("source_run_id"),
            "lineage points at immutable 0005",
        )
    else:
        report.not_applicable(
            "lineage_source_run",
            SOURCE_RUN_ID,
            metadata.get("source_run_id"),
            "synthetic destination uses a fixture source identity",
        )
    (report.passed if metadata.get("profile") in ("FULL", None) else report.failed)(
        "profile", "FULL", metadata.get("profile"), "FULL profile archive"
    )
    (report.passed if metadata.get("schema_version") in (SCHEMA_VERSION, None) else report.failed)(
        "schema_version", SCHEMA_VERSION, metadata.get("schema_version"), "canonical schema v1"
    )

    source_run_id = None
    try:
        source_run_id = source.execute(
            "SELECT value_json FROM run_metadata WHERE key='run_id'"
        ).fetchone()[0]
        source_run_id = json.loads(source_run_id)
    except (sqlite3.Error, TypeError, ValueError, IndexError):
        source_run_id = None
    if metadata.get("source_run_id") == SOURCE_RUN_ID:
        (report.passed if source_run_id == COMPARATOR_RUN_ID else report.failed)(
            "comparator_identity",
            COMPARATOR_RUN_ID,
            source_run_id,
            "verification comparator is the immutable 0006 staging database",
        )

    # The comparator database hash must be recorded somewhere in 0007 metadata.
    try:
        digest = _sha256_file(source_db_path)
    except OSError as exc:
        report.failed("comparator_hash", "readable source database", f"{type(exc).__name__}: {_clip(exc)}", "cannot hash comparator")
        digest = ""
    manifest_text = ""
    manifest_path = research_root / "manifest.json"
    if manifest_path.is_file():
        try:
            manifest_text = manifest_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            manifest_text = ""
    recorded_hash = _contains_hash(metadata, digest) if digest else False
    if digest and not recorded_hash and manifest_text:
        recorded_hash = digest.lower() in manifest_text.lower()
    if digest and metadata.get("source_run_id") == SOURCE_RUN_ID:
        (report.passed if recorded_hash else report.failed)(
            "comparator_hash",
            digest,
            "recorded" if recorded_hash else "not recorded",
            "0007 metadata/manifest preserves the 0006 comparator database SHA-256",
        )

    # Original verification rows are preserved, not silently rewritten.
    if _table_exists(source, "verification") and _table_exists(dest, "verification"):
        dest_checks = {
            str(row[0]): (str(row[1]), row[2], row[3], row[4])
            for row in dest.execute("SELECT check_id, status, expected_json, actual_json, evidence FROM verification")
        }
        audit = _Audit(
            "original_verification_preserved",
            "every 0006 verification row is preserved by identity or source_0006: prefix",
        )
        for check_id, status, expected, actual, evidence in source.execute(
            "SELECT check_id, status, expected_json, actual_json, evidence FROM verification"
        ):
            audit.add_row()
            key = str(check_id)
            candidate = dest_checks.get(key) or dest_checks.get(f"source_0006:{key}")
            if candidate is None:
                audit.mismatch({"check_id": key, "problem": "missing destination verification row"})
                continue
            if candidate[0] != status or not _json_equal(candidate[1], expected) or not _json_equal(candidate[2], actual):
                audit.mismatch({"check_id": key, "problem": "verification content differs"})
            elif str(candidate[3] or "") != str(evidence or ""):
                audit.mismatch({"check_id": key, "problem": "verification evidence differs"})
        audit.result(report)

    # The source archive locator root must be declared.
    declared = metadata.get("source_run_directory")
    if declared is not None:
        try:
            declared_path = Path(str(declared))
            same = declared_path.resolve() == source_root.resolve()
        except OSError:
            same = False
        (report.passed if same else report.failed)(
            "source_run_directory",
            str(source_root.resolve()),
            str(declared),
            "metadata locator names the immutable 0005 source directory",
        )
    else:
        report.not_applicable(
            "source_run_directory",
            "locator",
            "absent",
            "synthetic source archive has no declared locator",
        )


# ---------------------------------------------------------------------------
# source CSV <-> canonical reconciliation (streamed)
# ---------------------------------------------------------------------------


def _load_catalog(dest: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    rows = dest.execute(
        "SELECT case_id, label, parameters_json, start_date, end_date, asset_id, benchmark_case_id, case_kind, case_index FROM case_catalog"
    )
    for case_id, label, parameters_json, start_date, end_date, asset_id, benchmark, kind, index in rows:
        try:
            parameters = json.loads(parameters_json) if parameters_json else {}
        except (TypeError, ValueError):
            parameters = {}
        result[str(case_id)] = {
            "case_id": str(case_id),
            "label": label,
            "parameters": parameters,
            "parameters_json": parameters_json,
            "start_date": start_date,
            "end_date": end_date,
            "asset_id": asset_id,
            "benchmark_case_id": benchmark,
            "case_kind": kind,
            "case_index": index,
        }
    return result


def _bh_case_id(catalog: Mapping[str, Mapping[str, Any]], case_id: str) -> str:
    """Return the same-asset buy-and-hold benchmark case id."""

    record = catalog.get(case_id) or {}
    asset_id = record.get("asset_id")
    for candidate_id, candidate in catalog.items():
        if (candidate.get("case_kind") or "").upper() != "BH":
            continue
        if asset_id is None or candidate.get("asset_id") == asset_id:
            return candidate_id
    return case_id if (record.get("case_kind") or "").upper() == "BH" else ""


def _case_source_kind(catalog: Mapping[str, Mapping[str, Any]], case_id: str) -> str | None:
    record = catalog.get(case_id) or {}
    parameters = record.get("parameters") or {}
    return parameters.get("kind") or record.get("case_kind")


def _check_case_catalog_csv(report: _Report, dest: sqlite3.Connection, source_root: Path) -> None:
    path = source_root / "case_catalog.csv"
    if not path.is_file():
        report.failed("source_csv:case_catalog", "case_catalog.csv", "missing", "source case catalog missing")
        return
    catalog = _load_catalog(dest)
    assets = {str(row[0]): str(row[1]) for row in dest.execute("SELECT asset_id, symbol FROM assets")}
    audit = _Audit("source_csv:case_catalog", "every 0005 case_catalog field maps to canonical catalog/parameters")
    header, rows = _csv_rows_and_header(path)
    required = {
        "case_index",
        "case_id",
        "asset",
        "asset_label",
        "symbol",
        "kind",
        "case_label",
        "fixed_target",
        "base_case_id",
        "match_for",
        "is_calibrated_match",
        "ex_post_full_sample_match",
        "desired_exposure",
        "calibration_target",
        "calibration_achieved",
        "calibration_difference",
        "calibration_achieved_run",
        "achieved_exposure_gap_vs_desired",
    }
    missing = sorted(required - set(header))
    if missing:
        audit.mismatch({"missing_columns": missing})
    seen: set[str] = set()
    for raw in rows:
        if not raw:
            continue
        row = dict(zip(header, raw))
        case_id = str(row.get("case_id") or "")
        audit.add_row()
        seen.add(case_id)
        record = catalog.get(case_id)
        if record is None:
            audit.mismatch({"case_id": case_id, "problem": "missing canonical case"})
            continue
        direct = {
            "case_index": record.get("case_index"),
            "asset": record.get("asset_id"),
            "symbol": assets.get(str(record.get("asset_id"))),
            "kind": record.get("case_kind"),
            "case_label": record.get("label"),
        }
        for column, expected in direct.items():
            actual = row.get(column)
            expected_value: Any = expected
            if column == "case_index":
                expected_value = int(expected) if expected is not None else None
                actual_value = _csv_number(actual)
                ok = expected_value is None and actual_value is None or (
                    expected_value is not None and actual_value is not None and int(actual_value) == expected_value
                )
            else:
                actual_value = _csv_text(actual)
                ok = str(expected_value) == actual_value if expected_value is not None else actual_value is None
            if not ok:
                audit.mismatch({"case_id": case_id, "field": column, "expected": _fmt(expected_value), "actual": _fmt(actual)})
        parameters = record.get("parameters") or {}
        for column in required - {"case_index", "case_id", "asset", "asset_label", "symbol", "kind", "case_label"}:
            if column not in parameters:
                audit.mismatch({"case_id": case_id, "field": column, "problem": "absent from parameters_json"})
                continue
            expected = parameters.get(column)
            actual = _coerce_json_scalar(row.get(column))
            if not _json_equal(expected, actual):
                audit.mismatch({"case_id": case_id, "field": column, "expected": _fmt(expected), "actual": _fmt(actual)})
        # asset_label is carried only in parameters_json.
        if not _json_equal(parameters.get("asset_label"), _csv_text(row.get("asset_label"))):
            audit.mismatch({"case_id": case_id, "field": "asset_label"})
        if not _json_equal(parameters.get("symbol"), _csv_text(row.get("symbol"))):
            audit.mismatch({"case_id": case_id, "field": "parameters_json.symbol"})
    if seen != set(catalog):
        audit.mismatch({"missing_cases": sorted(set(catalog) - seen)[:5], "extra_cases": sorted(seen - set(catalog))[:5]})
    audit.extra["cases"] = len(seen)
    audit.result(report)


def _load_metric_rows(dest: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    cursor = dest.execute("SELECT * FROM performance_metrics")
    names = [description[0] for description in cursor.description]
    for row in cursor:
        result[str(row[0])] = dict(zip(names, row))
    return result


def _load_derived_counts(dest: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for case_id, count in dest.execute("SELECT case_id, COUNT(*) FROM rebalance_targets GROUP BY case_id"):
        result.setdefault(str(case_id), {})["decisions"] = int(count)
    for case_id, count in dest.execute("SELECT case_id, COUNT(*) FROM fills GROUP BY case_id"):
        result.setdefault(str(case_id), {})["fills"] = int(count)
    for case_id, equity, performance, last_date in dest.execute(
        """
        SELECT e.case_id, e.equity, e.performance_index, e.timestamp
        FROM equity_curves e
        JOIN (
            SELECT case_id, MAX(timestamp) AS timestamp FROM equity_curves GROUP BY case_id
        ) m ON m.case_id = e.case_id AND m.timestamp = e.timestamp
        """
    ):
        result.setdefault(str(case_id), {}).update(
            {"final_equity": equity, "final_performance": performance, "last_date": last_date}
        )
    return result


def _check_performance_summary_csv(
    report: _Report,
    dest: sqlite3.Connection,
    source_root: Path,
    catalog: Mapping[str, Mapping[str, Any]],
) -> None:
    path = source_root / "performance_summary.csv"
    if not path.is_file():
        report.failed("source_csv:performance_summary", "performance_summary.csv", "missing", "source metrics missing")
        return
    metrics = _load_metric_rows(dest)
    derived = _load_derived_counts(dest)
    assets = {str(row[0]): str(row[1]) for row in dest.execute("SELECT asset_id, symbol FROM assets")}
    audit = _Audit(
        "source_csv:performance_summary",
        "every FFN/performance source field maps to canonical metrics, catalog parameters, or derived counts",
    )
    header, rows = _csv_rows_and_header(path)
    metric_fields = [
        name for name in header if name in (next(iter(metrics.values()), {}) or {}) and name != "case_id"
    ]
    catalog_direct = {
        "case_index": "case_index",
        "case_id": "case_id",
        "asset": "asset_id",
        "kind": "case_kind",
        "strategy": "label",
        "start_date": "start_date",
        "end_date": "end_date",
    }
    parameters_fields = {
        "fixed_target",
        "base_case_id",
        "match_for",
        "is_calibrated_match",
        "ex_post_full_sample_match",
        "desired_exposure",
        "calibration_target",
        "calibration_achieved",
        "calibration_difference",
        "achieved_exposure_gap_vs_desired",
        "calibration_achieved_run",
    }
    derived_fields = {"decision_count", "fill_count", "final_equity", "final_performance"}
    represented = set(metric_fields) | set(catalog_direct) | parameters_fields | derived_fields | {"symbol", "asset_label"}
    unrepresented = [name for name in header if name not in represented]
    audit.extra["unrepresented_source_fields"] = unrepresented
    seen: set[str] = set()
    for raw in rows:
        if not raw:
            continue
        row = dict(zip(header, raw))
        case_id = str(row.get("case_id") or "")
        audit.add_row()
        seen.add(case_id)
        record = catalog.get(case_id)
        metric = metrics.get(case_id)
        derived_row = derived.get(case_id) or {}
        if record is None or metric is None:
            audit.mismatch({"case_id": case_id, "problem": "missing canonical case/metrics"})
            continue
        for source_name, target_name in catalog_direct.items():
            expected = record.get(target_name)
            actual_text = row.get(source_name)
            if source_name == "case_index":
                actual = _csv_number(actual_text)
                expected_value = int(expected) if expected is not None else None
                ok = (actual is None and expected_value is None) or (
                    actual is not None and expected_value is not None and int(actual) == expected_value
                )
            else:
                actual = _csv_text(actual_text)
                expected_value = expected
                ok = (actual is None and expected_value is None) or (
                    actual is not None and expected_value is not None and str(actual) == str(expected_value)
                )
            if not ok:
                audit.mismatch({"case_id": case_id, "field": source_name, "expected": _fmt(expected_value), "actual": _fmt(actual)})
        if not _json_equal(_csv_text(row.get("symbol")), assets.get(str(record.get("asset_id")))):
            audit.mismatch({"case_id": case_id, "field": "symbol"})
        if not _json_equal(_csv_text(row.get("asset_label")), (record.get("parameters") or {}).get("asset_label")):
            audit.mismatch({"case_id": case_id, "field": "asset_label"})
        for name in metric_fields:
            expected = metric.get(name)
            actual = _csv_number(row.get(name))
            if expected is None and _csv_text(row.get(name)) is None:
                if expected is not None:
                    audit.mismatch({"case_id": case_id, "field": name, "expected": _fmt(expected), "actual": "NULL"})
                continue
            if not _num_equal(expected, actual, NUMERIC_REL_TOL, NUMERIC_ABS_TOL):
                audit.mismatch({"case_id": case_id, "field": name, "expected": _fmt(expected), "actual": _fmt(actual)})
        parameters = record.get("parameters") or {}
        for name in parameters_fields:
            expected = parameters.get(name)
            actual = _coerce_json_scalar(row.get(name))
            if not _json_equal(expected, actual):
                audit.mismatch({"case_id": case_id, "field": name, "expected": _fmt(expected), "actual": _fmt(actual)})
        if "decision_count" in header:
            actual = _csv_number(row.get("decision_count"))
            if actual is None or int(actual) != int(derived_row.get("decisions", -1)):
                audit.mismatch(
                    {"case_id": case_id, "field": "decision_count", "expected": derived_row.get("decisions"), "actual": _fmt(actual)}
                )
        if "fill_count" in header:
            actual = _csv_number(row.get("fill_count"))
            if actual is None or int(actual) != int(derived_row.get("fills", -1)):
                audit.mismatch(
                    {"case_id": case_id, "field": "fill_count", "expected": derived_row.get("fills"), "actual": _fmt(actual)}
                )
        if "final_equity" in header:
            actual = _csv_number(row.get("final_equity"))
            if not _num_equal(derived_row.get("final_equity"), actual, NUMERIC_REL_TOL, NUMERIC_ABS_TOL):
                audit.mismatch({"case_id": case_id, "field": "final_equity", "actual": _fmt(actual)})
        if "final_performance" in header:
            actual = _csv_number(row.get("final_performance"))
            if not _num_equal(derived_row.get("final_performance"), actual, NUMERIC_REL_TOL, NUMERIC_ABS_TOL):
                audit.mismatch({"case_id": case_id, "field": "final_performance", "actual": _fmt(actual)})
        if "days_at_lower_bound" in header and "days_at_upper_bound" in header and "days_at_bound" in header:
            lower = _csv_number(row.get("days_at_lower_bound"))
            upper = _csv_number(row.get("days_at_upper_bound"))
            bound = _csv_number(row.get("days_at_bound"))
            if None not in (lower, upper, bound) and int(lower) + int(upper) != int(bound):
                audit.mismatch(
                    {
                        "case_id": case_id,
                        "field": "days_at_bound",
                        "lower": lower,
                        "upper": upper,
                        "bound": bound,
                    }
                )
    if seen != set(metrics):
        audit.mismatch({"missing_cases": sorted(set(metrics) - seen)[:5], "extra_cases": sorted(seen - set(metrics))[:5]})
    audit.extra["cases"] = len(seen)
    audit.result(report)


def _iter_case_groups(path: Path) -> Iterator[tuple[str, list[dict[str, str]]]]:
    header, rows = _csv_rows_and_header(path)
    current: str | None = None
    buffer: list[dict[str, str]] = []
    for raw in rows:
        if not raw:
            continue
        row = dict(zip(header, raw))
        case_id = str(row.get("case_id") or "")
        if case_id != current:
            if current is not None:
                yield current, buffer
            current = case_id
            buffer = []
        buffer.append(row)
    if current is not None:
        yield current, buffer


def _compare_grouped_source(
    report: _Report,
    dest: sqlite3.Connection,
    source_root: Path,
    filename: str,
    *,
    check_id: str,
    description: str,
    query: str,
    order_by: str,
    fields: Mapping[str, tuple[str, bool]],
    label_fields: Mapping[str, str] | None,
    catalog: Mapping[str, Mapping[str, Any]],
    assets: Mapping[str, str],
) -> None:
    path = source_root / filename
    if not path.is_file():
        report.failed(check_id, filename, "missing", f"source {filename} missing")
        return
    audit = _Audit(check_id, description)
    seen: set[str] = set()
    for case_id, source_rows in _iter_case_groups(path):
        seen.add(case_id)
        try:
            cursor = dest.execute(query + " ORDER BY " + order_by, (case_id,))
        except sqlite3.Error as exc:
            audit.mismatch({"case_id": case_id, "problem": f"{type(exc).__name__}: {_clip(exc)}"})
            continue
        destination_rows = cursor.fetchall()
        if len(destination_rows) != len(source_rows):
            audit.mismatch(
                {"case_id": case_id, "field": "row_count", "source": len(source_rows), "destination": len(destination_rows)}
            )
        record = catalog.get(case_id) or {}
        if label_fields:
            for source_name, target in label_fields.items():
                expected = record.get(target)
                if target == "symbol":
                    expected = assets.get(str(record.get("asset_id")))
                if source_name == "asset":
                    expected = record.get("asset_id")
                if source_name == "kind":
                    expected = record.get("case_kind")
                if source_name == "case_label":
                    expected = record.get("label")
                actual = source_rows[0].get(source_name) if source_rows else None
                if not _json_equal(expected, _csv_text(actual)):
                    audit.mismatch(
                        {"case_id": case_id, "field": source_name, "expected": _fmt(expected), "actual": _fmt(actual)}
                    )
        for source_row, destination_row in zip(source_rows, destination_rows):
            audit.add_row()
            values = dict(zip([d[0] for d in cursor.description], destination_row))
            for source_name, (target_name, numeric) in fields.items():
                expected = values.get(target_name)
                actual_text = source_row.get(source_name)
                if numeric:
                    actual = _csv_number(actual_text)
                    if expected is None and _csv_text(actual_text) is None:
                        continue
                    if not _num_equal(expected, actual, NUMERIC_REL_TOL, NUMERIC_ABS_TOL):
                        audit.mismatch(
                            {"case_id": case_id, "field": source_name, "expected": _fmt(expected), "actual": _fmt(actual)}
                        )
                else:
                    actual = _csv_text(actual_text)
                    if actual is None and expected is None:
                        continue
                    if str(expected) != str(actual) if expected is not None else actual is not None:
                        audit.mismatch(
                            {"case_id": case_id, "field": source_name, "expected": _fmt(expected), "actual": _fmt(actual)}
                        )
    catalog_ids = set(catalog)
    if seen != catalog_ids:
        audit.mismatch({"missing_cases": sorted(catalog_ids - seen)[:5], "extra_cases": sorted(seen - catalog_ids)[:5]})
    audit.extra["cases"] = len(seen)
    audit.result(report)


def _check_position_csv(report: _Report, dest: sqlite3.Connection, source_root: Path, catalog: Mapping[str, Mapping[str, Any]]) -> None:
    assets = {str(row[0]): str(row[1]) for row in dest.execute("SELECT asset_id, symbol FROM assets")}
    _compare_grouped_source(
        report,
        dest,
        source_root,
        "position_weights.csv",
        check_id="source_csv:position_weights",
        description="every position row/field matches canonical position_weights and the case asset mapping",
        query=(
            "SELECT case_id, timestamp, equity, cash, target_weight, actual_weight, price, quantity "
            "FROM position_weights WHERE case_id=?"
        ),
        order_by="timestamp",
        fields={
            "timestamp": ("timestamp", False),
            "price": ("price", True),
            "target_weight": ("target_weight", True),
            "actual_weight": ("actual_weight", True),
            "cash": ("cash", True),
            "quantity": ("quantity", True),
            "equity": ("equity", True),
        },
        label_fields={"asset": "asset_id", "symbol": "symbol", "kind": "case_kind", "case_label": "label"},
        catalog=catalog,
        assets=assets,
    )


def _check_rebalance_csv(report: _Report, dest: sqlite3.Connection, source_root: Path, catalog: Mapping[str, Mapping[str, Any]]) -> None:
    assets = {str(row[0]): str(row[1]) for row in dest.execute("SELECT asset_id, symbol FROM assets")}
    _compare_grouped_source(
        report,
        dest,
        source_root,
        "rebalance_targets.csv",
        check_id="source_csv:rebalance_targets",
        description="every decision row/field matches canonical rebalance_targets including no-fill trigger rows",
        query=(
            "SELECT case_id, decision_id, timestamp, prior_ref_close, close, sampled_return, "
            "previous_target, new_target, pretrade_weight, trigger_type, target_change "
            "FROM rebalance_targets WHERE case_id=?"
        ),
        order_by="decision_id",
        fields={
            "timestamp": ("timestamp", False),
            "prior_ref_close": ("prior_ref_close", True),
            "close": ("close", True),
            "sampled_return": ("sampled_return", True),
            "previous_target": ("previous_target", True),
            "new_target": ("new_target", True),
            "pretrade_weight": ("pretrade_weight", True),
            "trigger_type": ("trigger_type", False),
            "target_change": ("target_change", True),
        },
        label_fields={"asset": "asset_id", "symbol": "symbol", "kind": "case_kind", "case_label": "label"},
        catalog=catalog,
        assets=assets,
    )


def _check_fills_csv(report: _Report, dest: sqlite3.Connection, source_root: Path, catalog: Mapping[str, Mapping[str, Any]]) -> None:
    assets = {str(row[0]): str(row[1]) for row in dest.execute("SELECT asset_id, symbol FROM assets")}
    _compare_grouped_source(
        report,
        dest,
        source_root,
        "fills.csv",
        check_id="source_csv:fills",
        description="every fill row/field matches canonical fills in original sequence",
        query=(
            "SELECT case_id, fill_id, timestamp, asset_id, side, quantity, reference_price, "
            "fill_price, notional, fee, slippage, cost FROM fills WHERE case_id=?"
        ),
        order_by="fill_id",
        fields={
            "timestamp": ("timestamp", False),
            "side": ("side", False),
            "quantity": ("quantity", True),
            "reference_price": ("reference_price", True),
            "fill_price": ("fill_price", True),
            "notional": ("notional", True),
            "fee": ("fee", True),
            "slippage": ("slippage", True),
            "cost": ("cost", True),
        },
        label_fields={"asset": "asset_id", "symbol": "symbol", "kind": "case_kind", "case_label": "label"},
        catalog=catalog,
        assets=assets,
    )


def _check_equity_csv(
    report: _Report,
    dest: sqlite3.Connection,
    source_root: Path,
    catalog: Mapping[str, Mapping[str, Any]],
) -> None:
    path = source_root / "equity_curves.csv"
    if not path.is_file():
        report.failed("source_csv:equity_curves", "equity_curves.csv", "missing", "source equity curves missing")
        return
    header, rows = _csv_rows_and_header(path)
    if not header or header[0] != "timestamp":
        report.failed("source_csv:equity_curves", "timestamp first", header[:5], "wide equity curves require a timestamp column")
        return
    case_ids = header[1:]
    audit = _Audit(
        "source_csv:equity_curves",
        "wide equity curve values match canonical equity/performance_index for every case and session",
    )
    audit.extra["cases"] = len(case_ids)
    if set(case_ids) != set(catalog):
        audit.mismatch(
            {"missing_cases": sorted(set(catalog) - set(case_ids))[:5], "extra_cases": sorted(set(case_ids) - set(catalog))[:5]}
        )
    by_timestamp: dict[str, dict[str, str]] = {}
    for raw in rows:
        if not raw:
            continue
        timestamp = raw[0]
        by_timestamp[timestamp] = dict(zip(case_ids, raw[1:]))
    if not by_timestamp:
        audit.mismatch({"problem": "no source equity rows"})
        audit.result(report)
        return
    first_timestamp = min(by_timestamp)
    anchors: dict[str, float] = {}
    if _table_exists(dest, "equity_prestart"):
        for case_id, equity in dest.execute("SELECT case_id, equity FROM equity_prestart"):
            if equity is not None:
                anchors[str(case_id)] = float(equity)
    flow_cases: set[str] = set()
    try:
        flow_cases = {
            str(row[0])
            for row in dest.execute("SELECT DISTINCT case_id FROM equity_curves WHERE external_flow IS NOT NULL")
        }
    except sqlite3.Error:
        pass
    for case_id in case_ids:
        try:
            destination_rows = dest.execute(
                "SELECT timestamp, equity, performance_index FROM equity_curves WHERE case_id=? ORDER BY timestamp",
                (case_id,),
            ).fetchall()
        except sqlite3.Error as exc:
            audit.mismatch({"case_id": case_id, "problem": f"{type(exc).__name__}: {_clip(exc)}"})
            continue
        # One pre-start anchor is expected for the optimized archive only.
        anchor = anchors.get(case_id)
        observations = []
        for timestamp, equity, performance_index in destination_rows:
            if timestamp not in by_timestamp:
                if anchor is None or timestamp >= first_timestamp:
                    audit.mismatch({"case_id": case_id, "timestamp": timestamp, "problem": "unexpected extra row"})
                continue
            observations.append((timestamp, equity, performance_index))
        if len(observations) != len(by_timestamp):
            audit.mismatch(
                {"case_id": case_id, "source_rows": len(by_timestamp), "destination_rows": len(observations)}
            )
        for timestamp, equity, performance_index in observations:
            audit.add_row()
            source_value = by_timestamp[timestamp].get(case_id)
            expected = _csv_number(source_value)
            if not _num_equal(expected, equity, NUMERIC_REL_TOL, NUMERIC_ABS_TOL):
                audit.mismatch(
                    {"case_id": case_id, "timestamp": timestamp, "field": "equity", "expected": _fmt(expected), "actual": _fmt(equity)}
                )
            if anchor is None:
                continue
            if case_id in flow_cases:
                # Flow cases are compared against the 0006 canonical row above;
                # the view formula is not assumed valid for them.
                continue
            derived = 100.0 * float(equity) / anchor if equity is not None and anchor else None
            if not _num_equal(derived, performance_index, NUMERIC_REL_TOL, NUMERIC_ABS_TOL):
                audit.mismatch(
                    {
                        "case_id": case_id,
                        "timestamp": timestamp,
                        "field": "performance_index",
                        "expected": _fmt(derived),
                        "actual": _fmt(performance_index),
                    }
                )
    audit.result(report)


def _check_snapshot_csvs(report: _Report, dest: sqlite3.Connection, source_root: Path) -> None:
    mapping = {
        "Close": ("close", True),
        "Open": ("open", True),
        "High": ("high", True),
        "Low": ("low", True),
        "Volume": ("volume", True),
        "Dividends": ("dividends", True),
        "Stock Splits": ("stock_splits", True),
        "Capital Gains": ("capital_gains", True),
    }
    for symbol in SNAPSHOT_SYMBOLS:
        path = source_root / "source_snapshot" / f"{symbol}.csv"
        check_id = f"source_csv:snapshot:{symbol}"
        if not path.is_file():
            report.failed(check_id, path.name, "missing", f"missing immutable snapshot for {symbol}")
            continue
        audit = _Audit(
            check_id,
            f"every {symbol} snapshot price/action field matches canonical input_prices",
        )
        header, rows = _csv_rows_and_header(path)
        missing = sorted(set(mapping) - set(header)) if header else sorted(mapping)
        if missing or "timestamp" not in header:
            audit.mismatch({"missing_columns": missing + ([] if "timestamp" in header else ["timestamp"])})
            audit.result(report)
            continue
        try:
            destination_rows = dest.execute(
                "SELECT timestamp, close, open, high, low, volume, dividends, stock_splits, capital_gains "
                "FROM input_prices WHERE asset_id=? ORDER BY timestamp",
                (symbol,),
            ).fetchall()
        except sqlite3.Error as exc:
            audit.mismatch({"asset": symbol, "problem": f"{type(exc).__name__}: {_clip(exc)}"})
            audit.result(report)
            continue
        source_rows = list(rows)
        if len(source_rows) != len(destination_rows):
            audit.mismatch({"asset": symbol, "source_rows": len(source_rows), "destination_rows": len(destination_rows)})
        for raw, destination_row in zip(source_rows, destination_rows):
            if not raw:
                continue
            row = dict(zip(header, raw))
            audit.add_row()
            if _csv_text(row.get("timestamp")) != str(destination_row[0]):
                audit.mismatch({"asset": symbol, "field": "timestamp", "actual": _fmt(row.get("timestamp"))})
            for index, (source_name, (target, numeric)) in enumerate(mapping.items(), start=1):
                expected = destination_row[index]
                actual = _csv_number(row.get(source_name)) if numeric else _csv_text(row.get(source_name))
                if not _num_equal(expected, actual, NUMERIC_REL_TOL, NUMERIC_ABS_TOL):
                    audit.mismatch(
                        {"asset": symbol, "field": source_name, "expected": _fmt(expected), "actual": _fmt(actual)}
                    )
        audit.extra["rows"] = len(destination_rows)
        audit.result(report)


def _check_diagnostic_locators(report: _Report, dest: sqlite3.Connection, source_root: Path) -> None:
    """Non-canonical diagnostics must remain losslessly reproducible by locator."""

    locator_paths: set[str] = set()
    if _table_exists(dest, "source_files"):
        try:
            locator_paths = {
                str(row[0])
                for row in dest.execute("SELECT relative_path FROM source_files WHERE present=1")
            }
        except sqlite3.Error:
            locator_paths = set()
    diagnostics = (
        "segments.csv",
        "exposure_capture.csv",
        "exposure_return_covariance.csv",
        "fills_by_return_sign.csv",
        "yearly_performance.csv",
        "annual.csv",
        "comparative.csv",
    )
    audit = _Audit(
        "source_diagnostics_locator",
        "non-canonical source diagnostics and analyses remain recoverable from the immutable archive by locator",
    )
    for filename in diagnostics:
        path = source_root / filename
        audit.add_row()
        if not path.is_file():
            audit.mismatch({"file": filename, "problem": "missing source file"})
        elif locator_paths and filename not in locator_paths:
            audit.mismatch({"file": filename, "problem": "not covered by a present source_files locator"})
    audit.result(report)


def _check_source_csvs(report: _Report, dest: sqlite3.Connection, source_root: Path) -> dict[str, Mapping[str, Any]]:
    catalog = _load_catalog(dest)
    _check_case_catalog_csv(report, dest, source_root)
    _check_performance_summary_csv(report, dest, source_root, catalog)
    _check_position_csv(report, dest, source_root, catalog)
    _check_rebalance_csv(report, dest, source_root, catalog)
    _check_fills_csv(report, dest, source_root, catalog)
    _check_equity_csv(report, dest, source_root, catalog)
    _check_snapshot_csvs(report, dest, source_root)
    _check_diagnostic_locators(report, dest, source_root)
    return catalog


# ---------------------------------------------------------------------------
# research outputs
# ---------------------------------------------------------------------------


def _read_research_csv(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle)
        try:
            header = next(reader)
        except StopIteration:
            return [], []
        rows = [dict(zip(header, raw)) for raw in reader if raw]
    return header, rows


def _header_ok(header: Sequence[str], core: Sequence[str], *, exact: bool = False) -> bool:
    if exact:
        return tuple(header) == tuple(core)
    return len(header) >= len(core) and tuple(header[: len(core)]) == tuple(core)


def _require_columns(
    report: _Report,
    check_id: str,
    header: Sequence[str],
    required: Sequence[str],
    *,
    exact: bool = False,
) -> bool:
    ok = _header_ok(header, required, exact=exact)
    (report.passed if ok else report.failed)(
        check_id,
        list(required),
        {"header": list(header), "missing": sorted(set(required) - set(header))},
        "research output header/order",
    )
    return ok


def _numeric_field_ok(value: Any) -> bool:
    return _numeric(value) is not None


def _load_full_series(dest: sqlite3.Connection) -> dict[str, list[tuple[str, float, float, Any]]]:
    result: dict[str, list[tuple[str, float, float, Any]]] = {}
    for case_id, timestamp, equity, performance_index, external_flow in dest.execute(
        "SELECT case_id, timestamp, equity, performance_index, external_flow "
        "FROM equity_curves ORDER BY case_id, timestamp"
    ):
        result.setdefault(str(case_id), []).append(
            (str(timestamp), float(equity), float(performance_index), external_flow)
        )
    return result


def _load_prices(dest: sqlite3.Connection) -> dict[str, list[tuple[str, float]]]:
    result: dict[str, list[tuple[str, float]]] = {}
    for asset_id, timestamp, close in dest.execute(
        "SELECT asset_id, timestamp, close FROM input_prices ORDER BY asset_id, timestamp"
    ):
        result.setdefault(str(asset_id), []).append((str(timestamp), float(close)))
    return result


def _load_fills(dest: sqlite3.Connection) -> dict[str, list[tuple[str, float, float]]]:
    result: dict[str, list[tuple[str, float, float]]] = {}
    for case_id, timestamp, notional, cost in dest.execute(
        "SELECT case_id, timestamp, notional, cost FROM fills ORDER BY case_id, timestamp"
    ):
        result.setdefault(str(case_id), []).append((str(timestamp), float(notional or 0.0), float(cost or 0.0)))
    return result


def _series_window(series: Sequence[tuple[str, float, float, Any]], start: str, end: str) -> list[tuple[str, float, float, Any]]:
    return [row for row in series if start <= row[0] <= end]


def _last_before(series: Sequence[tuple[str, float, float, Any]], date_text: str) -> tuple[str, float, float, Any] | None:
    prior = None
    for row in series:
        if row[0] < date_text:
            prior = row
        else:
            break
    return prior


def _mdd(values: Sequence[float]) -> float:
    peak = None
    worst = 0.0
    for value in values:
        if peak is None or value > peak:
            peak = value
        if peak not in (None, 0):
            worst = min(worst, value / peak - 1.0)
    return worst


def _last_price_at_or_before(prices: Sequence[tuple[str, float]], stamp: str | None) -> float | None:
    if stamp is None:
        return None
    value = None
    for date_text, close in prices:
        if date_text <= stamp:
            value = close
        else:
            break
    return value


def _asset_return_for_window(
    prices: Sequence[tuple[str, float]],
    start: str,
    end: str,
    anchor: str | None,
) -> float | None:
    if not prices or anchor is None:
        return None
    anchor_value = _last_price_at_or_before(prices, anchor)
    end_value = _last_price_at_or_before(prices, end)
    if anchor_value in (None, 0) or end_value is None:
        return None
    return end_value / anchor_value - 1.0


def _check_summary_research(
    report: _Report,
    dest: sqlite3.Connection,
    research: Path,
    catalog: Mapping[str, Mapping[str, Any]],
) -> None:
    path = research / "summary.csv"
    if not path.is_file():
        report.failed("research:summary", "summary.csv", "missing", "mandatory summary missing")
        return
    header, rows = _read_research_csv(path)
    if not _require_columns(report, "research:summary_header", header, SUMMARY_HEADER):
        return
    metrics = _load_metric_rows(dest)
    audit = _Audit("research:summary", "summary rows match canonical metrics and case metadata")
    seen: set[str] = set()
    for row in rows:
        case_id = row.get("case_id") or ""
        audit.add_row()
        seen.add(case_id)
        record = catalog.get(case_id)
        metric = metrics.get(case_id)
        if record is None or metric is None:
            audit.mismatch({"case_id": case_id, "problem": "unknown canonical case"})
            continue
        expected_text = {
            "asset_id": record.get("asset_id"),
            "strategy_label": record.get("label"),
            "case_kind": record.get("case_kind"),
            "start_date": record.get("start_date"),
            "end_date": record.get("end_date"),
        }
        for name, expected in expected_text.items():
            if (row.get(name) or None) != (expected if expected is None else str(expected)):
                audit.mismatch({"case_id": case_id, "field": name, "expected": _fmt(expected), "actual": _fmt(row.get(name))})
        numeric_map = {
            "total_return": "total_return",
            "cagr": "cagr",
            "max_drawdown": "max_drawdown",
            "sharpe": "sharpe",
            "volatility": "volatility",
            "calmar": "calmar",
            "avg_actual_exposure": "avg_actual_exposure",
            "turnover": "annualized_turnover",
            "cost_total": "cost_total",
        }
        for name, metric_name in numeric_map.items():
            if not _num_equal(metric.get(metric_name), _csv_number(row.get(name)), NUMERIC_REL_TOL, NUMERIC_ABS_TOL):
                audit.mismatch(
                    {"case_id": case_id, "field": name, "expected": _fmt(metric.get(metric_name)), "actual": _fmt(row.get(name))}
                )
    if seen != set(catalog):
        audit.mismatch({"missing_cases": sorted(set(catalog) - seen)[:5], "extra_cases": sorted(seen - set(catalog))[:5]})
    audit.extra["cases"] = len(seen)
    audit.result(report)


def _check_comparison_research(
    report: _Report,
    source_root: Path,
    research: Path,
    catalog: Mapping[str, Mapping[str, Any]],
) -> None:
    path = research / "comparison.csv"
    source_path = source_root / "comparative.csv"
    if not path.is_file():
        report.failed("research:comparison", "comparison.csv", "missing", "mandatory comparison missing")
        return
    header, rows = _read_research_csv(path)
    if not _require_columns(report, "research:comparison_header", header, COMPARISON_HEADER):
        return
    audit = _Audit("research:comparison", "comparison pairs reproduce the original comparative analysis")
    source_rows: dict[tuple[str, str], dict[str, str]] = {}
    source_header: list[str] = []
    if source_path.is_file():
        source_header, raw_source_rows = _read_research_csv(source_path)
        for row in raw_source_rows:
            source_rows[(row.get("left_case_id") or "", row.get("right_case_id") or "")] = row
    seen: set[tuple[str, str]] = set()
    for row in rows:
        left = row.get("left_case_id") or ""
        right = row.get("right_case_id") or ""
        audit.add_row()
        seen.add((left, right))
        if left not in catalog or right not in catalog:
            audit.mismatch({"left": left, "right": right, "problem": "unknown case id"})
            continue
        if left == right:
            audit.mismatch({"left": left, "problem": "pair is not distinct"})
        source_row = source_rows.get((left, right))
        if source_row is None:
            audit.mismatch({"left": left, "right": right, "problem": "pair absent from source comparative.csv"})
            continue
        numeric_map = {
            "cagr_left": "cagr_left",
            "cagr_right": "cagr_right",
            "cagr_diff": "cagr_diff",
            "max_drawdown_left": "max_drawdown_left",
            "max_drawdown_right": "max_drawdown_right",
            "max_drawdown_diff": "max_drawdown_diff",
            "sharpe_left": "sharpe_left",
            "sharpe_right": "sharpe_right",
            "sharpe_diff": "sharpe_diff",
            "avg_exposure_left": "avg_exposure_left",
            "avg_exposure_right": "avg_exposure_right",
            "avg_exposure_diff": "avg_exposure_diff",
        }
        for name, source_name in numeric_map.items():
            if not _num_equal(
                _csv_number(source_row.get(source_name)),
                _csv_number(row.get(name)),
                NUMERIC_REL_TOL,
                NUMERIC_ABS_TOL,
            ):
                audit.mismatch(
                    {
                        "pair": [left, right],
                        "field": name,
                        "source": _fmt(source_row.get(source_name)),
                        "actual": _fmt(row.get(name)),
                    }
                )
        if not _num_equal(
            (_csv_number(row.get("cagr_left")) or 0.0) - (_csv_number(row.get("cagr_right")) or 0.0),
            _csv_number(row.get("cagr_diff")),
            NUMERIC_REL_TOL,
            NUMERIC_ABS_TOL,
        ):
            audit.mismatch({"pair": [left, right], "field": "cagr_diff", "problem": "left-right identity"})
        if not _num_equal(
            (_csv_number(row.get("max_drawdown_left")) or 0.0) - (_csv_number(row.get("max_drawdown_right")) or 0.0),
            _csv_number(row.get("max_drawdown_diff")),
            NUMERIC_REL_TOL,
            NUMERIC_ABS_TOL,
        ):
            audit.mismatch({"pair": [left, right], "field": "max_drawdown_diff", "problem": "left-right identity"})
        if not _num_equal(
            (_csv_number(row.get("sharpe_left")) or 0.0) - (_csv_number(row.get("sharpe_right")) or 0.0),
            _csv_number(row.get("sharpe_diff")),
            NUMERIC_REL_TOL,
            NUMERIC_ABS_TOL,
        ):
            audit.mismatch({"pair": [left, right], "field": "sharpe_diff", "problem": "left-right identity"})
        if not _num_equal(
            (_csv_number(row.get("avg_exposure_left")) or 0.0) - (_csv_number(row.get("avg_exposure_right")) or 0.0),
            _csv_number(row.get("avg_exposure_diff")),
            NUMERIC_REL_TOL,
            NUMERIC_ABS_TOL,
        ):
            audit.mismatch({"pair": [left, right], "field": "avg_exposure_diff", "problem": "left-right identity"})
        expected_kind = source_row.get("right_kind") or _case_source_kind(catalog, right)
        if (row.get("benchmark_type") or None) != (expected_kind if expected_kind is None else str(expected_kind)):
            audit.mismatch({"pair": [left, right], "field": "benchmark_type", "expected": expected_kind, "actual": row.get("benchmark_type")})
    if source_rows and seen != set(source_rows):
        audit.mismatch({"missing_pairs": sorted(set(source_rows) - seen)[:5], "extra_pairs": sorted(seen - set(source_rows))[:5]})
    if len({row.get("comparison_id") for row in rows}) != len(rows):
        audit.mismatch({"problem": "comparison_id is not unique"})
    audit.extra["pairs"] = len(seen)
    audit.result(report)


def _check_annual_research(
    report: _Report,
    dest: sqlite3.Connection,
    source_root: Path,
    research: Path,
    catalog: Mapping[str, Mapping[str, Any]],
) -> None:
    path = research / "annual.csv"
    source_path = source_root / "annual.csv"
    if not path.is_file():
        report.failed("research:annual", "annual.csv", "missing", "mandatory annual output missing")
        return
    header, rows = _read_research_csv(path)
    source_style = tuple(header) == tuple(SOURCE_ANNUAL_HEADER)
    if not source_style and not _require_columns(report, "research:annual_header", header, ANNUAL_HEADER):
        return
    if source_style:
        report.passed("research:annual_header", list(SOURCE_ANNUAL_HEADER), list(header), "annual keeps the original calendar columns")
    audit = _Audit("research:annual", "calendar annual rows are unchanged from 0005 and structurally valid")
    source_map: dict[tuple[str, str], dict[str, str]] = {}
    if source_path.is_file():
        source_header, source_rows = _read_research_csv(source_path)
        for row in source_rows:
            source_map[(row.get("case_id") or "", str(row.get("year") or ""))] = row
    seen: set[tuple[str, str]] = set()
    series = _load_full_series(dest)
    for row in rows:
        case_id = row.get("case_id") or ""
        year_text = str(row.get("year") or "")
        audit.add_row()
        key = (case_id, year_text)
        seen.add(key)
        if case_id not in catalog:
            audit.mismatch({"case_id": case_id, "problem": "unknown case"})
            continue
        try:
            year = int(year_text)
        except ValueError:
            audit.mismatch({"case_id": case_id, "field": "year", "value": _fmt(year_text)})
            continue
        source_row = source_map.get(key)
        if source_row is None:
            audit.mismatch({"case_id": case_id, "year": year_text, "problem": "absent from source annual.csv"})
            continue
        if source_style:
            for name in SOURCE_ANNUAL_HEADER:
                actual = row.get(name)
                expected = source_row.get(name)
                if name in {"year", "is_partial"}:
                    if str(actual) != str(expected):
                        audit.mismatch({"case_id": case_id, "year": year_text, "field": name})
                elif _csv_number(expected) is not None or _csv_number(actual) is not None:
                    if not _num_equal(_csv_number(expected), _csv_number(actual), NUMERIC_REL_TOL, NUMERIC_ABS_TOL):
                        audit.mismatch(
                            {"case_id": case_id, "year": year_text, "field": name, "expected": _fmt(expected), "actual": _fmt(actual)}
                        )
                elif (actual or None) != (expected or None):
                    audit.mismatch({"case_id": case_id, "year": year_text, "field": name})
        else:
            mapped = {
                "start_date": "start",
                "end_date": "end",
                "return": "return",
                "max_drawdown": "max_drawdown",
                "sharpe": "sharpe",
                "avg_exposure": "avg_exposure",
                "n_observations": "n_days",
                "is_partial": "is_partial",
            }
            for target, source_name in mapped.items():
                expected = source_row.get(source_name)
                actual = row.get(target)
                if target in {"start_date", "end_date", "is_partial"}:
                    if (actual or None) != (expected or None):
                        audit.mismatch(
                            {"case_id": case_id, "year": year_text, "field": target, "expected": _fmt(expected), "actual": _fmt(actual)}
                        )
                elif not _num_equal(_csv_number(expected), _csv_number(actual), NUMERIC_REL_TOL, NUMERIC_ABS_TOL):
                    audit.mismatch(
                        {"case_id": case_id, "year": year_text, "field": target, "expected": _fmt(expected), "actual": _fmt(actual)}
                    )
        start_date = row.get("start_date") or row.get("start") or ""
        end_date = row.get("end_date") or row.get("end") or ""
        parsed_start, parsed_end = _parse_date(start_date), _parse_date(end_date)
        if parsed_start is None or parsed_end is None or parsed_start.year != year or parsed_end.year != year:
            audit.mismatch({"case_id": case_id, "year": year_text, "problem": "start/end are not within the calendar year"})
        if start_date and end_date and start_date > end_date:
            audit.mismatch({"case_id": case_id, "year": year_text, "problem": "start after end"})
        if "n_observations" in row:
            count = _csv_number(row.get("n_observations"))
            if count is None or count <= 0:
                audit.mismatch({"case_id": case_id, "year": year_text, "problem": "n_observations must be positive"})
        if "is_partial" in row and row.get("is_partial") not in ("0", "1", "False", "True"):
            audit.mismatch({"case_id": case_id, "year": year_text, "problem": "is_partial must be 0/1"})
    if source_map and seen != set(source_map):
        audit.mismatch({"missing_rows": len(set(source_map) - seen), "extra_rows": len(set(seen) - set(source_map))})
    # Every case path must have exactly one row per calendar year.
    for case_id, case_series in series.items():
        if not case_series:
            continue
        first = case_series[0][0]
        last = case_series[-1][0]
        try:
            first_year, last_year = int(first[:4]), int(last[:4])
        except ValueError:
            continue
        expected_years = {str(year) for year in range(first_year, last_year + 1)}
        actual_years = {year_text for case, year_text in seen if case == case_id}
        if expected_years != actual_years:
            audit.mismatch(
                {
                    "case_id": case_id,
                    "missing_years": sorted(expected_years - actual_years)[:5],
                    "extra_years": sorted(actual_years - expected_years)[:5],
                }
            )
    audit.extra["rows"] = len(seen)
    audit.result(report)


def _check_relative_paths(
    report: _Report,
    research: Path,
    catalog: Mapping[str, Mapping[str, Any]],
    series: Mapping[str, Sequence[tuple[str, float, float, Any]]],
) -> None:
    path = research / "relative_paths.csv"
    if not path.is_file():
        report.failed("research:relative_paths", "relative_paths.csv", "missing", "supplementary shared period path data missing")
        return
    header, rows = _read_research_csv(path)
    if not _require_columns(report, "research:relative_paths_header", header, RELATIVE_PATHS_HEADER, exact=True):
        return
    audit = _Audit(
        "research:relative_paths",
        "one shared relative/absolute drawdown series per case from flow-adjusted indices, no NaNs or duplicated dates",
    )
    expected_dates = {case_id: [row[0] for row in values] for case_id, values in series.items()}
    seen_dates: dict[str, list[str]] = {}
    states: dict[str, dict[str, Any]] = {}
    index_cache: dict[str, dict[str, float]] = {}
    for row in rows:
        case_id = row.get("case_id") or ""
        benchmark_id = row.get("benchmark_case_id") or ""
        date_text = row.get("timestamp") or ""
        audit.add_row()
        record = catalog.get(case_id)
        if record is None:
            audit.mismatch({"case_id": case_id, "problem": "unknown case"})
            continue
        expected_benchmark = _bh_case_id(catalog, case_id)
        benchmark_ok = benchmark_id == expected_benchmark
        if record.get("case_kind") == "BH" and benchmark_id == "":
            benchmark_ok = True
        if not benchmark_ok:
            audit.mismatch(
                {"case_id": case_id, "field": "benchmark_case_id", "expected": expected_benchmark, "actual": benchmark_id}
            )
        effective_benchmark = benchmark_id or expected_benchmark
        if case_id not in index_cache:
            index_cache[case_id] = dict((item[0], item[2]) for item in series.get(case_id, []))
        if effective_benchmark not in index_cache:
            index_cache[effective_benchmark] = dict((item[0], item[2]) for item in series.get(effective_benchmark, []))
        strategy_values = index_cache[case_id]
        benchmark_values = index_cache[effective_benchmark]
        if date_text not in strategy_values or date_text not in benchmark_values:
            audit.mismatch({"case_id": case_id, "timestamp": date_text, "problem": "timestamp absent from canonical series"})
            continue
        previous = seen_dates.setdefault(case_id, [])
        if previous and date_text <= previous[-1]:
            audit.mismatch({"case_id": case_id, "timestamp": date_text, "problem": "timestamps not strictly increasing"})
        previous.append(date_text)
        strategy_value = strategy_values[date_text]
        benchmark_value = benchmark_values[date_text]
        if benchmark_value in (None, 0):
            audit.mismatch({"case_id": case_id, "timestamp": date_text, "problem": "zero benchmark index"})
            continue
        relative = strategy_value / benchmark_value
        state = states.setdefault(case_id, {"s_peak": None, "b_peak": None, "r_peak": None})
        state["s_peak"] = strategy_value if state["s_peak"] is None else max(state["s_peak"], strategy_value)
        state["b_peak"] = benchmark_value if state["b_peak"] is None else max(state["b_peak"], benchmark_value)
        state["r_peak"] = relative if state["r_peak"] is None else max(state["r_peak"], relative)
        strategy_expected = strategy_value / state["s_peak"] - 1.0
        benchmark_expected = benchmark_value / state["b_peak"] - 1.0
        relative_expected = relative / state["r_peak"] - 1.0
        fields = {
            "relative_performance": relative,
            "relative_drawdown": relative_expected,
            "strategy_drawdown": strategy_expected,
            "benchmark_drawdown": benchmark_expected,
        }
        for name, expected in fields.items():
            actual = _csv_number(row.get(name))
            if actual is None:
                audit.mismatch({"case_id": case_id, "timestamp": date_text, "field": name, "value": _fmt(row.get(name))})
                continue
            if not _num_equal(expected, actual, PERIOD_REL_TOL, PERIOD_ABS_TOL):
                audit.mismatch(
                    {
                        "case_id": case_id,
                        "timestamp": date_text,
                        "field": name,
                        "expected": _fmt(expected),
                        "actual": _fmt(actual),
                    }
                )
            if name.endswith("_drawdown") and actual > 1e-12:
                audit.mismatch({"case_id": case_id, "timestamp": date_text, "field": name, "problem": "drawdown must be non-positive"})
    for case_id, dates in expected_dates.items():
        actual = seen_dates.get(case_id, [])
        if actual != dates:
            audit.mismatch(
                {
                    "case_id": case_id,
                    "expected_rows": len(dates),
                    "actual_rows": len(actual),
                    "missing_dates": sorted(set(dates) - set(actual))[:3],
                    "extra_dates": sorted(set(actual) - set(dates))[:3],
                }
            )
    audit.extra["cases"] = len(seen_dates)
    audit.result(report)


def _check_regime(
    report: _Report,
    dest: sqlite3.Connection,
    research: Path,
    catalog: Mapping[str, Mapping[str, Any]],
    series: Mapping[str, Sequence[tuple[str, float, float, Any]]],
    prices: Mapping[str, Sequence[tuple[str, float]]],
    fills: Mapping[str, Sequence[tuple[str, float, float]]],
) -> None:
    path = research / "regime.csv"
    if not path.is_file():
        report.failed("research:regime", "regime.csv", "missing", "mandatory event-regime output missing")
        return
    header, rows = _read_research_csv(path)
    if not _require_columns(report, "research:regime_header", header, REGIME_HEADER, exact=True):
        return
    numeric_fields = {
        "n_observations",
        "asset_return",
        "strategy_return",
        "benchmark_return",
        "relative_return",
        "avg_exposure",
        "excess_return",
        "max_drawdown",
        "benchmark_max_drawdown",
        "relative_max_drawdown",
        "start_exposure",
        "end_exposure",
        "fill_count",
        "turnover",
        "cost_total",
        "cost_ratio",
    }
    audit = _Audit(
        "research:regime",
        "regime_registry_v1 rows cover every case x E01-E10 with clipped dates, coverage, returns/MDD and turnover",
    )
    keys: set[tuple[str, str]] = set()
    order: list[tuple[str, str]] = []
    by_case: dict[str, list[dict[str, str]]] = {}
    for row in rows:
        case_id = row.get("case_id") or ""
        regime_id = row.get("regime_id") or ""
        audit.add_row()
        keys.add((case_id, regime_id))
        order.append((case_id, regime_id))
        by_case.setdefault(case_id, []).append(row)
        if case_id not in catalog:
            audit.mismatch({"case_id": case_id, "problem": "unknown case"})
            continue
        record = catalog[case_id]
        definition = EVENT_BY_ID.get(regime_id)
        if definition is None:
            audit.mismatch({"case_id": case_id, "regime_id": regime_id, "problem": "unapproved registry id"})
            continue
        if row.get("rule_id") != REGIME_RULE_ID:
            audit.mismatch({"case_id": case_id, "regime_id": regime_id, "field": "rule_id", "actual": row.get("rule_id")})
        if row.get("requested_start") != definition["requested_start"] or row.get("requested_end") != definition["requested_end"]:
            audit.mismatch(
                {
                    "case_id": case_id,
                    "regime_id": regime_id,
                    "problem": "requested window differs from regime_registry_v1",
                    "actual": [row.get("requested_start"), row.get("requested_end")],
                }
            )
        asset_id = str((catalog.get(case_id) or {}).get("asset_id") or "")
        asset_prices = prices.get(asset_id) or []
        for name in numeric_fields:
            if not _numeric_field_ok(row.get(name)):
                if name == "asset_return" and not (row.get(name) or "").strip():
                    anchor_text = row.get("anchor_date") or ""
                    if not asset_prices or (anchor_text and anchor_text < asset_prices[0][0]):
                        continue
                audit.mismatch({"case_id": case_id, "regime_id": regime_id, "field": name, "value": _fmt(row.get(name))})
        if row.get("is_partial") not in ("0", "1", "False", "True"):
            audit.mismatch({"case_id": case_id, "regime_id": regime_id, "field": "is_partial", "value": row.get("is_partial")})
        start, end = row.get("start_date") or "", row.get("end_date") or ""
        if _parse_date(start) is None or _parse_date(end) is None or start > end:
            audit.mismatch({"case_id": case_id, "regime_id": regime_id, "problem": "invalid actual date range"})
            continue
        if start < definition["requested_start"] or end > definition["requested_end"]:
            audit.mismatch({"case_id": case_id, "regime_id": regime_id, "problem": "actual dates outside requested window"})
        case_series = series.get(case_id) or []
        if not case_series:
            audit.mismatch({"case_id": case_id, "regime_id": regime_id, "problem": "empty canonical series"})
            continue
        coverage_start = record.get("start_date")
        if not coverage_start:
            coverage_start = case_series[1][0] if len(case_series) > 1 else case_series[0][0]
        coverage_end = record.get("end_date") or case_series[-1][0]
        clip_start = max(definition["requested_start"], str(coverage_start))
        clip_end = min(definition["requested_end"], str(coverage_end))
        clipped_start = definition["requested_start"] < str(coverage_start)
        clipped_end = definition["requested_end"] > str(coverage_end)
        window = [item for item in case_series if clip_start <= item[0] <= clip_end] if clip_start <= clip_end else []
        if not window:
            audit.mismatch(
                {"case_id": case_id, "regime_id": regime_id, "problem": "row exists for a non-observable window"}
            )
            continue
        expected_start, expected_end = window[0][0], window[-1][0]
        if start != expected_start or end != expected_end:
            audit.mismatch(
                {
                    "case_id": case_id,
                    "regime_id": regime_id,
                    "field": "clipped_dates",
                    "expected": [expected_start, expected_end],
                    "actual": [start, end],
                }
            )
        expected_partial = int(clipped_start or clipped_end)
        if row.get("is_partial") not in (None, "") and int(float(row.get("is_partial"))) != expected_partial:
            audit.mismatch(
                {"case_id": case_id, "regime_id": regime_id, "field": "is_partial", "expected": expected_partial, "actual": row.get("is_partial")}
            )
        anchor = _last_before(case_series, start)
        if anchor is None:
            anchor = window[0]
            expected_coverage = "first_observation_anchor"
        else:
            if clipped_start and clipped_end:
                expected_coverage = "clipped_both"
            elif clipped_start:
                expected_coverage = "clipped_start"
            elif clipped_end:
                expected_coverage = "clipped_end"
            else:
                expected_coverage = "full"
        if row.get("coverage_status") != expected_coverage:
            audit.mismatch(
                {
                    "case_id": case_id,
                    "regime_id": regime_id,
                    "field": "coverage_status",
                    "expected": expected_coverage,
                    "actual": row.get("coverage_status"),
                }
            )
        if row.get("anchor_date") != anchor[0]:
            audit.mismatch(
                {"case_id": case_id, "regime_id": regime_id, "field": "anchor_date", "expected": anchor[0], "actual": row.get("anchor_date")}
            )
        if not _num_equal(int(_csv_number(row.get("n_observations")) or -1), len(window), 0.0, 0.0):
            audit.mismatch(
                {"case_id": case_id, "regime_id": regime_id, "field": "n_observations", "expected": len(window), "actual": row.get("n_observations")}
            )
        end_row = window[-1]
        strategy_expected = end_row[2] / anchor[2] - 1.0 if anchor[2] else None
        benchmark_id = _bh_case_id(catalog, case_id) or case_id
        benchmark_series = series.get(benchmark_id) or case_series
        benchmark_anchor = _last_before(benchmark_series, start)
        if expected_coverage == "first_observation_anchor":
            benchmark_anchor = _series_window(benchmark_series, start, end)[0]
        benchmark_window = _series_window(benchmark_series, start, end)
        benchmark_expected = None
        if benchmark_anchor is not None and benchmark_window and benchmark_anchor[2]:
            benchmark_expected = benchmark_window[-1][2] / benchmark_anchor[2] - 1.0
        if not _num_equal(strategy_expected, _csv_number(row.get("strategy_return")), PERIOD_REL_TOL, PERIOD_ABS_TOL):
            audit.mismatch(
                {
                    "case_id": case_id,
                    "regime_id": regime_id,
                    "field": "strategy_return",
                    "expected": _fmt(strategy_expected),
                    "actual": row.get("strategy_return"),
                }
            )
        if not _num_equal(benchmark_expected, _csv_number(row.get("benchmark_return")), PERIOD_REL_TOL, PERIOD_ABS_TOL):
            audit.mismatch(
                {
                    "case_id": case_id,
                    "regime_id": regime_id,
                    "field": "benchmark_return",
                    "expected": _fmt(benchmark_expected),
                    "actual": row.get("benchmark_return"),
                }
            )
        strategy_value = _csv_number(row.get("strategy_return"))
        benchmark_value = _csv_number(row.get("benchmark_return"))
        actual_relative = _csv_number(row.get("relative_return"))
        actual_excess = _csv_number(row.get("excess_return"))
        if None not in (strategy_value, benchmark_value):
            if 1.0 + benchmark_value != 0:
                if not _num_equal(
                    (1.0 + strategy_value) / (1.0 + benchmark_value) - 1.0,
                    actual_relative,
                    PERIOD_REL_TOL,
                    PERIOD_ABS_TOL,
                ):
                    audit.mismatch(
                        {"case_id": case_id, "regime_id": regime_id, "field": "relative_return", "problem": "growth-factor identity"}
                    )
            if not _num_equal(strategy_value - benchmark_value, actual_excess, PERIOD_REL_TOL, PERIOD_ABS_TOL):
                audit.mismatch({"case_id": case_id, "regime_id": regime_id, "field": "excess_return", "problem": "S-B identity"})
        strategy_path = [anchor[2]] + [item[2] for item in window]
        strategy_mdd = _mdd(strategy_path)
        if not _num_equal(strategy_mdd, _csv_number(row.get("max_drawdown")), PERIOD_REL_TOL, PERIOD_ABS_TOL):
            audit.mismatch(
                {"case_id": case_id, "regime_id": regime_id, "field": "max_drawdown", "expected": _fmt(strategy_mdd), "actual": row.get("max_drawdown")}
            )
        benchmark_mdd_value = None
        if benchmark_anchor is not None and benchmark_window:
            benchmark_path = [benchmark_anchor[2]] + [item[2] for item in benchmark_window]
            benchmark_mdd_value = _mdd(benchmark_path)
            if not _num_equal(
                benchmark_mdd_value,
                _csv_number(row.get("benchmark_max_drawdown")),
                PERIOD_REL_TOL,
                PERIOD_ABS_TOL,
            ):
                audit.mismatch(
                    {
                        "case_id": case_id,
                        "regime_id": regime_id,
                        "field": "benchmark_max_drawdown",
                        "expected": _fmt(benchmark_mdd_value),
                        "actual": row.get("benchmark_max_drawdown"),
                    }
                )
        ratio_path = [
            strategy_index / benchmark_index
            for strategy_index, benchmark_index in zip(
                [anchor[2]] + [item[2] for item in window],
                ([benchmark_anchor[2]] if benchmark_anchor is not None else []) + [item[2] for item in benchmark_window],
            )
            if benchmark_index not in (None, 0)
        ]
        if len(ratio_path) == len(strategy_path):
            relative_mdd = _mdd(ratio_path)
            if not _num_equal(relative_mdd, _csv_number(row.get("relative_max_drawdown")), PERIOD_REL_TOL, PERIOD_ABS_TOL):
                audit.mismatch(
                    {
                        "case_id": case_id,
                        "regime_id": regime_id,
                        "field": "relative_max_drawdown",
                        "expected": _fmt(relative_mdd),
                        "actual": row.get("relative_max_drawdown"),
                    }
                )
        asset_expected = _asset_return_for_window(asset_prices, start, end, anchor[0])
        asset_text = (row.get("asset_return") or "").strip()
        if asset_expected is None or asset_text == "":
            if asset_expected is not None or asset_text != "":
                audit.mismatch(
                    {
                        "case_id": case_id,
                        "regime_id": regime_id,
                        "field": "asset_return",
                        "expected": _fmt(asset_expected),
                        "actual": row.get("asset_return"),
                    }
                )
        elif not _num_equal(asset_expected, _csv_number(asset_text), PERIOD_REL_TOL, PERIOD_ABS_TOL):
            audit.mismatch(
                {
                    "case_id": case_id,
                    "regime_id": regime_id,
                    "field": "asset_return",
                    "expected": _fmt(asset_expected),
                    "actual": row.get("asset_return"),
                }
            )
        # Exposure: actual weight sums at the boundary dates and mean in-window.
        exposures = _position_rows(dest, case_id, start, end)
        if exposures:
            start_exposure = next((value for date_text, value in exposures if date_text == start), None)
            end_exposure = next((value for date_text, value in exposures if date_text == end), None)
            average = sum(value for _, value in exposures) / len(exposures)
            if not _num_equal(start_exposure, _csv_number(row.get("start_exposure")), PERIOD_REL_TOL, PERIOD_ABS_TOL):
                audit.mismatch(
                    {
                        "case_id": case_id,
                        "regime_id": regime_id,
                        "field": "start_exposure",
                        "expected": _fmt(start_exposure),
                        "actual": row.get("start_exposure"),
                    }
                )
            if not _num_equal(end_exposure, _csv_number(row.get("end_exposure")), PERIOD_REL_TOL, PERIOD_ABS_TOL):
                audit.mismatch(
                    {
                        "case_id": case_id,
                        "regime_id": regime_id,
                        "field": "end_exposure",
                        "expected": _fmt(end_exposure),
                        "actual": row.get("end_exposure"),
                    }
                )
            if not _num_equal(average, _csv_number(row.get("avg_exposure")), PERIOD_REL_TOL, PERIOD_ABS_TOL):
                audit.mismatch(
                    {"case_id": case_id, "regime_id": regime_id, "field": "avg_exposure", "expected": _fmt(average), "actual": row.get("avg_exposure")}
                )
        # Event observation ranges are inclusive: fills cover the actual first
        # observation through the end date (equivalent to (anchor, end]) and
        # mean active NAV is measured over [actual_start, end].
        case_fills = [item for item in (fills.get(case_id) or []) if anchor[0] < item[0] <= end]
        inclusive_nav = [nav for _, nav in _nav_rows(dest, case_id, start, end, inclusive_start=True)]
        means = [sum(inclusive_nav) / len(inclusive_nav)] if inclusive_nav else []
        notional_total = sum(item[1] for item in case_fills)
        cost_total_expected = sum(item[2] for item in case_fills)
        turnover_candidates = [notional_total / mean for mean in means] if means else [0.0]
        cost_ratio_candidates = [cost_total_expected / mean for mean in means] if means else [0.0]
        if not _num_equal(len(case_fills), _csv_number(row.get("fill_count")), 0.0, 0.0):
            audit.mismatch(
                {"case_id": case_id, "regime_id": regime_id, "field": "fill_count", "expected": len(case_fills), "actual": row.get("fill_count")}
            )
        actual_turnover = _csv_number(row.get("turnover"))
        if actual_turnover is None or not any(
            _num_equal(value, actual_turnover, PERIOD_REL_TOL, PERIOD_ABS_TOL) for value in turnover_candidates
        ):
            audit.mismatch(
                {
                    "case_id": case_id,
                    "regime_id": regime_id,
                    "field": "turnover",
                    "expected": [_fmt(value) for value in turnover_candidates],
                    "actual": row.get("turnover"),
                }
            )
        if not _num_equal(cost_total_expected, _csv_number(row.get("cost_total")), PERIOD_REL_TOL, PERIOD_ABS_TOL):
            audit.mismatch(
                {"case_id": case_id, "regime_id": regime_id, "field": "cost_total", "expected": _fmt(cost_total_expected), "actual": row.get("cost_total")}
            )
        actual_ratio = _csv_number(row.get("cost_ratio"))
        if actual_ratio is None or not any(
            _num_equal(value, actual_ratio, PERIOD_REL_TOL, PERIOD_ABS_TOL) for value in cost_ratio_candidates
        ):
            audit.mismatch(
                {
                    "case_id": case_id,
                    "regime_id": regime_id,
                    "field": "cost_ratio",
                    "expected": [_fmt(value) for value in cost_ratio_candidates],
                    "actual": row.get("cost_ratio"),
                }
            )
    expected_keys: set[tuple[str, str]] = set()
    for case_id, values in series.items():
        if not values:
            continue
        record = catalog.get(case_id) or {}
        coverage_start = record.get("start_date") or (values[1][0] if len(values) > 1 else values[0][0])
        coverage_end = record.get("end_date") or values[-1][0]
        dates = [row[0] for row in values]
        for item in EVENT_REGISTRY:
            clip_start = max(item["requested_start"], str(coverage_start))
            clip_end = min(item["requested_end"], str(coverage_end))
            if clip_start <= clip_end and any(clip_start <= date_text <= clip_end for date_text in dates):
                expected_keys.add((case_id, item["regime_id"]))
    if keys != expected_keys:
        audit.mismatch(
            {
                "missing_keys": sorted(expected_keys - keys)[:5],
                "extra_keys": sorted(keys - expected_keys)[:5],
                "expected_rows": len(expected_keys),
            }
        )
    if order != sorted(order):
        audit.mismatch({"problem": "rows are not ordered by case_id, regime_id"})
    audit.extra.update({"cases": len(by_case), "regimes": len(EVENT_REGISTRY), "rows": len(rows)})
    audit.result(report)


def _position_rows(
    dest: sqlite3.Connection,
    case_id: str,
    start: str,
    end: str,
) -> list[tuple[str, float]]:
    return [
        (str(row[0]), float(row[1]))
        for row in dest.execute(
            "SELECT timestamp, actual_weight FROM position_weights "
            "WHERE case_id=? AND timestamp >= ? AND timestamp <= ? AND actual_weight IS NOT NULL "
            "ORDER BY timestamp",
            (case_id, start, end),
        )
    ]


def _nav_rows(
    dest: sqlite3.Connection,
    case_id: str,
    start: str,
    end: str,
    *,
    inclusive_start: bool = True,
) -> list[tuple[str, float]]:
    comparator = ">=" if inclusive_start else ">"
    return [
        (str(row[0]), float(row[1]))
        for row in dest.execute(
            f"SELECT timestamp, equity FROM position_weights "
            f"WHERE case_id=? AND timestamp {comparator} ? AND timestamp <= ? AND equity IS NOT NULL "
            f"ORDER BY timestamp",
            (case_id, start, end),
        )
    ]


def _normalise_index(values: Sequence[float]) -> list[float]:
    """Mirror periods._normalise: rebase the first positive finite value to 100."""

    base = None
    for value in values:
        if value is not None and math.isfinite(float(value)) and float(value) > 0.0:
            base = float(value)
            break
    if base is None:
        return [float("nan")] * len(values)
    return [float(value) / base * 100.0 for value in values]


def _plateau_ge(a: float, b: float) -> bool:
    """Tolerance-aware ``a >= b`` for HWM plateau/recovery comparisons."""

    return a >= b or abs(a - b) <= PLATEAU_TOL * max(1.0, abs(a), abs(b))


def _plateau_lt(a: float, b: float) -> bool:
    return not _plateau_ge(a, b)


def _hwm_episodes(
    dates: Sequence[str],
    strategy: Sequence[float],
    benchmark: Sequence[float],
) -> list[dict[str, Any]]:
    if not dates or len(dates) != len(strategy) or len(dates) != len(benchmark):
        return []
    ratio = [s / b if b not in (None, 0) else 1.0 for s, b in zip(strategy, benchmark)]
    total = len(ratio)
    first = next((index for index, value in enumerate(ratio) if math.isfinite(value)), None)
    if first is None or first == total - 1:
        return []
    episodes: list[dict[str, Any]] = []
    high = float(ratio[first])
    last_peak = first
    in_episode = False
    peak_index = first
    peak_value = high
    trough_index = first
    trough_value = high
    for index in range(first + 1, total):
        value = float(ratio[index])
        if not math.isfinite(value):
            continue
        if _plateau_ge(value, high):
            if in_episode and _plateau_ge(value, peak_value):
                episodes.append(
                    {
                        "peak_index": peak_index,
                        "trough_index": trough_index,
                        "end_index": index,
                        "recovery_index": index,
                        "is_open": 0,
                        "relative_return": trough_value / peak_value - 1.0,
                    }
                )
                in_episode = False
            high = max(high, value)
            # Equal/flat highs move the peak forward: last flat peak wins.
            last_peak = index
        else:
            if not in_episode:
                in_episode = True
                peak_index = last_peak
                peak_value = high
                trough_index = index
                trough_value = value
            elif _plateau_lt(value, trough_value):
                # Earliest trough wins on tolerance-equal values.
                trough_index = index
                trough_value = value
    if in_episode:
        episodes.append(
            {
                "peak_index": peak_index,
                "trough_index": trough_index,
                "end_index": total - 1,
                "recovery_index": None,
                "is_open": 1,
                "relative_return": trough_value / peak_value - 1.0,
            }
        )
    return episodes


def _episode_sort_key(case_id: str, dates: Sequence[str], episode: Mapping[str, Any]) -> tuple[Any, ...]:
    """Deterministic A tie order: return, trough, longer duration, period id."""

    peak_index = int(episode["peak_index"])
    trough_index = int(episode["trough_index"])
    end_text = dates[episode["recovery_index"]] if episode["recovery_index"] is not None else dates[-1]
    start_day = _parse_date(dates[peak_index])
    end_day = _parse_date(end_text)
    duration = (end_day - start_day).days if start_day is not None and end_day is not None else 0
    period_id = f"{case_id}__A_HWM__{dates[peak_index]}__{dates[trough_index]}"
    return (episode["relative_return"], dates[trough_index], -duration, period_id)


def _interval_episodes(
    dates: Sequence[str],
    strategy: Sequence[float],
    benchmark: Sequence[float],
    window: int,
) -> list[tuple[int, int, float]]:
    candidates: list[tuple[int, int, float]] = []
    for end_index in range(window, len(dates)):
        start_index = end_index - window
        s0, s1 = strategy[start_index], strategy[end_index]
        b0, b1 = benchmark[start_index], benchmark[end_index]
        if s0 == 0 or b0 == 0:
            continue
        relative = (s1 / s0) / (b1 / b0) - 1.0
        if relative < 0:
            candidates.append((start_index, end_index, relative))
    candidates.sort(key=lambda item: (item[2], dates[item[1]], dates[item[0]]))
    selected: list[tuple[int, int, float]] = []
    for candidate in candidates:
        if len(selected) >= 3:
            break
        start_index, end_index, _ = candidate
        overlap = False
        for chosen_start, chosen_end, _ in selected:
            if start_index < chosen_end and chosen_start < end_index:
                overlap = True
                break
        if not overlap:
            selected.append(candidate)
    return selected


def _check_underperformance(
    report: _Report,
    dest: sqlite3.Connection,
    research: Path,
    catalog: Mapping[str, Mapping[str, Any]],
    series: Mapping[str, Sequence[tuple[str, float, float, Any]]],
    prices: Mapping[str, Sequence[tuple[str, float]]],
    fills: Mapping[str, Sequence[tuple[str, float, float]]],
) -> None:
    path = research / "underperformance_periods.csv"
    if not path.is_file():
        report.failed("research:underperformance", "underperformance_periods.csv", "missing", "mandatory underperformance output missing")
        return
    header, rows = _read_research_csv(path)
    if not _require_columns(report, "research:underperformance_header", header, UNDERPERFORMANCE_HEADER, exact=True):
        return
    numeric_fields = {
        "rank",
        "window_sessions",
        "relative_return",
        "strategy_return",
        "benchmark_return",
        "asset_return",
        "excess_return",
        "max_drawdown",
        "benchmark_max_drawdown",
        "relative_max_drawdown",
        "mdd_improvement",
        "start_exposure",
        "avg_exposure",
        "end_exposure",
        "n_observations",
        "fill_count",
        "turnover",
        "cost_total",
        "cost_ratio",
    }
    windows = (21, 63, 126, 252)
    audit = _Audit(
        "research:underperformance",
        "HWM_RELATIVE/ROLLING_RETURN reproduce deterministic top-3 periods with open/tie semantics and no invented NaNs",
    )
    grouped: dict[tuple[str, str, str], list[dict[str, str]]] = {}
    ordered: list[tuple[str, str, str, int]] = []
    for row in rows:
        audit.add_row()
        case_id = row.get("case_id") or ""
        method = row.get("method") or ""
        window_text = (row.get("window_sessions") or "").strip()
        window = "" if window_text in ("", "0") else str(int(float(window_text))) if _csv_number(window_text) is not None else window_text
        grouped.setdefault((case_id, method, window), []).append(row)
        rank = _csv_number(row.get("rank"))
        window_order = int(window) if window.isdigit() else 0
        ordered.append((case_id, method, window_order, int(rank) if rank is not None else -1))
        record = catalog.get(case_id)
        if record is None:
            audit.mismatch({"case_id": case_id, "problem": "unknown case"})
            continue
        if record.get("case_kind") == "BH":
            audit.mismatch({"case_id": case_id, "problem": "BH self must be excluded from A/B"})
        benchmark_id = _bh_case_id(catalog, case_id)
        if row.get("benchmark_case_id") != benchmark_id:
            audit.mismatch(
                {"case_id": case_id, "method": method, "field": "benchmark_case_id", "expected": benchmark_id, "actual": row.get("benchmark_case_id")}
            )
        if method not in (METHOD_HWM, METHOD_ROLLING):
            audit.mismatch({"case_id": case_id, "method": method, "problem": "unknown method"})
        if method == METHOD_HWM and window_text not in ("", "0"):
            audit.mismatch({"case_id": case_id, "method": method, "field": "window_sessions", "value": window_text})
        if method == METHOD_ROLLING and window_text not in {str(value) for value in windows}:
            audit.mismatch({"case_id": case_id, "method": method, "field": "window_sessions", "value": window_text})
        for name in numeric_fields:
            if name == "window_sessions" and method == METHOD_HWM:
                continue
            if not _numeric_field_ok(row.get(name)):
                if name == "asset_return" and not (row.get(name) or "").strip():
                    asset_prices = prices.get(str(record.get("asset_id") or "")) or []
                    start_text = row.get("start_date") or ""
                    if not asset_prices or (start_text and start_text < asset_prices[0][0]):
                        continue
                audit.mismatch({"case_id": case_id, "method": method, "field": name, "value": _fmt(row.get(name))})
        start = row.get("start_date") or ""
        trough = row.get("trough_date") or ""
        end = row.get("end_date") or ""
        recovery = row.get("recovery_date") or ""
        is_open = row.get("is_open")
        if is_open not in ("0", "1", "False", "True"):
            audit.mismatch({"case_id": case_id, "method": method, "field": "is_open", "value": is_open})
        open_episode = method == METHOD_HWM and is_open in ("1", "True")
        if open_episode and not end:
            case_series = series.get(case_id) or []
            end = case_series[-1][0] if case_series else ""
        if not (_parse_date(start) and _parse_date(trough) and _parse_date(end)):
            audit.mismatch({"case_id": case_id, "method": method, "problem": "invalid start/trough/end dates"})
            continue
        if not (start <= trough <= end):
            audit.mismatch({"case_id": case_id, "method": method, "problem": "start/trough/end order", "value": [start, trough, end]})
        if method == METHOD_HWM:
            if open_episode:
                if recovery:
                    audit.mismatch({"case_id": case_id, "method": method, "problem": "open episode has a recovery date"})
            else:
                if not recovery:
                    audit.mismatch({"case_id": case_id, "method": method, "problem": "closed episode lacks a recovery date"})
                elif recovery != end:
                    audit.mismatch(
                        {"case_id": case_id, "method": method, "problem": "recovery_date must equal end_date", "value": [recovery, end]}
                    )
        else:
            if recovery:
                audit.mismatch({"case_id": case_id, "method": method, "problem": "rolling period recovery must be NULL"})
            if is_open not in ("0", "False"):
                audit.mismatch({"case_id": case_id, "method": method, "field": "is_open", "value": is_open})
        period_id = row.get("period_id") or ""
        rank_text = str(int(_csv_number(row.get("rank")) or 0))
        if method == METHOD_HWM:
            allowed_ids = {
                f"{case_id}__A_HWM__{start}__{trough}",
                f"{case_id}::{METHOD_HWM}::{rank_text}",
            }
        else:
            allowed_ids = {
                f"{case_id}__B_INTERVAL_{window}__{start}__{end}",
                f"{case_id}::{METHOD_ROLLING}::{window}::{rank_text}",
            }
        if period_id not in allowed_ids:
            audit.mismatch(
                {
                    "case_id": case_id,
                    "method": method,
                    "field": "period_id",
                    "expected": sorted(allowed_ids),
                    "actual": period_id,
                }
            )
        for name in ("max_drawdown", "benchmark_max_drawdown", "relative_max_drawdown"):
            value = _csv_number(row.get(name))
            if value is not None and value > 1e-12:
                audit.mismatch({"case_id": case_id, "method": method, "field": name, "problem": "MDD must be non-positive"})
        if _csv_number(row.get("turnover")) is not None and _csv_number(row.get("turnover")) < -1e-12:
            audit.mismatch({"case_id": case_id, "method": method, "field": "turnover", "problem": "negative turnover"})
        if _csv_number(row.get("cost_total")) is not None and _csv_number(row.get("cost_total")) < -1e-12:
            audit.mismatch({"case_id": case_id, "method": method, "field": "cost_total", "problem": "negative cost"})
        for name in ("avg_exposure", "start_exposure", "end_exposure"):
            value = _csv_number(row.get(name))
            if value is not None and not (-1e-9 <= value <= 1.0 + 1e-9):
                audit.mismatch({"case_id": case_id, "method": method, "field": name, "problem": "exposure outside [0,1]"})
        strategy_return = _csv_number(row.get("strategy_return"))
        benchmark_return = _csv_number(row.get("benchmark_return"))
        relative_return = _csv_number(row.get("relative_return"))
        excess_return = _csv_number(row.get("excess_return"))
        if None not in (strategy_return, benchmark_return, relative_return):
            if 1.0 + benchmark_return != 0 and not _num_equal(
                (1.0 + strategy_return) / (1.0 + benchmark_return) - 1.0,
                relative_return,
                PERIOD_REL_TOL,
                PERIOD_ABS_TOL,
            ):
                audit.mismatch({"case_id": case_id, "method": method, "field": "relative_return", "problem": "growth identity"})
        if None not in (strategy_return, benchmark_return, excess_return):
            if not _num_equal(strategy_return - benchmark_return, excess_return, PERIOD_REL_TOL, PERIOD_ABS_TOL):
                audit.mismatch({"case_id": case_id, "method": method, "field": "excess_return", "problem": "S-B identity"})
        if _csv_number(row.get("mdd_improvement")) is not None:
            improvement = _csv_number(row.get("mdd_improvement"))
            benchmark_mdd = _csv_number(row.get("benchmark_max_drawdown"))
            strategy_mdd = _csv_number(row.get("max_drawdown"))
            if None not in (benchmark_mdd, strategy_mdd) and not _num_equal(
                strategy_mdd - benchmark_mdd, improvement, PERIOD_REL_TOL, PERIOD_ABS_TOL
            ):
                audit.mismatch({"case_id": case_id, "method": method, "field": "mdd_improvement", "problem": "strategy-benchmark identity"})
        ex_post = row.get("is_ex_post_match")
        if ex_post not in ("0", "1", "False", "True"):
            audit.mismatch({"case_id": case_id, "method": method, "field": "is_ex_post_match", "value": ex_post})

    # Rank structure and deterministic ordering.
    for key, group in grouped.items():
        case_id, method, window = key
        ranks = sorted(int(_csv_number(row.get("rank")) or -1) for row in group)
        if ranks != list(range(1, len(group) + 1)):
            audit.mismatch({"case_id": case_id, "method": method, "window": window, "problem": "ranks are not 1..n", "ranks": ranks})
        if len(group) > 3:
            audit.mismatch({"case_id": case_id, "method": method, "window": window, "problem": "more than 3 periods"})
        ordered_group = sorted(group, key=lambda item: int(_csv_number(item.get("rank")) or 99))
        returns = [_csv_number(row.get("relative_return")) for row in ordered_group]
        for previous, current in zip(returns, returns[1:]):
            if previous is not None and current is not None and current < previous - PERIOD_ABS_TOL:
                audit.mismatch({"case_id": case_id, "method": method, "window": window, "problem": "rank order not most-negative first"})

    non_bh = [case_id for case_id, record in catalog.items() if record.get("case_kind") != "BH"]
    expected_groups: set[tuple[str, str, str]] = set()

    # Recompute ROLLING_RETURN selections exactly.
    for case_id in non_bh:
        benchmark_id = _bh_case_id(catalog, case_id)
        case_series = series.get(case_id) or []
        benchmark_series = series.get(benchmark_id) or []
        if not case_series or not benchmark_series:
            continue
        dates = [row[0] for row in case_series]
        strategy = [row[2] for row in case_series]
        benchmark_by_date = {row[0]: row[2] for row in benchmark_series}
        benchmark = [benchmark_by_date.get(date_text) for date_text in dates]
        if any(value is None for value in benchmark):
            continue
        clean_benchmark = [float(value) for value in benchmark]
        normalised_strategy = _normalise_index(strategy)
        normalised_benchmark = _normalise_index(clean_benchmark)
        for window in windows:
            expected = _interval_episodes(dates, strategy, clean_benchmark, window)
            if expected:
                expected_groups.add((case_id, METHOD_ROLLING, str(window)))
            actual = sorted(
                grouped.get((case_id, METHOD_ROLLING, str(window)), []),
                key=lambda item: int(_csv_number(item.get("rank")) or 99),
            )
            expected_pairs = [(dates[start], dates[end], relative) for start, end, relative in expected]
            actual_pairs = [
                (row.get("start_date"), row.get("end_date"), _csv_number(row.get("relative_return"))) for row in actual
            ]
            if len(expected_pairs) != len(actual_pairs):
                audit.mismatch(
                    {
                        "case_id": case_id,
                        "window": window,
                        "problem": "selected period count differs",
                        "expected": len(expected_pairs),
                        "actual": len(actual_pairs),
                    }
                )
            for expected_pair, actual_pair in zip(expected_pairs, actual_pairs):
                if expected_pair[0] != actual_pair[0] or expected_pair[1] != actual_pair[1]:
                    audit.mismatch(
                        {"case_id": case_id, "window": window, "expected_dates": expected_pair[:2], "actual_dates": actual_pair[:2]}
                    )
                if not _num_equal(expected_pair[2], actual_pair[2], PERIOD_REL_TOL, PERIOD_ABS_TOL):
                    audit.mismatch(
                        {"case_id": case_id, "window": window, "field": "relative_return", "expected": _fmt(expected_pair[2]), "actual": _fmt(actual_pair[2])}
                    )
            for row in actual:
                start = row.get("start_date") or ""
                end = row.get("end_date") or ""
                if start in dates and end in dates:
                    start_index, end_index = dates.index(start), dates.index(end)
                    if end_index - start_index != window:
                        audit.mismatch(
                            {"case_id": case_id, "window": window, "problem": "interval length mismatch", "dates": [start, end]}
                        )
                    window_ratio = [
                        normalised_strategy[index] / normalised_benchmark[index]
                        for index in range(start_index, end_index + 1)
                    ]
                    expected_trough = dates[start_index + window_ratio.index(min(window_ratio))]
                    if row.get("trough_date") != expected_trough:
                        audit.mismatch(
                            {
                                "case_id": case_id,
                                "window": window,
                                "field": "trough_date",
                                "expected": expected_trough,
                                "actual": row.get("trough_date"),
                            }
                        )
            selected = sorted(
                [(row.get("start_date"), row.get("end_date")) for row in actual],
                key=lambda pair: pair[0],
            )
            for previous, current in zip(selected, selected[1:]):
                if previous[1] is not None and current[0] is not None and current[0] < previous[1]:
                    audit.mismatch({"case_id": case_id, "window": window, "problem": "selected periods overlap", "pair": [previous, current]})

    # Recompute HWM_RELATIVE selections exactly.
    for case_id in non_bh:
        benchmark_id = _bh_case_id(catalog, case_id)
        case_series = series.get(case_id) or []
        benchmark_series = series.get(benchmark_id) or []
        if not case_series or not benchmark_series:
            continue
        benchmark_by_date = {row[0]: row[2] for row in benchmark_series}
        dates = [row[0] for row in case_series]
        strategy = [row[2] for row in case_series]
        benchmark = [benchmark_by_date.get(date_text) for date_text in dates]
        if any(value is None for value in benchmark):
            continue
        episode_strategy = _normalise_index(strategy)
        episode_benchmark = _normalise_index([float(value) for value in benchmark])
        episodes = _hwm_episodes(dates, episode_strategy, episode_benchmark)
        episodes.sort(key=lambda item: _episode_sort_key(case_id, dates, item))
        expected = episodes[:3]
        if expected:
            expected_groups.add((case_id, METHOD_HWM, ""))
        actual = sorted(
            grouped.get((case_id, METHOD_HWM, ""), []),
            key=lambda row: int(_csv_number(row.get("rank")) or 99),
        )
        if len(expected) != len(actual):
            audit.mismatch(
                {
                    "case_id": case_id,
                    "method": METHOD_HWM,
                    "problem": "selected episode count differs",
                    "expected": len(expected),
                    "actual": len(actual),
                }
            )
        for expected_episode, actual_row in zip(expected, actual):
            expected_start = dates[expected_episode["peak_index"]]
            expected_trough = dates[expected_episode["trough_index"]]
            expected_end = (
                dates[expected_episode["recovery_index"]]
                if expected_episode["recovery_index"] is not None
                else dates[-1]
            )
            expected_recovery = dates[expected_episode["recovery_index"]] if expected_episode["recovery_index"] is not None else ""
            if actual_row.get("start_date") != expected_start or actual_row.get("trough_date") != expected_trough:
                audit.mismatch(
                    {
                        "case_id": case_id,
                        "method": METHOD_HWM,
                        "expected": [expected_start, expected_trough],
                        "actual": [actual_row.get("start_date"), actual_row.get("trough_date")],
                    }
                )
            actual_end = (actual_row.get("end_date") or "").strip()
            if expected_episode["recovery_index"] is None and actual_end in ("", "NULL", "None"):
                actual_end = expected_end
            if actual_end != expected_end:
                audit.mismatch(
                    {"case_id": case_id, "method": METHOD_HWM, "field": "end_date", "expected": expected_end, "actual": actual_row.get("end_date")}
                )
            actual_recovery = (actual_row.get("recovery_date") or "").strip()
            if actual_recovery in ("NULL", "None"):
                actual_recovery = ""
            if actual_recovery != expected_recovery:
                audit.mismatch(
                    {
                        "case_id": case_id,
                        "method": METHOD_HWM,
                        "field": "recovery_date",
                        "expected": expected_recovery or "NULL",
                        "actual": actual_row.get("recovery_date"),
                    }
                )
            expected_open = "0" if expected_episode["recovery_index"] is not None else "1"
            if str(actual_row.get("is_open")) not in (expected_open, "False" if expected_open == "0" else "True"):
                audit.mismatch(
                    {"case_id": case_id, "method": METHOD_HWM, "field": "is_open", "expected": expected_open, "actual": actual_row.get("is_open")}
                )
            if not _num_equal(
                expected_episode["relative_return"],
                _csv_number(actual_row.get("relative_return")),
                PERIOD_REL_TOL,
                PERIOD_ABS_TOL,
            ):
                audit.mismatch(
                    {
                        "case_id": case_id,
                        "method": METHOD_HWM,
                        "field": "relative_return",
                        "expected": _fmt(expected_episode["relative_return"]),
                        "actual": actual_row.get("relative_return"),
                    }
                )
            # Peak-to-trough returns and peak-inclusive MDD.
            peak_index = expected_episode["peak_index"]
            trough_index = expected_episode["trough_index"]
            strategy_return_expected = strategy[trough_index] / strategy[peak_index] - 1.0
            benchmark_return_expected = float(benchmark[trough_index]) / float(benchmark[peak_index]) - 1.0
            if not _num_equal(strategy_return_expected, _csv_number(actual_row.get("strategy_return")), PERIOD_REL_TOL, PERIOD_ABS_TOL):
                audit.mismatch(
                    {"case_id": case_id, "method": METHOD_HWM, "field": "strategy_return", "expected": _fmt(strategy_return_expected)}
                )
            if not _num_equal(benchmark_return_expected, _csv_number(actual_row.get("benchmark_return")), PERIOD_REL_TOL, PERIOD_ABS_TOL):
                audit.mismatch(
                    {"case_id": case_id, "method": METHOD_HWM, "field": "benchmark_return", "expected": _fmt(benchmark_return_expected)}
                )
            strategy_mdd_expected = _mdd(strategy[peak_index : trough_index + 1])
            benchmark_mdd_expected = _mdd([float(value) for value in benchmark[peak_index : trough_index + 1]])
            relative_mdd_expected = _mdd(
                [
                    strategy[index] / float(benchmark[index])
                    for index in range(peak_index, trough_index + 1)
                ]
            )
            for name, expected_value in (
                ("max_drawdown", strategy_mdd_expected),
                ("benchmark_max_drawdown", benchmark_mdd_expected),
                ("relative_max_drawdown", relative_mdd_expected),
            ):
                if not _num_equal(expected_value, _csv_number(actual_row.get(name)), PERIOD_REL_TOL, PERIOD_ABS_TOL):
                    audit.mismatch(
                        {"case_id": case_id, "method": METHOD_HWM, "field": name, "expected": _fmt(expected_value), "actual": actual_row.get(name)}
                    )
            asset_id = str(catalog[case_id].get("asset_id") or "")
            price_map = dict(prices.get(asset_id) or [])
            if expected_start in price_map and expected_trough in price_map:
                asset_expected = price_map[expected_trough] / price_map[expected_start] - 1.0
                if not _num_equal(asset_expected, _csv_number(actual_row.get("asset_return")), PERIOD_REL_TOL, PERIOD_ABS_TOL):
                    audit.mismatch(
                        {"case_id": case_id, "method": METHOD_HWM, "field": "asset_return", "expected": _fmt(asset_expected)}
                    )

    # Coverage: present groups must equal the deterministic recomputed set.
    actual_groups = set(grouped)
    missing_groups = sorted(expected_groups - actual_groups)
    extra_groups = sorted(actual_groups - expected_groups)
    if missing_groups or extra_groups:
        audit.mismatch(
            {
                "missing_groups": missing_groups[:5],
                "extra_groups": extra_groups[:5],
                "expected_groups": len(expected_groups),
                "actual_groups": len(actual_groups),
            }
        )
    if ordered != sorted(ordered):
        audit.mismatch({"problem": "rows are not ordered by case_id, method, window, rank"})
    audit.extra.update({"cases": len(non_bh), "rows": len(rows)})
    audit.result(report)


def _check_research_documents(
    report: _Report,
    research: Path,
    *,
    require_documents: bool,
) -> None:
    manifest_path = research / "manifest.json"
    verification_path = research / "verification.json"

    def load(path: Path) -> dict[str, Any] | None:
        try:
            with path.open("r", encoding="utf-8") as handle:
                value = json.load(handle)
            return value if isinstance(value, dict) else None
        except (OSError, ValueError):
            return None

    manifest = load(manifest_path)
    verification = load(verification_path)
    if manifest is None:
        (report.failed if require_documents else report.not_applicable)(
            "research:manifest",
            "manifest.json",
            "missing" if not manifest_path.exists() else "unreadable",
            "research manifest is required for a completed FULL archive",
        )
    else:
        required = (
            "contract_version",
            "profile",
            "schema_version",
            "run_id",
            "strategy_id",
            "revision",
            "mode",
            "status",
            "lineage",
            "execution",
            "inputs",
            "cases",
            "analysis_rules",
            "artifacts",
            "limitations",
        )
        missing = [key for key in required if key not in manifest]
        (report.passed if not missing else report.failed)(
            "research:manifest_schema",
            list(required),
            {"missing": missing, "status": manifest.get("status"), "run_id": manifest.get("run_id")},
            "manifest declares the full contract surface",
        )
        status = str(manifest.get("status") or "")
        (report.passed if status in ("completed", "passed") else report.failed)(
            "research:manifest_status",
            "completed",
            status,
            "research outputs are declared complete",
        )
        (report.passed if str(manifest.get("contract_version")) in (CONTRACT_VERSION, f"v{CONTRACT_VERSION}") else report.failed)(
            "research:manifest_contract_version", CONTRACT_VERSION, manifest.get("contract_version"), "v1.2 research contract"
        )
        (report.passed if manifest.get("profile") in ("FULL", None) else report.failed)(
            "research:manifest_profile", "FULL", manifest.get("profile"), "FULL profile manifest"
        )
        (report.passed if manifest.get("schema_version") in (SCHEMA_VERSION, None) else report.failed)(
            "research:manifest_schema_version", SCHEMA_VERSION, manifest.get("schema_version"), "canonical schema version"
        )
        lineage = manifest.get("lineage")
        if isinstance(lineage, dict):
            source = lineage.get("source_run_id") or lineage.get("source")
            (report.passed if source in (SOURCE_RUN_ID, None) else report.failed)(
                "research:manifest_lineage", SOURCE_RUN_ID, source, "migration lineage names the immutable source run"
            )
            text = json.dumps(lineage, ensure_ascii=False)
            if manifest.get("run_id") == EXPECTED_RUN_ID or source == SOURCE_RUN_ID:
                (report.passed if SOURCE_RUN_ID in text else report.failed)(
                    "research:manifest_source_identity",
                    SOURCE_RUN_ID,
                    "present" if SOURCE_RUN_ID in text else "absent",
                    "manifest lineage records the 0005 source identity",
                )
            else:
                report.not_applicable(
                    "research:manifest_source_identity",
                    SOURCE_RUN_ID,
                    "synthetic fixture",
                    "synthetic manifests are not required to reference the real 0005 identity",
                )
        else:
            report.failed("research:manifest_lineage", "object", type(lineage).__name__, "manifest lineage missing")
        artifacts = manifest.get("artifacts")
        audit = _Audit("research:manifest_artifacts", "every declared artifact hash/bytes/rows matches the file on disk")
        entries: list[tuple[str, Mapping[str, Any]]] = []
        if isinstance(artifacts, dict):
            for name, entry in artifacts.items():
                if isinstance(entry, dict):
                    entries.append((str(name), entry))
        elif isinstance(artifacts, list):
            for entry in artifacts:
                if isinstance(entry, dict):
                    name = entry.get("path") or entry.get("name")
                    if name:
                        entries.append((str(name), entry))
        declared = {name.replace("\\", "/").split("/")[-1] for name, _ in entries}
        for name in MANDATORY_RESEARCH:
            if name == "manifest.json":
                continue
            audit.add_row()
            entry = next((entry for candidate, entry in entries if candidate.replace("\\", "/").split("/")[-1] == name), None)
            path = research / name
            if entry is None:
                audit.mismatch({"file": name, "problem": "not declared in manifest artifacts"})
                continue
            if not path.is_file():
                audit.mismatch({"file": name, "problem": "declared file missing"})
                continue
            digest = _sha256_file(path)
            size = path.stat().st_size
            if entry.get("sha256") and entry.get("sha256") != digest:
                audit.mismatch({"file": name, "field": "sha256", "declared": entry.get("sha256"), "actual": digest})
            if entry.get("bytes") is not None and int(entry["bytes"]) != size:
                audit.mismatch({"file": name, "field": "bytes", "declared": entry.get("bytes"), "actual": size})
            if entry.get("rows") is not None:
                header_count, row_count = _read_research_csv(path)
                if int(entry["rows"]) != len(row_count):
                    audit.mismatch({"file": name, "field": "rows", "declared": entry.get("rows"), "actual": len(row_count)})
        audit.extra["declared"] = len(declared)
        audit.result(report)

    if verification is None:
        (report.failed if require_documents else report.not_applicable)(
            "research:verification",
            "verification.json",
            "missing" if not verification_path.exists() else "unreadable",
            "research verification record is required for a completed FULL archive",
        )
        return
    required = ("run_id", "contract_version", "status", "checks", "limitations")
    missing = [key for key in required if key not in verification]
    (report.passed if not missing else report.failed)(
        "research:verification_schema",
        list(required),
        {"missing": missing, "status": verification.get("status")},
        "verification record declares every check with limitations",
    )
    status = str(verification.get("status") or "")
    (report.passed if status in ("pass", "passed", "completed") else report.failed)(
        "research:verification_status", "pass", status, "verification record is successful"
    )
    checks = verification.get("checks")
    if not isinstance(checks, list) or not checks:
        report.failed("research:verification_checks", "non-empty list", type(checks).__name__, "verification checks missing")
    else:
        invalid = 0
        failed = 0
        ids = set()
        integrity = 0
        foreign = 0
        for check in checks:
            if not isinstance(check, dict):
                invalid += 1
                continue
            if not all(key in check for key in ("check_id", "status", "expected", "actual", "evidence")):
                invalid += 1
                continue
            check_id = str(check.get("check_id"))
            ids.add(check_id)
            lowered = check_id.lower()
            if "integrity" in lowered or "foreign" in lowered:
                integrity += 1
            if "foreign" in lowered:
                foreign += 1
            if check.get("status") not in ("pass", "fail", "not_applicable"):
                invalid += 1
            if check.get("status") == "fail":
                failed += 1
        (report.passed if invalid == 0 and failed == 0 else report.failed)(
            "research:verification_checks",
            {"invalid": 0, "failed": 0},
            {"invalid": invalid, "failed": failed, "checks": len(checks)},
            "all verification checks are well formed and passing",
        )
        (report.passed if ids else report.failed)(
            "research:verification_unique_ids", "unique check ids", len(ids), "check ids are present"
        )
        (report.passed if integrity else report.failed)(
            "research:verification_integrity", "integrity/FK check present", integrity, "DB integrity/foreign-key verification recorded"
        )
        (report.passed if foreign else report.failed)(
            "research:verification_foreign_keys", "foreign-key check present", foreign, "foreign-key verification recorded"
        )

    weakness = research / "weakness_events.csv"
    if weakness.is_file():
        try:
            _, weakness_rows = _read_research_csv(weakness)
        except (OSError, csv.Error):
            weakness_rows = []
        (report.passed if len(weakness_rows) == 0 else report.failed)(
            "research:weakness_renamed",
            "no legacy weakness_events.csv rows",
            len(weakness_rows),
            "weakness_events.csv was replaced by underperformance_periods.csv",
        )
    else:
        report.passed(
            "research:weakness_renamed",
            "legacy file absent",
            "absent",
            "weakness_events.csv was replaced by underperformance_periods.csv",
        )


def _check_required_research_files(report: _Report, research: Path) -> None:
    if not research.is_dir():
        report.failed("research:directory", "existing directory", "missing", "research output directory missing")
        return
    missing = [name for name in MANDATORY_RESEARCH if not (research / name).is_file()]
    (report.passed if not missing else report.failed)(
        "research:mandatory_files",
        list(MANDATORY_RESEARCH),
        {"missing": missing},
        "seven mandatory canonical outputs plus supplementary relative paths are present",
    )
    # No NaN/Inf sentinels anywhere in numeric cells of canonical outputs.
    audit = _Audit("research:no_nan", "canonical research CSV cells contain no NaN/Inf values")
    for name in ("summary.csv", "comparison.csv", "annual.csv", "regime.csv", "underperformance_periods.csv", "relative_paths.csv"):
        path = research / name
        if not path.is_file():
            continue
        try:
            header, rows = _read_research_csv(path)
        except (OSError, csv.Error) as exc:
            audit.mismatch({"file": name, "problem": f"{type(exc).__name__}: {_clip(exc)}"})
            continue
        for row_index, row in enumerate(rows, start=2):
            for field, value in row.items():
                text = (value or "").strip().lower()
                if text in ("nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity"):
                    audit.mismatch({"file": name, "line": row_index, "field": field, "value": value})
                    break
            if audit.mismatches >= MAX_SAMPLES:
                break
    audit.result(report)


def _check_research(
    report: _Report,
    dest: sqlite3.Connection,
    source_root: Path,
    research: Path,
    catalog: Mapping[str, Mapping[str, Any]],
    *,
    require_documents: bool,
) -> None:
    _check_required_research_files(report, research)
    series = _load_full_series(dest)
    prices = _load_prices(dest)
    fills = _load_fills(dest)
    _check_summary_research(report, dest, research, catalog)
    _check_comparison_research(report, source_root, research, catalog)
    _check_annual_research(report, dest, source_root, research, catalog)
    _check_regime(report, dest, research, catalog, series, prices, fills)
    _check_underperformance(report, dest, research, catalog, series, prices, fills)
    _check_relative_paths(report, research, catalog, series)
    _check_research_documents(report, research, require_documents=require_documents)


# ---------------------------------------------------------------------------
# public entry point
# ---------------------------------------------------------------------------


def verify(
    source_db: str | os.PathLike[str],
    dest_db: str | os.PathLike[str],
    source_dir: str | os.PathLike[str],
    research_dir: str | os.PathLike[str],
    *,
    max_mismatches: int = MAX_SAMPLES,
    require_documents: bool = True,
) -> dict[str, Any]:
    """Verify the optimized archive against the 0006 comparator and 0005 source.

    Parameters
    ----------
    source_db:
        Immutable comparator SQLite database (``.20261129-0006.staging/research.sqlite``).
    dest_db:
        Optimized archive under test (``20261129-0007/research.sqlite``).
    source_dir:
        Immutable original CSV run directory (``20261129-0005``).
    research_dir:
        Research output directory produced for the destination run.
    max_mismatches:
        Maximum clipped mismatch samples retained per check.
    require_documents:
        Fail when ``manifest.json``/``verification.json`` are absent.  Set to
        ``False`` for incremental builds that verify data before documents.

    Returns an aggregate, JSON-safe metadata report.  No raw rows are returned.
    """

    report = _Report()
    source_path = Path(source_db)
    dest_path = Path(dest_db)
    source_root = Path(source_dir)
    research_root = Path(research_dir)

    if not source_path.is_file():
        report.failed("source_database", "existing SQLite file", "missing", f"comparator not found: {_clip(source_path)}")
        return _finalize(report)
    if not dest_path.is_file():
        report.failed("destination_database", "existing SQLite file", "missing", f"archive not found: {_clip(dest_path)}")
        return _finalize(report)
    if not source_root.is_dir():
        report.failed("source_archive", "existing directory", "missing", f"source archive not found: {_clip(source_root)}")
        return _finalize(report)
    if source_path.resolve() == dest_path.resolve():
        report.failed("distinct_archive", "separate source and destination", "same path", "verification must not mutate the source archive")
        return _finalize(report)

    source_hash_before = _sha256_file(source_path)
    dest_hash_before = _sha256_file(dest_path)

    try:
        source = _connect_readonly(source_path)
    except sqlite3.Error as exc:
        report.failed("source_database_open", "read-only SQLite connection", f"{type(exc).__name__}: {_clip(exc)}", "cannot open comparator")
        return _finalize(report)
    try:
        dest = _connect_readonly(dest_path)
    except sqlite3.Error as exc:
        source.close()
        report.failed("destination_database_open", "read-only SQLite connection", f"{type(exc).__name__}: {_clip(exc)}", "cannot open archive")
        return _finalize(report)

    try:
        metadata = _metadata(dest)
        _compare_database(report, source, dest, max_mismatches=max(1, int(max_mismatches)))
        _check_database_integrity(report, source, dest)
        _check_expected_counts(report, dest, metadata)
        _check_optimized_structure(report, source, dest, metadata)
        _check_metadata_provenance(report, source, dest, metadata, source_path, source_root, research_root)
        _verify_source_locator(report, dest, source, source_root, metadata)
        catalog = _check_source_csvs(report, dest, source_root)
        _check_research(
            report,
            dest,
            source_root,
            research_root,
            catalog,
            require_documents=require_documents,
        )
    finally:
        source.close()
        dest.close()

    source_hash_after = _sha256_file(source_path)
    dest_hash_after = _sha256_file(dest_path)
    (report.passed if source_hash_before == source_hash_after else report.failed)(
        "source_unchanged",
        source_hash_before,
        source_hash_after,
        "verification is read-only and left the comparator database byte-identical",
    )
    (report.passed if dest_hash_before == dest_hash_after else report.failed)(
        "destination_unchanged",
        dest_hash_before,
        dest_hash_after,
        "verification is read-only and left the optimized archive byte-identical",
    )
    return _finalize(report)


def _finalize(report: _Report) -> dict[str, Any]:
    result = report.result()
    result["contract_version"] = CONTRACT_VERSION
    result["limitations"] = [
        "Verification is read-only and never reruns the strategy or recomputes market data.",
        "Canonical numeric comparisons use 1e-12 relative/absolute tolerance; flow-adjusted indices use 1e-9 only where external flows exist.",
        "Regime and underperformance outputs are validated against regime_registry_v1 and the deterministic HWM_RELATIVE/ROLLING_RETURN rules.",
        "Large original diagnostics are verified by immutable SHA-256 locator rather than by physical duplication in the archive.",
    ]
    return result
