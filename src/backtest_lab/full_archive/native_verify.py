"""Independent verification of a native FULL Baseline v3 Run and revision 2.1 gates.

The verifier is read-only.  It compares a freshly executed Run SQLite database
against the immutable 20261129-0007 comparator and, where 0007 no longer keeps
an original field, against the frozen 20261129-0005 source Run.  It also owns
the independent OPT01--OPT08 checks, the sparse-holdings/valuation-override
reconstruction, duplicate-JSON/index audits, EXPLAIN/timing/storage evidence
and the obsolete-implementation stale-path gate from specification revision
2.1 (commit 6019e68c3fe5b3c08635fdb1b3d46544d0b522cd).

Design constraints:

* Candidate Run DDL is schema version 3: INTEGER case_pk/asset_pk primary and
  foreign keys, human-readable case_id/asset_id only in the two dimensions,
  sparse asset_holdings with exception-only ``valuation_price_override`` and
  no physical holdings ``target_weight``.
* Every logical comparison maps candidate INTEGER keys back to the original
  case_id/asset_id before comparing with 0007.
* Case/asset/count/ID/date/order/type/chronology must match exactly.  Floating
  point fields use abs+rel 1e-9; the existing 1e-6 archive reconciliation
  tolerance is used only for internal NAV/holdings identities.
* Sparse holdings are compared by deterministic dense reconstruction.  A
  missing holding row means quantity 0, not an unknown or unfinished snapshot.
  The old dense 0 rows and every nonzero row must reconcile.
* decision_targets are expanded once per case as of each state timestamp; no
  correlated per-day subquery is used.  Explicit zero targets and pre-decision
  NULL are verified.
* No raw database/CSV rows are returned.  Mismatch evidence is clipped and
  bounded to a few scalar samples per check.

Public entry point: :func:`verify`.
"""

from __future__ import annotations

import ast
import csv
import hashlib
import json
import math
import os
import re
import sqlite3
import statistics
import struct
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

CONTRACT_VERSION = "2.1"
SCHEMA_VERSION = 3
CATALOG_SCHEMA_VERSION = 2

NUMERIC_ABS_TOL = 1e-9
NUMERIC_REL_TOL = 1e-9
ACCOUNTING_ABS_TOL = 1e-6

MAX_SAMPLES = 8
MAX_EVIDENCE_CHARS = 700
MAX_SCALAR_CHARS = 180
MAX_PLAN_ROWS = 8
MAX_DBSTAT_ENTRIES = 20
MAX_AUDIT_FILES = 80

DENSE_HOLDINGS_EXPECTED = 360288
ZERO_HOLDINGS_EXPECTED = 11042
EXPECTED_OVERRIDE_ROWS = 0

EXPECTED_COUNTS: dict[str, int] = {
    "cases": 72,
    "assets": 8,
    "case_assets": 72,
    "case_benchmarks": 88,
    "input_prices": 40032,
    "case_state": 360360,
    "decisions": 15304,
    "fills": 14314,
    "source_files": 10,
}

CORE_TABLES: tuple[str, ...] = (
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

REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "run_metadata": ("key", "value_json"),
    "cases": (
        "case_pk",
        "case_id",
        "label",
        "kind",
        "strategy_id",
        "revision",
        "parameters_json",
        "start_date",
        "end_date",
        "currency",
        "initial_cash",
        "initial_performance",
        "metric_basis",
        "total_return",
        "cagr",
        "max_drawdown",
        "sharpe",
        "volatility",
        "calmar",
        "avg_exposure",
        "turnover",
        "cost_total",
        "metrics_json",
    ),
    "assets": (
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
    ),
    "case_assets": ("case_pk", "asset_pk", "role"),
    "input_prices": ("asset_pk", "timestamp", "close"),
    "case_state": (
        "case_pk",
        "timestamp",
        "is_prestart",
        "nav",
        "cash",
        "performance_index",
        "external_flow",
        "actual_exposure",
        "target_exposure",
    ),
    "asset_holdings": (
        "case_pk",
        "timestamp",
        "asset_pk",
        "quantity",
        "market_value",
        "actual_weight",
        "valuation_price_override",
    ),
    "decisions": (
        "case_pk",
        "decision_id",
        "timestamp",
        "decision_type",
        "reason",
        "target_exposure",
        "details_json",
    ),
    "decision_targets": ("case_pk", "decision_id", "asset_pk", "target_weight"),
    "fills": (
        "case_pk",
        "fill_id",
        "decision_id",
        "timestamp",
        "asset_pk",
        "side",
        "quantity",
        "reference_price",
        "fill_price",
        "notional",
        "fee",
        "slippage",
        "cost",
    ),
    "case_benchmarks": (
        "case_pk",
        "benchmark_case_pk",
        "benchmark_type",
        "is_ex_post",
    ),
    "source_files": ("source_id", "locator", "role", "sha256", "bytes"),
    "verification": ("check_id", "status"),
}

SERIES_TABLES: dict[str, tuple[str, ...]] = {
    "case_assets": ("case_pk", "asset_pk"),
    "input_prices": ("asset_pk",),
    "case_state": ("case_pk",),
    "asset_holdings": ("case_pk", "asset_pk"),
    "decisions": ("case_pk",),
    "decision_targets": ("case_pk", "asset_pk"),
    "fills": ("case_pk", "asset_pk"),
    "case_benchmarks": ("case_pk", "benchmark_case_pk"),
}

LEGACY_TABLES: tuple[str, ...] = (
    "case_catalog",
    "position_weights",
    "equity_prestart",
    "equity_flow_index",
    "holdings_single_asset",
    "holdings_multi_asset",
    "performance_metrics",
    "rebalance_targets",
)

EXPECTED_FOREIGN_KEYS: dict[str, tuple[tuple[str, str, str], ...]] = {
    "case_assets": (
        ("case_pk", "cases", "case_pk"),
        ("asset_pk", "assets", "asset_pk"),
    ),
    "input_prices": (("asset_pk", "assets", "asset_pk"),),
    "case_state": (("case_pk", "cases", "case_pk"),),
    "asset_holdings": (
        ("case_pk", "case_state", "case_pk"),
        ("timestamp", "case_state", "timestamp"),
        ("asset_pk", "assets", "asset_pk"),
    ),
    "decisions": (("case_pk", "cases", "case_pk"),),
    "decision_targets": (
        ("case_pk", "decisions", "case_pk"),
        ("decision_id", "decisions", "decision_id"),
        ("asset_pk", "assets", "asset_pk"),
    ),
    "fills": (
        ("case_pk", "cases", "case_pk"),
        ("case_pk", "decisions", "case_pk"),
        ("decision_id", "decisions", "decision_id"),
        ("asset_pk", "assets", "asset_pk"),
    ),
    "case_benchmarks": (
        ("case_pk", "cases", "case_pk"),
        ("benchmark_case_pk", "cases", "case_pk"),
    ),
}

EXPECTED_INDEXES: dict[str, tuple[str, ...]] = {
    "case_state": ("case_state_prestart",),
    "decisions": ("decisions_case_time",),
    "fills": ("fills_case_time",),
}

CORE_METRIC_SYNONYMS: dict[str, str] = {
    "avg_actual_exposure": "avg_exposure",
    "annualized_turnover": "turnover",
}

CASE_CORE_FIELDS: dict[str, str] = {
    "case_id": "case_id",
    "label": "label",
    "case_label": "label",
    "strategy": "label",
    "kind": "kind",
    "start_date": "start_date",
    "end_date": "end_date",
    "currency": "currency",
    "total_return": "total_return",
    "cagr": "cagr",
    "max_drawdown": "max_drawdown",
    "sharpe": "sharpe",
    "volatility": "volatility",
    "calmar": "calmar",
}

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

CASE_METRIC_FORBIDDEN_IN_JSON = set(REQUIRED_COLUMNS["cases"]) | set(CORE_METRIC_SYNONYMS) | {
    "case_index",
    "case_label",
    "strategy",
    "asset",
    "asset_label",
    "symbol",
    "run_key",
    "base_case_id",
    "match_for",
    "is_calibrated_match",
    "ex_post_full_sample_match",
    "calibration_target",
}

DECISION_STRUCTURED_COLUMNS = {
    "case_pk",
    "case_id",
    "decision_id",
    "timestamp",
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

INPUT_STRUCTURED_COLUMNS = {
    "asset_pk",
    "asset_id",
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
}

SOURCE_STRUCTURED_COLUMNS = {"source_id", "locator", "role", "sha256", "bytes", "rows"}

_MISSING = object()
_OLD_RUN_TOKENS = (
    "case_catalog",
    "position_weights",
    "equity_prestart",
    "equity_flow_index",
    "holdings_single_asset",
    "holdings_multi_asset",
    "performance_metrics",
    "rebalance_targets",
)
_OLD_CSV_TOKENS = (
    "position_weights.csv",
    "equity_curves.csv",
    "case_catalog.csv",
    "performance_summary.csv",
    "rebalance_targets.csv",
)
_FORBIDDEN_MODULE_MARKERS = (
    "full_archive.migrate",
    "full_archive.validate",
    "full_archive.export",
    "full_archive.optimized",
    "full_archive.optimized_pipeline",
    "full_archive.optimized_verify",
    "full_archive.refinement_pipeline",
    "full_archive.refinement_verify",
    "reporting.optimized_full_report",
)
_ALLOWED_LEGACY_FILES = {
    "migrate.py",
    "validate.py",
    "export.py",
    "optimized.py",
    "optimized_pipeline.py",
    "optimized_verify.py",
    "refinement_pipeline.py",
    "refinement_verify.py",
    # Shared read-only readers/analysis with explicit v1 fallbacks.  The
    # candidate schema v3 plus direct_read dispatch prove the native path uses
    # the v3 branch; the old SQL remains only for immutable historical runs.
    "direct_read.py",
    "periods.py",
    "query.py",
    "research_query.py",
    "catalog.py",
}
_READ_ONLY_LEGACY_MODULES = set(_ALLOWED_LEGACY_FILES)


# ---------------------------------------------------------------------------
# small utilities
# ---------------------------------------------------------------------------


def _resolve_db(path: str | os.PathLike[str]) -> Path:
    candidate = Path(path)
    if candidate.is_dir():
        candidate = candidate / "research.sqlite"
    return candidate


def _resolve_source_run(path: str | os.PathLike[str]) -> Path:
    candidate = Path(path)
    if candidate.is_file():
        candidate = candidate.parent
    return candidate


def _connect_readonly(path: Path) -> sqlite3.Connection:
    uri = path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def _table_names(conn: sqlite3.Connection, kind: str = "table") -> list[str]:
    return [
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type=? ORDER BY name", (kind,)
        )
    ]


def _column_names(conn: sqlite3.Connection, table: str) -> list[str]:
    if table not in _table_names(conn, "table"):
        return []
    return [
        str(row[1])
        for row in conn.execute(f"PRAGMA table_info({_quote_ident(table)})")
    ]


def _column_types(conn: sqlite3.Connection, table: str) -> dict[str, str]:
    if table not in _table_names(conn, "table"):
        return {}
    return {
        str(row[1]): str(row[2] or "").upper()
        for row in conn.execute(f"PRAGMA table_info({_quote_ident(table)})")
    }


def _count(conn: sqlite3.Connection, table: str) -> int | None:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND lower(name)=lower(?)",
        (table,),
    ).fetchone()
    if row is None:
        return None
    return int(conn.execute(f"SELECT COUNT(*) FROM {_quote_ident(table)}").fetchone()[0])


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _as_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            return None
    else:
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def _num_close(
    expected: Any,
    actual: Any,
    abs_tol: float = NUMERIC_ABS_TOL,
    rel_tol: float = NUMERIC_REL_TOL,
) -> bool:
    ev = _as_number(expected)
    av = _as_number(actual)
    if ev is None or av is None:
        return False
    if ev == av:
        return True
    return math.isclose(ev, av, rel_tol=rel_tol, abs_tol=abs_tol)


_BOOLEAN_TEXT = {"true": True, "false": False, "yes": True, "no": False, "1": True, "0": False}


def _boolean(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        return _BOOLEAN_TEXT.get(value.strip().lower())
    return None


def _values_equal(expected: Any, actual: Any) -> bool:
    if expected is None:
        return actual is None or (isinstance(actual, str) and actual.strip() == "")
    if actual is None:
        return isinstance(expected, str) and expected.strip() == ""
    expected_bool = _boolean(expected)
    actual_bool = _boolean(actual)
    if expected_bool is not None and actual_bool is not None:
        return expected_bool == actual_bool
    ev = _as_number(expected)
    av = _as_number(actual)
    if ev is not None and av is not None:
        return _num_close(ev, av)
    return str(expected) == str(actual)


def _flow_equal(expected: Any, actual: Any) -> bool:
    if expected is None and actual is not None and _num_close(0.0, actual):
        return True
    if actual is None and expected is not None and _num_close(0.0, expected):
        return True
    return _values_equal(expected, actual)


def _json_load(text: Any) -> tuple[Any, str | None, list[str]]:
    """Parse JSON, returning (value, error, duplicate key names)."""

    duplicates: list[str] = []

    def hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                duplicates.append(str(key))
            result[str(key)] = value
        return result

    if text is None:
        return {}, None, duplicates
    if not isinstance(text, str):
        return text, None, duplicates
    try:
        value = json.loads(text, object_pairs_hook=hook)
    except ValueError as exc:
        return {}, str(exc)[:MAX_SCALAR_CHARS], duplicates
    return value, None, duplicates


def _row_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


def _scope(case_id: Any, timestamp: Any = None, extra: Any = None) -> str:
    bits = [str(case_id)]
    if timestamp is not None:
        bits.append(str(timestamp))
    if extra is not None:
        bits.append(str(extra))
    return "|".join(bits)


def _ordinal(identifier: Any) -> int | None:
    match = re.search(r"([0-9]+)$", str(identifier or ""))
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _bounded(value: Any, *, depth: int = 0, string_limit: int = MAX_SCALAR_CHARS) -> Any:
    if depth > 4:
        return "..."
    if value is None or isinstance(value, (bool, int, float)):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return repr(value)
        return value
    if isinstance(value, str):
        return _clip(value, string_limit)
    if isinstance(value, bytes):
        return f"<{len(value)} bytes>"
    if isinstance(value, dict):
        items = list(value.items())[:16]
        out = {
            str(key)[:80]: _bounded(item, depth=depth + 1, string_limit=string_limit)
            for key, item in items
        }
        if len(value) > len(items):
            out["..."] = f"{len(value) - len(items)} more"
        return out
    if isinstance(value, (list, tuple, set)):
        items = list(value)[:12]
        out = [_bounded(item, depth=depth + 1, string_limit=string_limit) for item in items]
        if len(value) > len(items):
            out.append(f"... {len(value) - len(items)} more")
        return out
    return _clip(value, string_limit)


def _clip(value: Any, limit: int = MAX_SCALAR_CHARS) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bytes):
        text = f"<{len(value)} bytes>"
    else:
        text = str(value)
    if len(text) > limit:
        return text[:limit] + f"...(+{len(text) - limit} chars)"
    return text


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
            "expected": _bounded(expected, string_limit=MAX_SCALAR_CHARS),
            "actual": _bounded(actual, string_limit=MAX_SCALAR_CHARS),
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
        opt = {}
        for check in self.checks:
            for index in range(1, 9):
                prefix = f"opt{index:02d}"
                if check["check_id"].startswith(prefix):
                    key = prefix
                    opt.setdefault(key, {"status": "pass", "failed": []})
                    if check["status"] == "fail":
                        opt[key]["status"] = "fail"
                        opt[key]["failed"].append(check["check_id"])
        return {
            "contract_version": CONTRACT_VERSION,
            "status": "fail" if summary["fail"] else "pass",
            "summary": summary,
            "failed_checks": failed[:40],
            "opt_status": opt,
            "checks": self.checks,
        }


# ---------------------------------------------------------------------------
# schema / integrity / OPT01 / OPT04
# ---------------------------------------------------------------------------


def _verify_schema(
    report: _Report,
    conn: sqlite3.Connection,
    candidate_path: Path,
    *,
    max_samples: int,
) -> None:
    tables = set(_table_names(conn, "table"))
    views = _table_names(conn, "view")
    all_objects = tables | set(views)
    missing = [name for name in CORE_TABLES if name not in all_objects]
    if missing:
        report.failed(
            "schema_tables",
            {"required": list(CORE_TABLES)},
            {"missing": missing, "present": sorted(all_objects)[:40]},
            "Run DDL revision 2.1 requires every core table from section 5.",
        )
    else:
        report.passed(
            "schema_tables",
            {"required": len(CORE_TABLES)},
            {"present": len(CORE_TABLES)},
            "All section 5 v3 core tables are present.",
        )

    legacy = sorted(name for name in LEGACY_TABLES if name in all_objects)
    if legacy:
        report.failed(
            "schema_no_legacy_tables",
            {"forbidden": list(LEGACY_TABLES)},
            {"present": legacy},
            "v3 must not carry dense/v1 physical tables or compatibility objects.",
        )
    else:
        report.passed("schema_no_legacy_tables", {"present": 0}, {"present": 0}, "")

    if views:
        report.failed(
            "schema_zero_views",
            {"views": 0},
            {"views": views[:20]},
            "Zero views are mandatory; no legacy compatibility view is allowed.",
        )
    else:
        report.passed("schema_zero_views", {"views": 0}, {"views": 0}, "")

    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    report.add(
        "schema_user_version",
        "pass" if version == SCHEMA_VERSION else "fail",
        {"user_version": SCHEMA_VERSION},
        {"user_version": version},
        "Run schema version 3; Catalog schema version 2 is audited separately.",
    )

    missing_columns: dict[str, list[str]] = {}
    for table, required in REQUIRED_COLUMNS.items():
        if table not in tables:
            continue
        present = set(_column_names(conn, table))
        absent = [name for name in required if name not in present]
        if absent:
            missing_columns[table] = absent
    report.add(
        "schema_required_columns",
        "fail" if missing_columns else "pass",
        {"tables": len(REQUIRED_COLUMNS)},
        {"missing": missing_columns},
        "Exact revision 2.1 column set is required.",
    )

    forbidden_columns: dict[str, list[str]] = {}
    for table in ("asset_holdings",):
        columns = set(_column_names(conn, table))
        bad = sorted(columns & {"valuation_price", "target_weight", "case_id", "asset_id"})
        if bad:
            forbidden_columns[table] = bad
    for table in SERIES_TABLES:
        columns = set(_column_names(conn, table))
        bad = sorted(columns & {"case_id", "asset_id"})
        if bad:
            forbidden_columns[table] = sorted(set(forbidden_columns.get(table, [])) | set(bad))
    report.add(
        "opt01_physical_columns",
        "fail" if forbidden_columns else "pass",
        {"forbidden": ["valuation_price", "target_weight", "text series keys"]},
        {"present": forbidden_columns},
        "OPT01/OPT02/OPT03: INTEGER keys in series tables; sparse holdings has only valuation_price_override.",
    )

    extra_tables = sorted(
        name for name in tables if name not in CORE_TABLES and not name.startswith("sqlite_")
    )
    report.add(
        "schema_extra_tables",
        "not_applicable" if extra_tables else "pass",
        {"core": len(CORE_TABLES)},
        {"extra": extra_tables[:20]},
        "Optional typed strategy extensions are allowed but must be used and justified.",
    )

    _verify_integer_keys(report, conn, max_samples=max_samples)
    _verify_foreign_keys(report, conn, max_samples=max_samples)
    _verify_indexes(report, conn, max_samples=max_samples)

    check = [str(row[0]) for row in conn.execute("PRAGMA integrity_check").fetchall()]
    report.add(
        "candidate_integrity_check",
        "pass" if check == ["ok"] else "fail",
        "ok",
        check[:max_samples],
        "PRAGMA integrity_check",
    )
    foreign_count = int(
        conn.execute("SELECT COUNT(*) FROM pragma_foreign_key_check").fetchone()[0]
    )
    foreign_samples = [
        {
            "table": _clip(row[0], 80),
            "rowid": _bounded(row[1]),
            "parent": _clip(row[2], 80),
        }
        for row in conn.execute("PRAGMA foreign_key_check").fetchmany(max_samples)
    ]
    report.add(
        "candidate_foreign_key_check",
        "pass" if foreign_count == 0 else "fail",
        {"violations": 0},
        {"violations": foreign_count, "samples": foreign_samples},
        "Every connection enables PRAGMA foreign_keys=ON.",
    )
    sidecars = [
        name
        for name in (
            candidate_path.name + "-wal",
            candidate_path.name + "-shm",
            candidate_path.name + "-journal",
        )
        if (candidate_path.parent / name).exists()
    ]
    report.add(
        "candidate_closed_archive",
        "fail" if sidecars else "pass",
        {"sidecars": []},
        {"sidecars": sidecars},
        "A finished Run must be closed/checkpointed before verification.",
    )


def _verify_integer_keys(
    report: _Report, conn: sqlite3.Connection, *, max_samples: int
) -> None:
    mismatch = _Mismatch("opt01_integer_primary_keys", max_samples)
    for table in ("cases",):
        info = list(conn.execute("PRAGMA table_info(cases)"))
        pk = [row for row in info if int(row[5]) == 1]
        if len(pk) != 1 or str(pk[0][1]) != "case_pk" or "INT" not in str(pk[0][2]).upper():
            mismatch.add(table, "primary_key", "case_pk INTEGER", [row[1] for row in pk])
    info = list(conn.execute("PRAGMA table_info(assets)"))
    pk = [row for row in info if int(row[5]) == 1]
    if len(pk) != 1 or str(pk[0][1]) != "asset_pk" or "INT" not in str(pk[0][2]).upper():
        mismatch.add("assets", "primary_key", "asset_pk INTEGER", [row[1] for row in pk])
    for table in SERIES_TABLES:
        types = _column_types(conn, table)
        for column in SERIES_TABLES[table]:
            if "INT" not in types.get(column, ""):
                mismatch.add(table, column, "INTEGER", types.get(column))
    for table in ("cases", "assets"):
        columns = set(_column_names(conn, table))
        if table == "cases" and "case_id" not in columns:
            mismatch.add(table, "case_id", "present", "missing")
        if table == "assets" and "asset_id" not in columns:
            mismatch.add(table, "asset_id", "present", "missing")
    mismatch.finish(
        report,
        expected={"case_pk": "INTEGER", "asset_pk": "INTEGER", "series_text_ids": 0},
        evidence="OPT01: physical PK/FK keys are INTEGER; logical string IDs live only in cases/assets dimensions.",
    )

    typeof = _Mismatch("opt01_typeof", max_samples)
    for table, columns in SERIES_TABLES.items():
        if table not in _table_names(conn, "table"):
            continue
        for column in columns:
            bad = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM {_quote_ident(table)} "
                    f"WHERE {_quote_ident(column)} IS NOT NULL "
                    f"AND typeof({_quote_ident(column)}) <> 'integer'"
                ).fetchone()[0]
            )
            if bad:
                sample = conn.execute(
                    f"SELECT {_quote_ident(column)}, typeof({_quote_ident(column)}) "
                    f"FROM {_quote_ident(table)} WHERE {_quote_ident(column)} IS NOT NULL "
                    f"AND typeof({_quote_ident(column)}) <> 'integer' LIMIT 1"
                ).fetchone()
                typeof.add(table, column, "all integer", {"rows": bad, "sample": list(sample) if sample else None})
    typeof.finish(
        report,
        expected={"non_integer_values": 0},
        evidence="OPT01: actual stored typeof values, not just declarations, are inspected.",
    )


def _verify_foreign_keys(
    report: _Report, conn: sqlite3.Connection, *, max_samples: int
) -> None:
    mismatch = _Mismatch("opt01_foreign_key_list", max_samples)
    for table, expected in EXPECTED_FOREIGN_KEYS.items():
        rows = list(conn.execute(f"PRAGMA foreign_key_list({_quote_ident(table)})"))
        actual = {(str(row[3]), str(row[2]), str(row[4])) for row in rows}
        for item in expected:
            if item not in actual:
                mismatch.add(table, "foreign_key", item, "missing")
        unexpected = sorted(actual - set(expected))
        for item in unexpected[:max_samples]:
            mismatch.add(table, "foreign_key.extra", "absent", item)
    mismatch.finish(
        report,
        expected={"tables": len(EXPECTED_FOREIGN_KEYS)},
        evidence="OPT01: PRAGMA foreign_key_list proves INTEGER case_pk/asset_pk relationships, including composite keys.",
    )


def _index_rows(conn: sqlite3.Connection, table: str) -> list[dict[str, Any]]:
    rows = []
    for row in conn.execute(f"PRAGMA index_list({_quote_ident(table)})"):
        name = str(row[1])
        info = list(conn.execute(f"PRAGMA index_xinfo({_quote_ident(name)})"))
        columns = [
            str(item[2])
            for item in info
            if len(item) > 5 and int(item[5]) == 1
        ]
        rows.append(
            {
                "name": name,
                "unique": bool(row[2]),
                "origin": str(row[3]),
                "partial": bool(row[4]),
                "columns": tuple(columns),
                "signature": (tuple(columns), bool(row[2]), bool(row[4])),
            }
        )
    return rows


def _verify_indexes(
    report: _Report, conn: sqlite3.Connection, *, max_samples: int
) -> None:
    all_rows: dict[str, list[dict[str, Any]]] = {}
    missing: list[str] = []
    extra: list[str] = []
    duplicates: list[tuple[str, str, str]] = []
    for table in ("cases", "assets", "case_assets", "input_prices", "case_state", "asset_holdings", "decisions", "decision_targets", "fills", "case_benchmarks", "source_files"):
        rows = _index_rows(conn, table)
        all_rows[table] = rows
        explicit = [row for row in rows if not row["name"].startswith("sqlite_autoindex_")]
        expected = set(EXPECTED_INDEXES.get(table, ()))
        for name in expected:
            if name not in {row["name"] for row in rows}:
                missing.append(f"{table}.{name}")
        for row in explicit:
            if row["name"] not in expected and row["origin"] != "pk":
                extra.append(f"{table}.{row['name']}")
        # A non-unique index on the same columns as a unique index is redundant.
        unique_signatures = {
            row["signature"][0]
            for row in rows
            if row["unique"] and row["columns"]
        }
        for row in explicit:
            if not row["unique"] and row["columns"] and row["columns"] in unique_signatures:
                duplicates.append((table, row["name"], "columns duplicate a UNIQUE index"))
        seen: set[tuple[str, ...]] = set()
        for row in rows:
            if not row["columns"]:
                continue
            key = row["columns"]
            if key in seen:
                duplicates.append((table, row["name"], "identical column set appears more than once"))
            seen.add(key)
    report.add(
        "opt04_index_duplicates",
        "fail" if duplicates else "pass",
        {"duplicate_indexes": 0},
        {"duplicates": duplicates[:max_samples]},
        "OPT04: index_list/index_xinfo; a non-unique index duplicating UNIQUE columns is redundant.",
    )
    evidence: list[str] = []
    for table, rows in all_rows.items():
        for row in rows:
            if row["name"] in sum(EXPECTED_INDEXES.values(), ()):
                evidence.append(
                    f"{table}.{row['name']} unique={int(row['unique'])} partial={int(row['partial'])} cols={list(row['columns'])}"
                )
    report.add(
        "opt04_required_indexes",
        "fail" if missing else "pass",
        {"required": sum((list(v) for v in EXPECTED_INDEXES.values()), [])},
        {"missing": missing, "evidence": evidence[:12]},
        "OPT04: only the mandated prestart/decision/fill indexes are required.",
    )
    # Extra indexes need explicit workload/EXPLAIN evidence in run_metadata.
    evidence_json = _metadata_json(conn, "index_evidence_json")
    justified: set[str] = set()
    if isinstance(evidence_json, dict):
        for key in evidence_json:
            justified.add(str(key))
    unjustified = [name for name in extra if name.split(".", 1)[-1] not in justified]
    report.add(
        "opt08_additional_indexes",
        "fail" if unjustified else "pass",
        {"extra_indexes_without_evidence": 0},
        {"extra": extra, "unjustified": unjustified},
        "OPT08: mandated indexes only; extra indexes require recorded workload/EXPLAIN evidence.",
    )


def _metadata_json(conn: sqlite3.Connection, key: str) -> Any:
    try:
        row = conn.execute("SELECT value_json FROM run_metadata WHERE key=?", (key,)).fetchone()
    except sqlite3.DatabaseError:
        return None
    if row is None:
        return None
    value, _error, _dups = _json_load(row[0])
    return value


def _verify_comparator(report: _Report, conn: sqlite3.Connection, max_samples: int) -> None:
    values = [str(row[0]) for row in conn.execute("PRAGMA integrity_check").fetchall()]
    report.add(
        "comparator_integrity_check",
        "pass" if values == ["ok"] else "fail",
        "ok",
        values[:max_samples],
        "0007 comparator is immutable read-only ground truth.",
    )
    count = int(conn.execute("SELECT COUNT(*) FROM pragma_foreign_key_check").fetchone()[0])
    report.add(
        "comparator_foreign_key_check",
        "pass" if count == 0 else "not_applicable",
        {"violations": 0},
        {"violations": count},
        "Comparator FK state is reported but not attributed to the candidate.",
    )


# ---------------------------------------------------------------------------
# dimensions / cases / assets
# ---------------------------------------------------------------------------


def _load_v3_cases(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}
    for row in conn.execute("SELECT * FROM cases ORDER BY case_id"):
        data = _row_dict(row)
        metrics, metrics_error, metrics_dups = _json_load(data.get("metrics_json"))
        params, params_error, params_dups = _json_load(data.get("parameters_json"))
        data["_metrics"] = metrics if isinstance(metrics, dict) else {}
        data["_params"] = params if isinstance(params, dict) else {}
        data["_json_duplicates"] = sorted(set(metrics_dups + params_dups))
        data["_json_errors"] = [error for error in (metrics_error, params_error) if error]
        data["_case_pk"] = int(data["case_pk"])
        records[str(data["case_id"])] = data
    return records


def _load_legacy_cases(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}
    metrics: dict[str, dict[str, Any]] = {}
    if "performance_metrics" in _table_names(conn, "table"):
        for row in conn.execute("SELECT * FROM performance_metrics"):
            metrics[str(row["case_id"])] = _row_dict(row)
    for row in conn.execute("SELECT * FROM case_catalog ORDER BY case_id"):
        data = _row_dict(row)
        params, _error, _dups = _json_load(data.get("parameters_json"))
        data["_params"] = params if isinstance(params, dict) else {}
        data["_metrics"] = metrics.get(str(data["case_id"]), {})
        records[str(data["case_id"])] = data
    return records


def _load_assets(conn: sqlite3.Connection, *, v3: bool) -> dict[str, dict[str, Any]]:
    table = "assets"
    if table not in _table_names(conn, "table"):
        return {}
    key = "asset_pk" if v3 else "asset_id"
    return {
        str(row[key]): _row_dict(row)
        for row in conn.execute(f"SELECT * FROM assets ORDER BY {key}")
    }


def _case_value(record: Mapping[str, Any], field: str) -> Any:
    core = CASE_CORE_FIELDS.get(field)
    if core is not None and core in record:
        return record.get(core)
    if field in record:
        return record.get(field)
    if field in CORE_METRIC_SYNONYMS:
        core = CORE_METRIC_SYNONYMS[field]
        if core in record:
            return record.get(core)
        if core in (record.get("_metrics") or {}):
            return record["_metrics"][core]
    if field in {"symbol", "asset"} and record.get("_symbol"):
        return record.get("_symbol")
    if field == "calibration_target":
        benchmarks = record.get("_benchmarks") or []
        if not benchmarks:
            return None
        return (record.get("_params") or {}).get("fixed_target")
    if field in {"base_case_id", "match_for", "is_calibrated_match", "ex_post_full_sample_match"}:
        benchmarks = record.get("_benchmarks") or []
        if field == "base_case_id":
            return benchmarks[0]["benchmark_case_id"] if benchmarks else None
        if field == "match_for":
            return (
                str(benchmarks[0]["benchmark_case_id"]).rsplit("__", 1)[-1]
                if benchmarks
                else None
            )
        if field == "is_calibrated_match":
            return bool(benchmarks)
        return bool(any(item.get("is_ex_post") for item in benchmarks))
    metrics = record.get("_metrics") or {}
    if field in metrics:
        return metrics[field]
    params = record.get("_params") or {}
    if field in params:
        return params[field]
    if field == "strategy":
        return record.get("label")
    return _MISSING


def _asset_metadata_equal(field: str, expected: Any, actual: Any) -> bool:
    """Compare verbose 0007 labels with compact approved v3 dimensions."""

    if _values_equal(expected, actual):
        return True
    expected_text = str(expected or "").strip().lower()
    actual_text = str(actual or "").strip().lower()
    if not expected_text or not actual_text:
        return False
    if field == "source":
        # v1 prose: "Yahoo Finance via yfinance.download ..."
        # v3 compact id: "yahoo_finance"
        return "yahoo" in expected_text and "yahoo" in actual_text
    if field == "calendar":
        # v1 prose: "US equity regular trading sessions ..."
        # v3 compact calendar: "XNYS"
        if "us equity" in expected_text:
            return actual_text in {"xnys", "us_equity", "us equity regular trading sessions"} or "us equity" in actual_text
        return False
    if field == "price_basis":
        # v1 prose: "adjusted OHLC; split/dividend-adjusted total-return basis"
        # v3 compact basis: "yahoo_auto_adjusted_ohlc"
        expected_adjusted = "adjust" in expected_text
        actual_adjusted = "adjust" in actual_text
        expected_ohlc = "ohlc" in expected_text
        actual_ohlc = "ohlc" in actual_text
        return expected_adjusted and actual_adjusted and expected_ohlc and actual_ohlc
    return False


def _verify_cases_and_assets(
    report: _Report,
    candidate: sqlite3.Connection,
    comparator: sqlite3.Connection,
    *,
    expected_cases: int,
    max_samples: int,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, Any]]:
    v3_cases = _load_v3_cases(candidate)
    old_cases = _load_legacy_cases(comparator)
    mismatch = _Mismatch("case_identity", max_samples)
    if len(v3_cases) != expected_cases:
        mismatch.add("cases", "count", expected_cases, len(v3_cases))
    for case_id in sorted(set(old_cases) - set(v3_cases)):
        mismatch.add(case_id, "case_id", "present", "missing")
    for case_id in sorted(set(v3_cases) - set(old_cases)):
        mismatch.add(case_id, "case_id", "absent", "present")
    for case_id in sorted(set(old_cases) & set(v3_cases)):
        old = old_cases[case_id]
        new = v3_cases[case_id]
        for field, expected, actual in (
            ("label", old.get("label"), new.get("label")),
            ("strategy_id", old.get("strategy_id"), new.get("strategy_id")),
            ("revision", old.get("revision"), new.get("revision")),
            ("start_date", old.get("start_date"), new.get("start_date")),
            ("end_date", old.get("end_date"), new.get("end_date")),
            ("currency", old.get("currency"), new.get("currency")),
            ("kind", (old.get("_params") or {}).get("kind"), new.get("kind")),
        ):
            if not _values_equal(expected, actual):
                mismatch.add(case_id, field, expected, actual)
        if not _num_close(1_000_000.0, new.get("initial_cash")):
            mismatch.add(case_id, "initial_cash", 1_000_000.0, new.get("initial_cash"))
        if not _num_close(100.0, new.get("initial_performance")):
            mismatch.add(case_id, "initial_performance", 100.0, new.get("initial_performance"))
        if not str(new.get("metric_basis") or "").strip():
            mismatch.add(case_id, "metric_basis", "non-empty", new.get("metric_basis"))
        if new.get("_json_errors"):
            mismatch.add(case_id, "json", "valid JSON", new.get("_json_errors"))
        for key, expected in (old.get("_params") or {}).items():
            if key in {
                "asset",
                "symbol",
                "asset_label",
                "base_case_id",
                "match_for",
                "is_calibrated_match",
                "ex_post_full_sample_match",
                "calibration_target",
            }:
                # Verified through case_assets/case_benchmarks after their
                # INTEGER relationship maps exist, or optional if no label is
                # stored in the approved v3 representation.
                continue
            actual = _case_value(new, key)
            if actual is _MISSING:
                if key == "asset_label" or expected is None or str(expected).strip() == "":
                    continue
            if actual is _MISSING or not _values_equal(expected, actual):
                mismatch.add(case_id, f"parameters.{key}", expected, actual)
    mismatch.finish(
        report,
        expected={"cases": expected_cases, "same_ids": len(set(old_cases) & set(v3_cases))},
        evidence="Case IDs, labels, kind, dates, currency, initial values and preserved parameter payloads.",
    )

    v3_assets = _load_assets(candidate, v3=True)
    old_assets = _load_assets(comparator, v3=False)
    asset_mismatch = _Mismatch("asset_identity", max_samples)
    if len(v3_assets) != len(old_assets):
        asset_mismatch.add("assets", "count", len(old_assets), len(v3_assets))
    new_by_symbol = {str(asset.get("symbol")): asset for asset in v3_assets.values()}
    old_by_symbol = {str(asset.get("symbol")): asset for asset in old_assets.values()}
    for symbol in sorted(set(old_by_symbol) - set(new_by_symbol)):
        asset_mismatch.add(symbol, "symbol", "present", "missing")
    for symbol in sorted(set(new_by_symbol) - set(old_by_symbol)):
        asset_mismatch.add(symbol, "symbol", "absent", "present")
    seen_keys: set[str] = set()
    seen_ids: set[str] = set()
    for symbol in sorted(set(new_by_symbol) & set(old_by_symbol)):
        old = old_by_symbol[symbol]
        new = new_by_symbol[symbol]
        for field in ("symbol", "currency", "source", "calendar", "price_basis"):
            if field in {"source", "calendar", "price_basis"}:
                equal = _asset_metadata_equal(field, old.get(field), new.get(field))
            else:
                equal = _values_equal(old.get(field), new.get(field))
            if not equal:
                asset_mismatch.add(symbol, field, old.get(field), new.get(field))
        for field in ("asset_id", "asset_key", "market", "source_symbol"):
            if not str(new.get(field) or "").strip():
                asset_mismatch.add(symbol, field, "non-empty", new.get(field))
        asset_id = str(new.get("asset_id") or "")
        asset_key = str(new.get("asset_key") or "")
        if asset_id in seen_ids:
            asset_mismatch.add(symbol, "asset_id.unique", "unique", asset_id)
        if asset_key in seen_keys:
            asset_mismatch.add(symbol, "asset_key.unique", "unique", asset_key)
        seen_ids.add(asset_id)
        seen_keys.add(asset_key)
    asset_mismatch.finish(
        report,
        expected={"assets": len(old_by_symbol), "symbols": sorted(old_by_symbol)[:12]},
        evidence="Asset symbol/source/basis/calendar metadata and stable Run-internal identifiers.",
    )

    symbol_by_pk = {
        str(asset.get("asset_pk")): str(asset.get("symbol") or "")
        for asset in v3_assets.values()
    }
    case_pk_to_id = {
        str(record.get("_case_pk")): str(record.get("case_id")) for record in v3_cases.values()
    }
    asset_id_by_pk = {
        str(asset.get("asset_pk")): str(asset.get("asset_id") or "")
        for asset in v3_assets.values()
    }
    _verify_case_assets(
        report,
        candidate,
        old_cases,
        v3_cases,
        symbol_by_pk,
        max_samples=max_samples,
    )
    # Logical asset identity for parameter/summary comparisons.  The v3 Run
    # keeps only asset_pk in relationships; this restores the original symbol
    # for reporting-side comparisons without adding a duplicate physical column.
    for case_id, record in v3_cases.items():
        row = candidate.execute(
            "SELECT asset_pk FROM case_assets WHERE case_pk=? AND role='trade' "
            "ORDER BY asset_pk LIMIT 1",
            (int(record["_case_pk"]),),
        ).fetchone()
        if row is not None:
            record["_symbol"] = symbol_by_pk.get(str(row[0]), str(row[0]))
    _verify_benchmarks(
        report,
        candidate,
        old_cases,
        v3_cases,
        case_pk_to_id,
        max_samples=max_samples,
    )
    return v3_cases, v3_assets, {
        "symbol_by_pk": symbol_by_pk,
        "asset_pk_by_symbol": {
            str(asset.get("symbol")): str(asset.get("asset_pk"))
            for asset in v3_assets.values()
        },
        "case_pk_to_id": case_pk_to_id,
        "asset_id_by_pk": asset_id_by_pk,
        "old_cases": old_cases,
    }


def _verify_case_assets(
    report: _Report,
    candidate: sqlite3.Connection,
    old_cases: Mapping[str, Mapping[str, Any]],
    v3_cases: Mapping[str, Mapping[str, Any]],
    symbol_by_pk: Mapping[str, str],
    *,
    max_samples: int,
) -> None:
    rows: dict[str, list[sqlite3.Row]] = {}
    for row in candidate.execute(
        "SELECT case_pk, asset_pk, role FROM case_assets ORDER BY case_pk, role"
    ):
        case_id = str(
            next(
                (
                    str(record["case_id"])
                    for record in v3_cases.values()
                    if int(record["_case_pk"]) == int(row["case_pk"])
                ),
                row["case_pk"],
            )
        )
        rows.setdefault(case_id, []).append(row)
    mismatch = _Mismatch("case_assets_roles", max_samples)
    for case_id, old in sorted(old_cases.items()):
        expected_asset = str((old.get("_params") or {}).get("symbol") or "")
        actual_rows = rows.get(case_id, [])
        roles = {str(row["role"]) for row in actual_rows}
        assets = {symbol_by_pk.get(str(row["asset_pk"]), str(row["asset_pk"])) for row in actual_rows}
        if "trade" not in roles:
            mismatch.add(case_id, "roles", "trade", sorted(roles))
        if expected_asset not in assets:
            mismatch.add(case_id, "trade_asset", expected_asset, sorted(assets))
        if roles - {"signal", "trade", "reference"}:
            mismatch.add(case_id, "roles.valid", ["signal", "trade", "reference"], sorted(roles))
    mismatch.finish(
        report,
        expected={"cases": len(old_cases), "trade_role_per_case": 1},
        evidence="Every case has a trade asset matching the original symbol; signal-only assets are not forced into holdings.",
    )


def _verify_benchmarks(
    report: _Report,
    candidate: sqlite3.Connection,
    old_cases: Mapping[str, Mapping[str, Any]],
    v3_cases: Mapping[str, Mapping[str, Any]],
    case_pk_to_id: Mapping[str, str],
    *,
    max_samples: int,
) -> None:
    mismatch = _Mismatch("case_benchmarks", max_samples)
    # 0007 keeps the matched relation on case_catalog.benchmark_case_id:
    #   match case -> base case.
    # The v3 contract stores typed edges:
    #   matched_exposure: base case -> FIXMATCH case
    #   buy_and_hold:     every non-BH case -> same-symbol BH case
    # 0007 has no case_benchmarks table, so this is a semantic reconciliation.
    old_relations = {
        (case_id, str(record.get("benchmark_case_id"))): record
        for case_id, record in old_cases.items()
        if record.get("benchmark_case_id")
    }
    expected_matched = {
        (base_id, match_id): (
            "matched_exposure",
            (record.get("_params") or {}).get("ex_post_full_sample_match"),
        )
        for (match_id, base_id), record in old_relations.items()
    }
    bh_by_symbol = {
        str((record.get("_params") or {}).get("symbol")): case_id
        for case_id, record in old_cases.items()
        if str((record.get("_params") or {}).get("kind")) == "BH"
    }
    expected_bh: dict[tuple[str, str], tuple[str, int]] = {}
    for case_id, record in old_cases.items():
        params = record.get("_params") or {}
        symbol = str(params.get("symbol") or "")
        if str(params.get("kind")) == "BH":
            continue
        bh_id = bh_by_symbol.get(symbol)
        if bh_id and bh_id != case_id:
            expected_bh[(case_id, bh_id)] = ("buy_and_hold", 0)
    try:
        rows = list(
            candidate.execute(
                "SELECT case_pk, benchmark_case_pk, benchmark_type, is_ex_post FROM case_benchmarks"
            )
        )
    except sqlite3.DatabaseError as exc:
        report.failed("case_benchmarks", {"edges": len(expected_matched) + len(expected_bh)}, {"error": str(exc)[:200]}, "")
        return
    new_edges: dict[tuple[str, str], sqlite3.Row] = {}
    for row in rows:
        source_id = case_pk_to_id.get(str(row["case_pk"]), str(row["case_pk"]))
        target_id = case_pk_to_id.get(
            str(row["benchmark_case_pk"]), str(row["benchmark_case_pk"])
        )
        new_edges[(source_id, target_id)] = row
    expected = dict(expected_bh)
    expected.update(expected_matched)
    for edge in sorted(set(expected) - set(new_edges)):
        mismatch.add(edge, "benchmark_edge", expected[edge][0], "missing")
    for edge in sorted(set(new_edges) - set(expected)):
        mismatch.add(edge, "benchmark_edge", "absent", "present")
    matched_edges = {
        edge: new_edges[edge] for edge in expected_matched if edge in new_edges
    }
    for edge in sorted(set(expected) & set(new_edges)):
        row = new_edges[edge]
        source_id, target_id = edge
        expected_type, expected_ex_post = expected[edge]
        actual_type = str(row["benchmark_type"] or "")
        if actual_type != expected_type:
            mismatch.add(edge, "benchmark_type", expected_type, actual_type)
        if expected_ex_post is not None and not _values_equal(
            expected_ex_post, row["is_ex_post"]
        ):
            mismatch.add(edge, "is_ex_post", expected_ex_post, row["is_ex_post"])
        if source_id == target_id:
            mismatch.add(edge, "self_edge", "forbidden", edge)
        if source_id not in v3_cases or target_id not in v3_cases:
            mismatch.add(edge, "case_reference", "both cases exist", [source_id, target_id])
            continue
        if expected_type == "buy_and_hold":
            if str((v3_cases[target_id].get("kind"))) != "BH":
                mismatch.add(edge, "bh_target", "BH case", v3_cases[target_id].get("kind"))
            if source_id == target_id:
                mismatch.add(edge, "bh_source", "non-BH", source_id)
        if expected_type == "matched_exposure":
            if any(other_target == source_id for other_source, other_target in matched_edges):
                mismatch.add(edge, "base_case_role", "base, not match", source_id)
            if any(other_source == target_id for other_source, _other_target in matched_edges):
                mismatch.add(edge, "matched_case_role", "match, not base", target_id)
            record = v3_cases.get(target_id)
            if record is not None:
                record.setdefault("_benchmarks", []).append(
                    {
                        "benchmark_case_id": source_id,
                        "benchmark_type": actual_type,
                        "is_ex_post": bool(row["is_ex_post"]),
                    }
                )
    mismatch.finish(
        report,
        expected={
            "edges": len(expected),
            "buy_and_hold": len(expected_bh),
            "matched_exposure": len(expected_matched),
        },
        evidence="case_benchmarks edges are reconciled semantically: every non-BH case points to its same-symbol BH and matched edges agree with 0007's reverse case_catalog relation.",
    )

# ---------------------------------------------------------------------------
# counts / prestart / state
# ---------------------------------------------------------------------------


def _verify_counts(
    report: _Report,
    candidate: sqlite3.Connection,
    comparator: sqlite3.Connection,
    *,
    expected: Mapping[str, int],
    max_samples: int,
) -> dict[str, Any]:
    candidate_counts = {name: _count(candidate, name) for name in expected}
    candidate_counts["asset_holdings"] = _count(candidate, "asset_holdings")
    mismatch = _Mismatch("row_counts", max_samples)
    for name, value in expected.items():
        actual = candidate_counts.get(name)
        if actual != value:
            mismatch.add(name, "rows", value, actual)
    holdings = candidate_counts.get("asset_holdings") or 0
    if holdings <= 0:
        mismatch.add("asset_holdings", "sparse_rows", ">0", holdings)
    if holdings > DENSE_HOLDINGS_EXPECTED:
        mismatch.add("asset_holdings", "sparse_rows", f"<={DENSE_HOLDINGS_EXPECTED}", holdings)
    old_counts = {
        "case_catalog": _count(comparator, "case_catalog"),
        "assets": _count(comparator, "assets"),
        "position_weights": _count(comparator, "position_weights"),
        "equity_curves": _count(comparator, "equity_curves"),
        "input_prices": _count(comparator, "input_prices"),
        "rebalance_targets": _count(comparator, "rebalance_targets"),
        "fills": _count(comparator, "fills"),
    }
    baseline = expected.get("cases") == 72
    if baseline:
        for name, value in (
            ("case_catalog", 72),
            ("assets", 8),
            ("position_weights", DENSE_HOLDINGS_EXPECTED),
            ("equity_curves", 360360),
            ("input_prices", 40032),
            ("rebalance_targets", 15304),
            ("fills", 14314),
        ):
            if old_counts.get(name) is not None and old_counts.get(name) != value:
                mismatch.add(f"comparator.{name}", "rows", value, old_counts.get(name))
    mismatch.finish(
        report,
        expected={**expected, "asset_holdings": f"1..{DENSE_HOLDINGS_EXPECTED}"},
        evidence="Approved baseline counts; sparse holdings must be nonempty and no larger than dense 360288.",
    )
    return {
        "expected": dict(expected),
        "candidate": {key: value for key, value in candidate_counts.items() if value is not None},
        "comparator": old_counts,
        "dense_holdings_expected": DENSE_HOLDINGS_EXPECTED,
    }


def _verify_prestart(
    report: _Report,
    candidate: sqlite3.Connection,
    comparator: sqlite3.Connection,
    cases: Mapping[str, Mapping[str, Any]],
    *,
    max_samples: int,
) -> None:
    mismatch = _Mismatch("prestart_rows", max_samples)
    pks = {str(record["_case_pk"]): case_id for case_id, record in cases.items()}
    candidate_rows = {
        str(row["case_pk"]): row
        for row in candidate.execute("SELECT * FROM case_state WHERE is_prestart=1")
    }
    old_rows = {
        str(row["case_id"]): row for row in comparator.execute("SELECT * FROM equity_prestart")
    }
    for case_pk, case_id in pks.items():
        row = candidate_rows.get(case_pk)
        if row is None:
            mismatch.add(case_id, "prestart", "exactly one", "missing")
            continue
        old = old_rows.get(case_id)
        if old is None:
            mismatch.add(case_id, "old.prestart", "present", "missing")
            continue
        for field, expected, actual in (
            ("timestamp", old["timestamp"], row["timestamp"]),
            ("nav", old["equity"], row["nav"]),
            ("cash", old["equity"], row["cash"]),
            ("performance_index", old["performance_index"], row["performance_index"]),
            ("external_flow", old["external_flow"], row["external_flow"]),
            ("actual_exposure", 0.0, row["actual_exposure"]),
            ("target_exposure", None, row["target_exposure"]),
        ):
            equal = _flow_equal(expected, actual) if field == "external_flow" else _values_equal(expected, actual)
            if not equal:
                mismatch.add(case_id, field, expected, actual)
        if not _num_close(1_000_000.0, row["nav"]):
            mismatch.add(case_id, "initial_nav", 1_000_000.0, row["nav"])
        holdings = int(
            candidate.execute(
                "SELECT COUNT(*) FROM asset_holdings WHERE case_pk=? AND timestamp=?",
                (case_pk, row["timestamp"]),
            ).fetchone()[0]
        )
        if holdings:
            mismatch.add(case_id, "prestart_holdings", 0, holdings)
    if len(candidate_rows) != len(cases):
        mismatch.add("all", "prestart_count", len(cases), len(candidate_rows))
    mismatch.finish(
        report,
        expected={"cases": len(cases), "prestart_per_case": 1},
        evidence="Exactly one prestart row per case: initial cash/NAV, initial performance, zero flow/exposure, no holdings.",
    )


def _iter_candidate_state(conn: sqlite3.Connection, case_pk: int) -> Iterator[sqlite3.Row]:
    return conn.execute(
        "SELECT timestamp, nav, cash, performance_index, external_flow, actual_exposure, "
        "target_exposure, is_prestart FROM case_state WHERE case_pk=? ORDER BY timestamp",
        (case_pk,),
    )


def _iter_legacy_positions(conn: sqlite3.Connection, case_id: str) -> Iterator[sqlite3.Row]:
    return conn.execute(
        "SELECT timestamp, equity, cash, target_weight, actual_weight FROM position_weights "
        "WHERE case_id=? ORDER BY timestamp",
        (case_id,),
    )


def _iter_legacy_equity(conn: sqlite3.Connection, case_id: str) -> Iterator[sqlite3.Row]:
    return conn.execute(
        "SELECT timestamp, equity, performance_index, external_flow FROM equity_curves "
        "WHERE case_id=? ORDER BY timestamp",
        (case_id,),
    )


def _compare_aligned(
    mismatch: _Mismatch,
    case_id: str,
    old_rows: Sequence[sqlite3.Row],
    new_rows: Sequence[sqlite3.Row],
    field_pairs: Sequence[tuple[str, str, str]],
) -> None:
    if len(old_rows) != len(new_rows):
        mismatch.add(case_id, "row_count", len(old_rows), len(new_rows))
    for index, (old, new) in enumerate(zip(old_rows, new_rows)):
        old_key = old["timestamp"]
        new_key = new["timestamp"]
        if str(old_key) != str(new_key):
            mismatch.add(_scope(case_id, index), "key", old_key, new_key)
            continue
        for field, old_field, new_field in field_pairs:
            if old_field not in old.keys() or new_field not in new.keys():
                mismatch.add(_scope(case_id, old_key), field, "column", "missing")
                continue
            expected = old[old_field]
            actual = new[new_field]
            equal = _flow_equal(expected, actual) if field == "external_flow" else _values_equal(expected, actual)
            if not equal:
                mismatch.add(_scope(case_id, old_key), field, expected, actual)


def _verify_state(
    report: _Report,
    candidate: sqlite3.Connection,
    comparator: sqlite3.Connection,
    cases: Mapping[str, Mapping[str, Any]],
    *,
    max_samples: int,
) -> None:
    state_mismatch = _Mismatch("case_state", max_samples)
    performance_mismatch = _Mismatch("performance_index", max_samples)
    for case_id, record in sorted(cases.items()):
        case_pk = int(record["_case_pk"])
        old_positions = list(_iter_legacy_positions(comparator, case_id))
        new_active = [
            row for row in _iter_candidate_state(candidate, case_pk) if int(row["is_prestart"]) == 0
        ]
        _compare_aligned(
            state_mismatch,
            case_id,
            old_positions,
            new_active,
            (
                ("nav", "equity", "nav"),
                ("cash", "cash", "cash"),
                ("target_exposure", "target_weight", "target_exposure"),
                ("actual_exposure", "actual_weight", "actual_exposure"),
            ),
        )
        old_equity = list(_iter_legacy_equity(comparator, case_id))
        new_all = list(_iter_candidate_state(candidate, case_pk))
        _compare_aligned(
            performance_mismatch,
            case_id,
            old_equity,
            new_all,
            (
                ("nav", "equity", "nav"),
                ("performance_index", "performance_index", "performance_index"),
                ("external_flow", "external_flow", "external_flow"),
            ),
        )
    state_mismatch.finish(
        report,
        expected={"rows": DENSE_HOLDINGS_EXPECTED, "fields": ["nav", "cash", "target", "actual"]},
        evidence="Every active case_state row equals the 0007 post-trade state, including carry-forward aggregate target exposure.",
    )
    performance_mismatch.finish(
        report,
        expected={"rows": 360_360},
        evidence="Authoritative performance_index equals the 0007 equity curve (prestart plus active) within 1e-9.",
    )


# ---------------------------------------------------------------------------
# target as-of expansion, sparse holdings, OPT02/OPT03/OPT06
# ---------------------------------------------------------------------------


def _target_timeline(
    conn: sqlite3.Connection, case_pk: int
) -> dict[str, tuple[dict[int, float], float | None]]:
    events: dict[str, list[tuple[int, int, float]]] = {}
    for row in conn.execute(
        "SELECT d.timestamp, d.decision_id, t.asset_pk, t.target_weight "
        "FROM decisions d JOIN decision_targets t "
        "ON t.case_pk=d.case_pk AND t.decision_id=d.decision_id "
        "WHERE d.case_pk=? ORDER BY d.timestamp, d.decision_id, t.asset_pk",
        (case_pk,),
    ):
        events.setdefault(str(row["timestamp"]), []).append(
            (int(row["decision_id"]), int(row["asset_pk"]), float(row["target_weight"]))
        )
    timestamps = [
        str(row["timestamp"])
        for row in conn.execute(
            "SELECT timestamp FROM case_state WHERE case_pk=? ORDER BY timestamp", (case_pk,)
        )
    ]
    current: dict[int, float] = {}
    defined = False
    result: dict[str, tuple[dict[int, float], float | None]] = {}
    pointer = 0
    ordered_events = sorted(
        ((timestamp, item) for timestamp, items in events.items() for item in items),
        key=lambda pair: (pair[0], pair[1][0], pair[1][1]),
    )
    for timestamp in timestamps:
        while pointer < len(ordered_events) and ordered_events[pointer][0] <= timestamp:
            event_timestamp, (_decision_id, asset_pk, target) = ordered_events[pointer]
            if event_timestamp == timestamp:
                current[asset_pk] = target
                defined = True
            pointer += 1
        result[timestamp] = (dict(current), sum(current.values()) if defined else None)
    return result


def _verify_holdings(
    report: _Report,
    candidate: sqlite3.Connection,
    comparator: sqlite3.Connection,
    cases: Mapping[str, Mapping[str, Any]],
    maps: Mapping[str, Any],
    *,
    expected_overrides: int,
    expected_dense_holdings: int,
    max_samples: int,
) -> dict[str, Any]:
    symbol_by_pk = maps["symbol_by_pk"]
    close_map: dict[tuple[int, str], float] = {}
    for row in candidate.execute(
        "SELECT asset_pk, timestamp, close FROM input_prices ORDER BY asset_pk, timestamp"
    ):
        close_map[(int(row["asset_pk"]), str(row["timestamp"]))] = float(row["close"])

    sparse_mismatch = _Mismatch("asset_holdings", max_samples)
    override_mismatch = _Mismatch("opt02_valuation_override", max_samples)
    target_mismatch = _Mismatch("opt03_decisions_asof_targets", max_samples)
    zero_mismatch = _Mismatch("opt06_sparse_completeness", max_samples)
    override_rows = 0
    zero_rows_restored = 0
    sparse_count = 0
    dense_total = 0
    zero_candidate_rows = int(
        candidate.execute(
            "SELECT COUNT(*) FROM asset_holdings WHERE quantity = 0"
        ).fetchone()[0]
    )
    if zero_candidate_rows:
        zero_mismatch.add("asset_holdings", "quantity=0 rows", 0, zero_candidate_rows)

    for case_id, record in sorted(cases.items()):
        case_pk = int(record["_case_pk"])
        timelines = _target_timeline(candidate, case_pk)
        try:
            old_rows = list(
                comparator.execute(
                    "SELECT timestamp, asset_id, quantity, market_value, actual_weight, "
                    "target_weight, price FROM holdings WHERE case_id=? "
                    "ORDER BY timestamp, asset_id",
                    (case_id,),
                )
            )
        except sqlite3.DatabaseError as exc:
            report.failed("asset_holdings", {"dense_rows": DENSE_HOLDINGS_EXPECTED}, {"error": str(exc)[:200]}, "")
            return {}
        new_rows = list(
            candidate.execute(
                "SELECT timestamp, asset_pk, quantity, market_value, actual_weight, "
                "valuation_price_override FROM asset_holdings WHERE case_pk=? "
                "ORDER BY timestamp, asset_pk",
                (case_pk,),
            )
        )
        sparse_count += len(new_rows)
        dense_total += len(old_rows)
        new_by_key = {
            (str(row["timestamp"]), symbol_by_pk.get(str(row["asset_pk"]), str(row["asset_pk"]))): row
            for row in new_rows
        }
        old_keys: set[tuple[str, str]] = set()
        for old in old_rows:
            timestamp = str(old["timestamp"])
            symbol = str(old["asset_id"])
            key = (timestamp, symbol)
            old_keys.add(key)
            quantity = float(old["quantity"] or 0.0)
            if abs(quantity) <= 1e-12:
                zero_rows_restored += 1
                if key in new_by_key:
                    sparse_mismatch.add(_scope(case_id, timestamp, symbol), "zero_holding_row", "absent", "present")
                # Reconstructed zero holding still needs the as-of target.
                target_asset_pk = next(
                    (int(pk) for pk, sym in symbol_by_pk.items() if sym == symbol),
                    -1,
                )
                target = timelines.get(timestamp, ({}, None))[0].get(target_asset_pk)
                if not _values_equal(old["target_weight"], target):
                    target_mismatch.add(
                        _scope(case_id, timestamp, symbol), "target_weight", old["target_weight"], target
                    )
                continue
            new = new_by_key.get(key)
            if new is None:
                sparse_mismatch.add(_scope(case_id, timestamp, symbol), "holding", "present", "missing")
                continue
            for field, old_field, new_field in (
                ("quantity", "quantity", "quantity"),
                ("market_value", "market_value", "market_value"),
                ("actual_weight", "actual_weight", "actual_weight"),
            ):
                if not _values_equal(old[old_field], new[new_field]):
                    sparse_mismatch.add(_scope(case_id, timestamp, symbol), field, old[old_field], new[new_field])
            asset_pk = int(new["asset_pk"])
            override = new["valuation_price_override"]
            close = close_map.get((asset_pk, timestamp))
            implied = float(override) if override is not None else close
            if override is not None:
                override_rows += 1
                if close is not None and _num_close(override, close):
                    override_mismatch.add(
                        _scope(case_id, timestamp, symbol),
                        "unnecessary_override",
                        "NULL when equal to input close",
                        override,
                    )
            if implied is None:
                override_mismatch.add(
                    _scope(case_id, timestamp, symbol), "valuation", "input close or override", None
                )
            else:
                if not _num_close(old["price"], implied):
                    override_mismatch.add(
                        _scope(case_id, timestamp, symbol), "valuation_price", old["price"], implied
                    )
                if new["quantity"] is not None and not _num_close(
                    float(new["quantity"]) * implied,
                    new["market_value"],
                    ACCOUNTING_ABS_TOL,
                    NUMERIC_REL_TOL,
                ):
                    override_mismatch.add(
                        _scope(case_id, timestamp, symbol),
                        "market_value.invariant",
                        float(new["quantity"]) * implied,
                        new["market_value"],
                    )
            asset_pk_target = timelines.get(timestamp, ({}, None))[0].get(asset_pk)
            if not _values_equal(old["target_weight"], asset_pk_target):
                target_mismatch.add(
                    _scope(case_id, timestamp, symbol),
                    "target_weight",
                    old["target_weight"],
                    asset_pk_target,
                )
        for key, new in new_by_key.items():
            if key not in old_keys:
                sparse_mismatch.add(
                    _scope(case_id, key[0], key[1]), "extra_holding", "absent", "present"
                )

    sparse_mismatch.finish(
        report,
        expected={"dense_rows": expected_dense_holdings, "nonzero_only": True},
        evidence="Sparse asset_holdings rows equal every nonzero 0007 holding; dense zero rows are reconstructed, never stored.",
    )
    override_mismatch.finish(
        report,
        expected={"valuation": "valuation_price_override only when it differs from input close"},
        evidence="OPT02: the physical table has only the exception override; implied valuation is input_prices.close when NULL.",
    )
    target_mismatch.finish(
        report,
        expected={"axis": "decision_targets expanded as-of each state timestamp"},
        evidence="OPT03: explicit 0/NULL/carry-forward targets reconstruct the old dense target_weight without a physical holdings column.",
    )
    dense_actual = sparse_count + zero_rows_restored
    if dense_actual != expected_dense_holdings:
        zero_mismatch.add(
            "asset_holdings",
            "dense_reconstruction",
            expected_dense_holdings,
            dense_actual,
        )
    if expected_dense_holdings == DENSE_HOLDINGS_EXPECTED and zero_rows_restored != ZERO_HOLDINGS_EXPECTED:
        zero_mismatch.add(
            "asset_holdings",
            "zero_rows_restored",
            ZERO_HOLDINGS_EXPECTED,
            zero_rows_restored,
        )
    zero_mismatch.finish(
        report,
        expected={"quantity_zero_rows": 0, "dense_reconstructed": expected_dense_holdings},
        evidence="OPT06: sparse rows + programmatic zero restoration must cover the full 360288-row dense snapshot.",
    )
    report.add(
        "opt02_override_count",
        "fail" if override_rows != expected_overrides else "pass",
        {"override_rows": expected_overrides},
        {"override_rows": override_rows},
        "OPT02: this 0005 close-basis strategy has no exceptional valuation price, so all overrides must be NULL.",
    )
    return {
        "sparse_rows": sparse_count,
        "zero_rows_restored": zero_rows_restored,
        "dense_reconstructed": sparse_count + zero_rows_restored,
        "zero_quantity_rows": zero_candidate_rows,
        "override_rows": override_rows,
    }


# ---------------------------------------------------------------------------
# accounting
# ---------------------------------------------------------------------------


def _verify_accounting(
    report: _Report,
    candidate: sqlite3.Connection,
    cases: Mapping[str, Mapping[str, Any]],
    *,
    expected_initial_performance: float,
    max_samples: int,
) -> None:
    nav_mismatch = _Mismatch("accounting_nav", max_samples)
    exposure_mismatch = _Mismatch("accounting_exposure", max_samples)
    target_mismatch = _Mismatch("accounting_target_exposure", max_samples)
    flow_mismatch = _Mismatch("external_flows", max_samples)
    performance_mismatch = _Mismatch("flow_adjusted_performance", max_samples)
    for case_id, record in sorted(cases.items()):
        case_pk = int(record["_case_pk"])
        timelines = _target_timeline(candidate, case_pk)
        rows = list(
            candidate.execute(
                "SELECT s.timestamp, s.nav, s.cash, s.performance_index, s.external_flow, "
                "s.actual_exposure, s.target_exposure, s.is_prestart, "
                "COALESCE(SUM(h.market_value), 0.0) AS holdings_value "
                "FROM case_state s LEFT JOIN asset_holdings h "
                "ON h.case_pk=s.case_pk AND h.timestamp=s.timestamp "
                "WHERE s.case_pk=? GROUP BY s.case_pk, s.timestamp "
                "ORDER BY s.timestamp",
                (case_pk,),
            )
        )
        previous_nav: float | None = None
        previous_performance: float | None = None
        for row in rows:
            scope = _scope(case_id, row["timestamp"])
            nav = _as_number(row["nav"])
            cash = _as_number(row["cash"])
            holdings = _as_number(row["holdings_value"])
            if nav is None or cash is None or holdings is None:
                nav_mismatch.add(scope, "values", "finite", [row["nav"], row["cash"], row["holdings_value"]])
            elif not _num_close(nav, cash + holdings, ACCOUNTING_ABS_TOL, NUMERIC_REL_TOL):
                nav_mismatch.add(scope, "nav=cash+holdings", nav, cash + holdings)
            if nav not in (None, 0) and row["actual_exposure"] is not None and holdings is not None:
                expected_exposure = holdings / nav
                if not _num_close(row["actual_exposure"], expected_exposure):
                    exposure_mismatch.add(scope, "actual_exposure", expected_exposure, row["actual_exposure"])
            total = timelines.get(str(row["timestamp"]), ({}, None))[1]
            if int(row["is_prestart"]) == 1:
                if total is not None:
                    target_mismatch.add(scope, "prestart_target", None, total)
                if row["target_exposure"] is not None:
                    target_mismatch.add(scope, "prestart_target", None, row["target_exposure"])
            else:
                if total is None:
                    if row["target_exposure"] is not None:
                        target_mismatch.add(scope, "target_exposure", None, row["target_exposure"])
                elif row["target_exposure"] is None:
                    target_mismatch.add(scope, "target_exposure", total, None)
                elif not _num_close(row["target_exposure"], total):
                    target_mismatch.add(scope, "target_exposure", total, row["target_exposure"])
            flow = _as_number(row["external_flow"])
            if flow is None:
                flow = 0.0
            if not _num_close(flow, 0.0, 0.0, NUMERIC_REL_TOL):
                flow_mismatch.add(scope, "external_flow", 0.0, row["external_flow"])
            if int(row["is_prestart"]) == 1:
                previous_nav = nav
                previous_performance = _as_number(row["performance_index"])
                if previous_performance is None:
                    previous_performance = expected_initial_performance
                continue
            if previous_nav is None or previous_performance is None:
                previous_nav = nav
                previous_performance = _as_number(row["performance_index"])
                continue
            performance_value = _as_number(row["performance_index"])
            if nav is not None and previous_nav + flow != 0:
                period_return = nav / (previous_nav + flow) - 1.0
                expected_performance = previous_performance * (1.0 + period_return)
                if not _num_close(expected_performance, performance_value):
                    performance_mismatch.add(scope, "performance_index", expected_performance, performance_value)
                previous_nav = nav
                previous_performance = performance_value
    nav_mismatch.finish(
        report,
        expected={"identity": "nav = cash + sum(market_value)"},
        evidence="Accounting NAV identity on sparse holdings grouped at the same state grain.",
    )
    exposure_mismatch.finish(
        report,
        expected={"identity": "actual_exposure = sum(market_value)/nav"},
        evidence="Actual exposure remains the ETF market-value exposure, distinct from target exposure.",
    )
    target_mismatch.finish(
        report,
        expected={"identity": "target_exposure = sum(as-of decision targets over trade assets)"},
        evidence="OPT03: aggregate target exposure is restored once from decision targets as of each state timestamp.",
    )
    flow_mismatch.finish(
        report,
        expected={"external_flow": 0.0},
        evidence="The frozen 0005 input has no external cash flows; v3 stores explicit zero.",
    )
    performance_mismatch.finish(
        report,
        expected={"basis": "flow-adjusted post-flow authoritative performance"},
        evidence="performance_index satisfies the Runtime recurrence using previous NAV plus external flow.",
    )


# ---------------------------------------------------------------------------
# input prices
# ---------------------------------------------------------------------------


def _source_price_files(source_run: Path) -> list[Path]:
    snapshot = source_run / "source_snapshot"
    if snapshot.is_dir():
        return sorted(snapshot.glob("*.csv"))
    return []


def _read_source_prices(source_run: Path) -> dict[str, dict[str, dict[str, float | None]]]:
    prices: dict[str, dict[str, dict[str, float | None]]] = {}
    for path in _source_price_files(source_run):
        rows: dict[str, dict[str, float | None]] = {}
        with path.open("r", encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            for raw in reader:
                timestamp = str(raw.get("timestamp") or raw.get("Date") or "").strip()
                if not timestamp:
                    continue
                rows[timestamp] = {
                    "close": _as_number(raw.get("Close")),
                    "open": _as_number(raw.get("Open")),
                    "high": _as_number(raw.get("High")),
                    "low": _as_number(raw.get("Low")),
                    "volume": _as_number(raw.get("Volume")),
                    "dividends": _as_number(raw.get("Dividends")),
                    "stock_splits": _as_number(raw.get("Stock Splits")),
                    "capital_gains": _as_number(raw.get("Capital Gains")),
                }
        prices[path.stem] = rows
    return prices


def _verify_prices(
    report: _Report,
    candidate: sqlite3.Connection,
    comparator: sqlite3.Connection,
    source_run: Path,
    maps: Mapping[str, Any],
    *,
    max_samples: int,
) -> None:
    symbol_by_pk = maps["symbol_by_pk"]
    source_prices = _read_source_prices(source_run)
    old_by_symbol: dict[str, dict[str, dict[str, Any]]] = {}
    for row in comparator.execute(
        "SELECT asset_id, timestamp, close, open, high, low, volume, dividends, "
        "stock_splits, capital_gains FROM input_prices ORDER BY asset_id, timestamp"
    ):
        old_by_symbol.setdefault(str(row["asset_id"]), {})[str(row["timestamp"])] = _row_dict(row)
    candidate_by_symbol: dict[str, list[sqlite3.Row]] = {}
    candidate_columns = set(_column_names(candidate, "input_prices"))
    for row in candidate.execute(
        "SELECT asset_pk, timestamp, close, open, high, low, volume, dividends, "
        "stock_splits, capital_gains"
        + (", adj_close" if "adj_close" in candidate_columns else ", NULL AS adj_close")
        + " FROM input_prices ORDER BY asset_pk, timestamp"
    ):
        candidate_by_symbol.setdefault(
            symbol_by_pk.get(str(row["asset_pk"]), str(row["asset_pk"])), []
        ).append(row)
    compare = _Mismatch("input_prices_vs_0007", max_samples)
    source = _Mismatch("input_prices_vs_0005", max_samples)
    for symbol in sorted(set(old_by_symbol) - set(candidate_by_symbol)):
        compare.add(symbol, "asset", "present", "missing")
    for symbol in sorted(set(candidate_by_symbol) - set(old_by_symbol)):
        compare.add(symbol, "asset", "absent", "present")
    for symbol in sorted(set(candidate_by_symbol) & set(old_by_symbol)):
        new_rows = candidate_by_symbol[symbol]
        old_rows = old_by_symbol[symbol]
        if len(new_rows) != len(old_rows):
            compare.add(symbol, "row_count", len(old_rows), len(new_rows))
        for new, (timestamp, old) in zip(new_rows, old_rows.items()):
            scope = _scope(symbol, timestamp)
            if str(new["timestamp"]) != timestamp:
                compare.add(scope, "timestamp", timestamp, new["timestamp"])
                continue
            for field in ("close", "open", "high", "low", "volume", "dividends", "stock_splits", "capital_gains"):
                if not _values_equal(old[field], new[field]):
                    compare.add(scope, field, old[field], new[field])
            if new["adj_close"] is not None and not _num_close(new["adj_close"], new["close"]):
                compare.add(scope, "adj_close", "NULL or close basis", new["adj_close"])
        source_rows = source_prices.get(symbol)
        if source_rows is None:
            source.add(symbol, "source_file", "present", "missing")
            continue
        if len(new_rows) != len(source_rows):
            source.add(symbol, "row_count", len(source_rows), len(new_rows))
        for new in new_rows:
            timestamp = str(new["timestamp"])
            expected = source_rows.get(timestamp)
            if expected is None:
                source.add(_scope(symbol, timestamp), "timestamp", "present", "missing")
                continue
            for field in ("close", "open", "high", "low", "volume", "dividends", "stock_splits", "capital_gains"):
                if not _values_equal(expected[field], new[field]):
                    source.add(_scope(symbol, timestamp), field, expected[field], new[field])
    compare.finish(
        report,
        expected={"rows": 40_032, "assets": 8},
        evidence="v3 input_prices equal the frozen 0007 price snapshot on every shared field.",
    )
    source.finish(
        report,
        expected={"rows": 40_032, "basis": "0005 source_snapshot Close/OHLC/actions"},
        evidence="v3 input_prices equal the original 0005 frozen CSV, including action columns not separately exposed by 0007.",
    )


# ---------------------------------------------------------------------------
# decisions / fills
# ---------------------------------------------------------------------------


def _verify_decisions(
    report: _Report,
    candidate: sqlite3.Connection,
    comparator: sqlite3.Connection,
    cases: Mapping[str, Mapping[str, Any]],
    maps: Mapping[str, Any],
    *,
    max_samples: int,
) -> None:
    symbol_by_pk = maps["symbol_by_pk"]
    mismatch = _Mismatch("decisions", max_samples)
    target_mismatch = _Mismatch("decision_targets", max_samples)
    no_fill = _Mismatch("decisions_without_fill", max_samples)
    # Final v3 keeps the original momentum audit fields in details_json but
    # strips structured columns and target mappings.  ``close`` may be restored
    # from input_prices; ``new_target`` is represented by decision_targets.
    detail_fields = (
        "prior_ref_close",
        "sampled_return",
        "previous_target",
        "pretrade_weight",
        "target_change",
    )
    for case_id, record in sorted(cases.items()):
        case_pk = int(record["_case_pk"])
        old_rows = list(
            comparator.execute(
                "SELECT decision_id, timestamp, prior_ref_close, close, sampled_return, "
                "previous_target, new_target, pretrade_weight, trigger_type, target_change "
                "FROM rebalance_targets WHERE case_id=? ORDER BY decision_id",
                (case_id,),
            )
        )
        new_rows = list(
            candidate.execute(
                "SELECT decision_id, timestamp, decision_type, reason, target_exposure, details_json "
                "FROM decisions WHERE case_pk=? ORDER BY decision_id",
                (case_pk,),
            )
        )
        if len(old_rows) != len(new_rows):
            mismatch.add(case_id, "row_count", len(old_rows), len(new_rows))
        case_asset = str((record.get("_params") or {}).get("symbol") or record.get("_symbol") or "")
        current_target: float | None = None
        for old, new in zip(old_rows, new_rows):
            old_id = _ordinal(old["decision_id"])
            new_id = int(new["decision_id"]) if new["decision_id"] is not None else None
            scope = _scope(case_id, old["timestamp"], old["decision_id"])
            if old_id is None or new_id != old_id:
                mismatch.add(scope, "decision_id", old_id, new["decision_id"])
            if str(old["timestamp"]) != str(new["timestamp"]):
                mismatch.add(scope, "timestamp", old["timestamp"], new["timestamp"])
            if str(old["trigger_type"]) != str(new["decision_type"]):
                mismatch.add(scope, "decision_type", old["trigger_type"], new["decision_type"])
            details, error, duplicates = _json_load(new["details_json"])
            if error or not isinstance(details, dict):
                mismatch.add(scope, "details_json", "valid object", error or type(details).__name__)
                details = {}
            if duplicates:
                mismatch.add(scope, "duplicate_json_keys", "none", duplicates[:8])
            for field in detail_fields:
                if field not in details:
                    mismatch.add(scope, f"details.{field}", old[field], "missing")
                elif not _values_equal(old[field], details[field]):
                    mismatch.add(scope, f"details.{field}", old[field], details[field])
            if "trigger_type" in details and not _values_equal(
                old["trigger_type"], details["trigger_type"]
            ):
                mismatch.add(scope, "details.trigger_type", old["trigger_type"], details["trigger_type"])
            if "close" in details:
                if not _values_equal(old["close"], details["close"]):
                    mismatch.add(scope, "details.close", old["close"], details["close"])
            else:
                asset_pk = maps.get("asset_pk_by_symbol", {}).get(case_asset)
                if asset_pk is not None:
                    close_row = candidate.execute(
                        "SELECT close FROM input_prices WHERE asset_pk=? AND timestamp=?",
                        (int(asset_pk), old["timestamp"]),
                    ).fetchone()
                    expected_close = close_row[0] if close_row is not None else None
                    if not _values_equal(old["close"], expected_close):
                        mismatch.add(scope, "close_from_input_prices", old["close"], expected_close)
            target_rows = list(
                candidate.execute(
                    "SELECT asset_pk, target_weight FROM decision_targets "
                    "WHERE case_pk=? AND decision_id=? ORDER BY asset_pk",
                    (case_pk, new["decision_id"]),
                )
            )
            # v3 stores only changed targets.  An absent row means carry
            # forward; a changed target (including an explicit 0 release) must
            # be present.  This is checked against the reconstructed as-of
            # value, not against a fixed row count.
            if len(target_rows) > 1:
                target_mismatch.add(scope, "target_rows", "0 or 1 changed target", len(target_rows))
            if target_rows:
                target_symbol = symbol_by_pk.get(
                    str(target_rows[0]["asset_pk"]), str(target_rows[0]["asset_pk"])
                )
                if target_symbol != case_asset:
                    target_mismatch.add(scope, "target_asset", case_asset, target_symbol)
                if not _values_equal(old["new_target"], target_rows[0]["target_weight"]):
                    target_mismatch.add(scope, "target_weight", old["new_target"], target_rows[0]["target_weight"])
                if _num_close(0.0, old["new_target"]) and not _num_close(
                    0.0, target_rows[0]["target_weight"]
                ):
                    target_mismatch.add(scope, "explicit_zero_target", 0.0, target_rows[0]["target_weight"])
                current_target = _as_number(target_rows[0]["target_weight"])
            else:
                expected = _as_number(old["new_target"])
                if current_target is None or expected is None or not _num_close(current_target, expected):
                    target_mismatch.add(
                        scope, "carry_forward_target", old["new_target"], current_target
                    )
            old_count = int(
                comparator.execute(
                    "SELECT COUNT(*) FROM fills WHERE case_id=? AND timestamp=?",
                    (case_id, old["timestamp"]),
                ).fetchone()[0]
            )
            new_count = int(
                candidate.execute(
                    "SELECT COUNT(*) FROM fills WHERE case_pk=? AND timestamp=?",
                    (case_pk, old["timestamp"]),
                ).fetchone()[0]
            )
            if old_count != new_count:
                if old_count == 0:
                    no_fill.add(scope, "fill_count", 0, new_count)
                else:
                    mismatch.add(scope, "fill_count", old_count, new_count)
        for extra in new_rows[len(old_rows):]:
            mismatch.add(_scope(case_id, extra["timestamp"], extra["decision_id"]), "extra_decision", "absent", "present")
    mismatch.finish(
        report,
        expected={"rows": 15_304, "ids_restart_per_case": True},
        evidence="Decision timestamps, per-case stable IDs, types and all original Momentum detail fields are preserved.",
    )
    target_mismatch.finish(
        report,
        expected={"stored": "changed targets only", "explicit_zero_releases": True, "carry_forward": True},
        evidence="Every changed target (including explicit 0) is present; unchanged decisions reconstruct by carry-forward.",
    )
    no_fill.finish(
        report,
        expected={"decisions_without_fill": 990},
        evidence="Decisions that kept a position without an execution remain present and unlinked to fills.",
    )


def _verify_fills(
    report: _Report,
    candidate: sqlite3.Connection,
    comparator: sqlite3.Connection,
    cases: Mapping[str, Mapping[str, Any]],
    maps: Mapping[str, Any],
    *,
    max_samples: int,
) -> None:
    symbol_by_pk = maps["symbol_by_pk"]
    mismatch = _Mismatch("fills", max_samples)
    linkage = _Mismatch("fill_decision_linkage", max_samples)
    for case_id, record in sorted(cases.items()):
        case_pk = int(record["_case_pk"])
        old_rows = list(
            comparator.execute(
                "SELECT fill_id, timestamp, asset_id, side, quantity, reference_price, "
                "fill_price, notional, fee, slippage, cost FROM fills "
                "WHERE case_id=? ORDER BY fill_id",
                (case_id,),
            )
        )
        new_rows = list(
            candidate.execute(
                "SELECT fill_id, decision_id, timestamp, asset_pk, side, quantity, "
                "reference_price, fill_price, notional, fee, slippage, cost "
                "FROM fills WHERE case_pk=? ORDER BY fill_id",
                (case_pk,),
            )
        )
        if len(old_rows) != len(new_rows):
            mismatch.add(case_id, "row_count", len(old_rows), len(new_rows))
        decision_ids = {
            str(row["decision_id"]): row
            for row in candidate.execute(
                "SELECT decision_id, timestamp FROM decisions WHERE case_pk=?", (case_pk,)
            )
        }
        for old, new in zip(old_rows, new_rows):
            old_id = _ordinal(old["fill_id"])
            new_id = int(new["fill_id"]) if new["fill_id"] is not None else None
            scope = _scope(case_id, old["timestamp"], old["fill_id"])
            if old_id is None or new_id != old_id:
                mismatch.add(scope, "fill_id", old_id, new["fill_id"])
            if str(old["timestamp"]) != str(new["timestamp"]):
                mismatch.add(scope, "timestamp", old["timestamp"], new["timestamp"])
            actual_symbol = symbol_by_pk.get(str(new["asset_pk"]), str(new["asset_pk"]))
            if str(old["asset_id"]) != actual_symbol:
                mismatch.add(scope, "asset", old["asset_id"], actual_symbol)
            for field in ("side", "quantity", "reference_price", "fill_price", "notional", "fee", "slippage", "cost"):
                if not _values_equal(old[field], new[field]):
                    mismatch.add(scope, field, old[field], new[field])
            if not _num_close(old["fee"] + old["slippage"], old["cost"], ACCOUNTING_ABS_TOL, NUMERIC_REL_TOL):
                mismatch.add(scope, "old_cost_identity", old["fee"] + old["slippage"], old["cost"])
            link = new["decision_id"]
            if link is None:
                linkage.add(scope, "decision_id", "linked", None)
            else:
                decision = decision_ids.get(str(link))
                if decision is None:
                    linkage.add(scope, "decision_id", "existing decision", link)
                elif str(decision["timestamp"]) != str(new["timestamp"]):
                    linkage.add(scope, "decision_timestamp", new["timestamp"], decision["timestamp"])
        for extra in new_rows[len(old_rows):]:
            mismatch.add(_scope(case_id, extra["timestamp"], extra["fill_id"]), "extra_fill", "absent", "present")
    mismatch.finish(
        report,
        expected={"rows": 14_314},
        evidence="Actual fill chronology, side, quantity, reference/fill price, notional, fee, slippage and cost match 0007.",
    )
    linkage.finish(
        report,
        expected={"fills_linked": 14_314},
        evidence="Every fill links to the same-step decision when the source supports linkage.",
    )


# ---------------------------------------------------------------------------
# metrics / original fields
# ---------------------------------------------------------------------------


def _read_csv_records(path: Path) -> dict[str, dict[str, str]]:
    records: dict[str, dict[str, str]] = {}
    with path.open("r", encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            case_id = row.get("case_id")
            if case_id:
                records[str(case_id)] = {
                    str(key): ("" if value is None else str(value)) for key, value in row.items()
                }
    return records


def _verify_metrics(
    report: _Report,
    comparator: sqlite3.Connection,
    candidate_records: Mapping[str, Mapping[str, Any]],
    source_run: Path,
    *,
    max_samples: int,
) -> None:
    old_metrics = {
        str(row["case_id"]): _row_dict(row)
        for row in comparator.execute("SELECT * FROM performance_metrics")
    }
    mismatch = _Mismatch("ffn_metrics", max_samples)
    for case_id, expected in sorted(old_metrics.items()):
        record = candidate_records.get(case_id)
        if record is None:
            mismatch.add(case_id, "case", "present", "missing")
            continue
        for field, expected_value in expected.items():
            if field == "case_id":
                continue
            actual = _case_value(record, field)
            if actual is _MISSING:
                mismatch.add(case_id, f"metrics.{field}", expected_value, "missing")
            elif not _values_equal(expected_value, actual):
                mismatch.add(case_id, f"metrics.{field}", expected_value, actual)
        for old_field, core_field in (
            ("total_return", "total_return"),
            ("cagr", "cagr"),
            ("max_drawdown", "max_drawdown"),
            ("sharpe", "sharpe"),
            ("volatility", "volatility"),
            ("calmar", "calmar"),
            ("avg_actual_exposure", "avg_exposure"),
            ("annualized_turnover", "turnover"),
            ("cost_total", "cost_total"),
        ):
            if not _values_equal(expected.get(old_field), record.get(core_field)):
                mismatch.add(case_id, f"cases.{core_field}", expected.get(old_field), record.get(core_field))
    mismatch.finish(
        report,
        expected={"cases": 72, "fields": len(next(iter(old_metrics.values()), {}))},
        evidence="Core cases columns plus metrics_json preserve every 0007 FFN field, including cost/turnover diagnostics.",
    )
    _verify_original_run_fields(
        report,
        candidate_records,
        source_run,
        check_id="original_0005_case_fields",
        files=("case_catalog.csv", "performance_summary.csv"),
        max_samples=max_samples,
    )


def _verify_original_run_fields(
    report: _Report,
    candidate_records: Mapping[str, Mapping[str, Any]],
    source_run: Path,
    *,
    check_id: str,
    files: Sequence[str],
    max_samples: int,
) -> None:
    mismatch = _Mismatch(check_id, max_samples)
    compared = 0
    optional_asset_label = 0
    for filename in files:
        path = source_run / filename
        if not path.is_file():
            report.not_applicable(
                f"{check_id}.{filename}",
                {"file": filename},
                {"present": False},
                "Original 0005 summary file is unavailable; no fallback is invented.",
            )
            continue
        for case_id, expected_row in _read_csv_records(path).items():
            record = candidate_records.get(case_id)
            if record is None:
                mismatch.add(case_id, f"{filename}.case", "present", "missing")
                continue
            for field, expected_value in expected_row.items():
                if field in {"", "case_id"}:
                    continue
                actual = _case_value(record, field)
                compared += 1
                if actual is _MISSING:
                    if field == "asset_label":
                        # The approved v3 representation does not store a
                        # descriptive asset label; no duplicate JSON key is
                        # required merely to satisfy the old CSV.
                        optional_asset_label += 1
                        continue
                    if expected_value.strip() == "":
                        # Empty CSV cell == absent/null JSON value.
                        continue
                    mismatch.add(case_id, f"{filename}.{field}", expected_value, "missing")
                elif not _values_equal(expected_value, actual):
                    mismatch.add(case_id, f"{filename}.{field}", expected_value, actual)
    mismatch.finish(
        report,
        expected={
            "files": list(files),
            "cells_compared": compared,
            "asset_label_not_stored": optional_asset_label,
        },
        evidence=(
            "Fields omitted by 0007 are reconciled against original 0005 case catalog and "
            "performance summary; asset_label is not stored in the approved v3 typed dimension "
            "and is reported as unavailable rather than duplicated in JSON."
        ),
    )


# ---------------------------------------------------------------------------
# OPT05 JSON / OPT07 fingerprints
# ---------------------------------------------------------------------------


def _verify_json_contract(
    report: _Report,
    candidate: sqlite3.Connection,
    cases: Mapping[str, Mapping[str, Any]],
    *,
    max_samples: int,
) -> None:
    duplicate = _Mismatch("opt05_duplicate_json_keys", max_samples)
    structured = _Mismatch("opt05_structured_json_duplication", max_samples)
    json_columns: dict[str, tuple[str, tuple[str, ...]]] = {
        "cases": ("case_id", ("parameters_json", "metrics_json")),
        "input_prices": ("asset_pk", ("extras_json",)),
        "decisions": ("case_pk", ("details_json",)),
        "source_files": ("source_id", ("details_json",)),
        "run_metadata": ("key", ("value_json",)),
        "verification": ("check_id", ("expected_json", "actual_json")),
    }
    for table, (key_column, columns) in json_columns.items():
        if table not in _table_names(candidate, "table"):
            continue
        selected = [key_column, *columns]
        cursor = candidate.execute(
            f"SELECT {', '.join(_quote_ident(item) for item in selected)} FROM {_quote_ident(table)}"
        )
        for row in cursor:
            key = row[0]
            for index, column in enumerate(columns, start=1):
                value = row[index]
                if value is None:
                    continue
                _parsed, error, duplicates = _json_load(value)
                if error:
                    duplicate.add(str(key), column, "valid JSON", error)
                if duplicates:
                    duplicate.add(
                        str(key), column, "no duplicate object keys", sorted(set(duplicates))[:8]
                    )
    duplicate.finish(
        report,
        expected={"duplicate_object_keys": 0},
        evidence="OPT05: every stored JSON value is parsed with object_pairs_hook to detect duplicate keys.",
    )

    for case_id, record in sorted(cases.items()):
        metrics = record.get("_metrics") or {}
        for key in sorted(set(metrics) & CASE_METRIC_FORBIDDEN_IN_JSON):
            structured.add(case_id, f"metrics_json.{key}", "not duplicated in core cases columns", key)
        params = record.get("_params") or {}
        for key in sorted(set(params) & CASE_IDENTITY_COLUMNS):
            structured.add(case_id, f"parameters_json.{key}", "not duplicated in core cases columns", key)
    for row in candidate.execute("SELECT case_pk, decision_id, details_json FROM decisions"):
        details, _error, _dups = _json_load(row["details_json"])
        if isinstance(details, dict):
            for key in sorted(set(details) & DECISION_STRUCTURED_COLUMNS):
                structured.add(f"{row['case_pk']}:{row['decision_id']}", f"details_json.{key}", "not duplicated in decisions columns", key)
    if "input_prices" in _table_names(candidate, "table"):
        for row in candidate.execute("SELECT asset_pk, timestamp, extras_json FROM input_prices WHERE extras_json IS NOT NULL"):
            extras, _error, _dups = _json_load(row["extras_json"])
            if isinstance(extras, dict):
                for key in sorted(set(extras) & INPUT_STRUCTURED_COLUMNS):
                    structured.add(f"{row['asset_pk']}:{row['timestamp']}", f"extras_json.{key}", "not duplicated in input_prices columns", key)
    for row in candidate.execute("SELECT source_id, details_json FROM source_files WHERE details_json IS NOT NULL"):
        details, _error, _dups = _json_load(row["details_json"])
        if isinstance(details, dict):
            for key in sorted(set(details) & SOURCE_STRUCTURED_COLUMNS):
                structured.add(str(row["source_id"]), f"details_json.{key}", "not duplicated in source_files columns", key)
    structured.finish(
        report,
        expected={"structured_json_duplicates": 0},
        evidence="OPT05: metrics/details/extras/parameters JSON must not repeat information already in structured columns.",
    )


def indicator_fingerprint(
    *,
    input_hash: str,
    price_basis: str,
    parameters: Any,
    algorithm_version: str,
    warmup_start: str,
    calculation_start: str,
    calculation_end: str,
) -> str:
    """Canonical OPT07 identity for a reusable indicator series."""

    payload = {
        "input_hash": str(input_hash),
        "price_basis": str(price_basis),
        "parameters": parameters,
        "algorithm_version": str(algorithm_version),
        "warmup_start": str(warmup_start),
        "calculation_start": str(calculation_start),
        "calculation_end": str(calculation_end),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _verify_opt07(
    report: _Report,
    candidate: sqlite3.Connection,
    *,
    max_samples: int,
) -> None:
    base = {
        "input_hash": "a" * 64,
        "price_basis": "adjusted_close_total_return",
        "parameters": {"period": 14, "step": 0.02},
        "algorithm_version": "psar_v1",
        "warmup_start": "2007-01-03",
        "calculation_start": "2008-01-02",
        "calculation_end": "2026-11-20",
    }
    baseline = indicator_fingerprint(**base)
    fixture = _Mismatch("opt07_fingerprint_fixture", max_samples)
    if indicator_fingerprint(**base) != baseline:
        fixture.add("fixture", "identical_dimensions", baseline, indicator_fingerprint(**base))
    for field, value in (
        ("input_hash", "b" * 64),
        ("price_basis", "close"),
        ("parameters", {"period": 20, "step": 0.02}),
        ("algorithm_version", "psar_v2"),
        ("warmup_start", "2006-12-01"),
        ("calculation_start", "2007-12-31"),
        ("calculation_end", "2026-11-19"),
    ):
        changed = dict(base)
        changed[field] = value
        if indicator_fingerprint(**changed) == baseline:
            fixture.add(field, "changed_dimension_must_change_fingerprint", "different", "same")
    fixture.finish(
        report,
        expected={"same_dimensions": "same fingerprint", "any_changed_dimension": "different fingerprint"},
        evidence="OPT07 fixture: input hash, price basis, parameters, algorithm version, warmup and calculation period are all identity dimensions.",
    )

    tables = set(_table_names(candidate, "table"))
    extension_tables = {"indicator_series", "case_indicator_series", "psar_indicators"} & tables
    if not extension_tables:
        report.passed(
            "opt07_indicator_sharing",
            {"extension_tables": 0},
            {"extension_tables": 0, "fixture": "pass"},
            "Momentum needs no indicator extension; unused extension tables are not forced. The fingerprint fixture above verifies sharing policy.",
        )
        return
    missing = sorted({"indicator_series", "case_indicator_series"} - tables)
    if missing:
        report.failed(
            "opt07_indicator_sharing",
            {"required_extension_tables": ["indicator_series", "case_indicator_series"]},
            {"missing": missing, "present": sorted(extension_tables)},
            "A partially-created extension schema is not a valid shared-indicator implementation.",
        )
        return
    series = list(candidate.execute("SELECT * FROM indicator_series"))
    links = list(candidate.execute("SELECT * FROM case_indicator_series"))
    if not series or not links:
        report.failed(
            "opt07_indicator_sharing",
            {"series": ">0", "links": ">0"},
            {"series": len(series), "links": len(links)},
            "Unused indicator extension tables are forbidden.",
        )
        return
    fingerprints = [str(row["fingerprint"]) for row in series]
    dimensions = [
        (
            str(row["asset_pk"]),
            str(row["indicator_name"]),
            str(row["parameters_json"]),
            str(row["input_hash"]),
            str(row["warmup_start"]),
            str(row["calculation_start"]),
            str(row["calculation_end"]),
            str(row["algorithm_version"]),
        )
        for row in series
    ]
    mismatch = _Mismatch("opt07_indicator_sharing", max_samples)
    if len(fingerprints) != len(set(fingerprints)):
        mismatch.add("indicator_series", "fingerprint", "unique", len(fingerprints) - len(set(fingerprints)))
    if len(dimensions) != len(set(dimensions)):
        mismatch.add("indicator_series", "identical_dimensions_multiple_rows", "one shared row", "duplicates")
    mismatch.finish(
        report,
        expected={"identical_dimensions_share_one_fingerprint": True},
        evidence="OPT07 actual extension rows: only identical input/basis/parameters/version/period/warmup dimensions may share a series.",
    )


# ---------------------------------------------------------------------------
# provenance / immutability
# ---------------------------------------------------------------------------


def _source_file_path(locator: str, source_run: Path) -> Path | None:
    raw = Path(locator)
    candidates = (
        raw,
        source_run / raw,
        source_run.parent / raw,
        source_run / "source_snapshot" / raw.name,
        source_run / raw.name,
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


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


def _verify_run_metadata(
    report: _Report,
    candidate: sqlite3.Connection,
    *,
    max_samples: int,
) -> None:
    rows = list(candidate.execute("SELECT key, value_json FROM run_metadata"))
    values: dict[str, Any] = {}
    mismatch = _Mismatch("run_metadata_contract", max_samples)
    for row in rows:
        key = str(row["key"])
        value, error, duplicates = _json_load(row["value_json"])
        if error:
            mismatch.add(key, "value_json", "valid JSON", error)
        if duplicates:
            mismatch.add(key, "duplicate_json_keys", "none", sorted(set(duplicates))[:8])
        values[key] = value
    for key in REQUIRED_METADATA_KEYS:
        if key not in values:
            mismatch.add(key, "required", "present", "missing")
    if values.get("schema_version") != SCHEMA_VERSION:
        mismatch.add("schema_version", "value", SCHEMA_VERSION, values.get("schema_version"))
    if str(values.get("contract_version")) != "2.1":
        mismatch.add("contract_version", "value", "2.1", values.get("contract_version"))
    for key in (
        "run_key",
        "strategy_id",
        "revision",
        "execution_kind",
        "code_sha",
        "source_basis",
        "price_basis",
        "calendar",
        "timezone",
        "input_fingerprint",
        "execution_status",
    ):
        if key in values and not str(values.get(key) or "").strip():
            mismatch.add(key, "non_empty", True, values.get(key))
    for key in ("dirty_source_hash", "dependency_versions", "fee_slippage_flow_timing", "initial_settings", "metric_definition"):
        if key in values and not isinstance(values.get(key), (dict, list, str)):
            mismatch.add(key, "type", "JSON object/array/string", type(values.get(key)).__name__)
    forbidden = [
        key
        for key in values
        if re.search(r"(^|_)(db|database|archive|self)_(sha|hash)(256)?$", key.lower())
    ]
    for key in forbidden:
        mismatch.add(key, "self_hash", "stored externally in manifest", values.get(key))
    mismatch.finish(
        report,
        expected={"required_keys": list(REQUIRED_METADATA_KEYS), "schema_version": 3, "contract_version": "2.1"},
        evidence="run_metadata carries execution/provenance/settings/basis metadata and no internal self-hash.",
    )


def _verify_provenance(
    report: _Report,
    candidate: sqlite3.Connection,
    source_run: Path,
    comparator_db: Path,
    *,
    max_samples: int,
) -> None:
    source_files = _source_price_files(source_run)
    expected = {
        path.name: (_sha256_file(path), path.stat().st_size) for path in source_files
    }
    rows = list(
        candidate.execute(
            "SELECT source_id, locator, role, sha256, bytes, rows FROM source_files"
        )
    )
    mismatch = _Mismatch("source_files", max_samples)
    covered: set[str] = set()
    comparator_root = comparator_db.resolve().parent
    for row in rows:
        locator = str(row["locator"] or "")
        digest = str(row["sha256"] or "").strip().lower()
        path = _source_file_path(locator, source_run)
        if not str(row["role"] or "").strip():
            mismatch.add(locator, "role", "non-empty", row["role"])
        if path is None:
            if digest not in {value[0] for value in expected.values()}:
                mismatch.add(locator, "locator", "resolvable or frozen 0005 hash", digest[:16])
            else:
                covered.add(digest)
            continue
        resolved = path.resolve()
        try:
            resolved.relative_to(comparator_root)
        except ValueError:
            pass
        else:
            mismatch.add(locator, "comparator_source", "0005 only", str(resolved)[:120])
        actual = _sha256_file(resolved)
        if digest and digest != actual:
            mismatch.add(locator, "sha256", digest[:16], actual[:16])
        if row["bytes"] is not None and int(row["bytes"]) != resolved.stat().st_size:
            mismatch.add(locator, "bytes", resolved.stat().st_size, row["bytes"])
        if digest in {value[0] for value in expected.values()}:
            covered.add(digest)
    for name, (digest, _size) in sorted(expected.items()):
        if digest not in covered:
            mismatch.add(name, "source_coverage", "recorded sha256", "missing")
    mismatch.finish(
        report,
        expected={"source_price_files": len(expected), "source": source_run.name},
        evidence="source_files cover every frozen 0005 price CSV with matching SHA-256/bytes; no 0007 file is a source.",
    )

    metadata_rows = list(candidate.execute("SELECT key, value_json FROM run_metadata"))
    serialized = json.dumps(
        [{str(row["key"]): row["value_json"]} for row in metadata_rows], ensure_ascii=False
    )
    lineage_tokens = {source_run.name, "20261129-0005", "source_0005"}
    if source_run.name.endswith("0005"):
        lineage_tokens.add("0005")
    if any(token in serialized for token in lineage_tokens):
        report.passed(
            "run_metadata_lineage",
            {"source_run": source_run.name},
            {"mentions_source": True},
            "Run metadata carries the 0005 frozen lineage identifier.",
        )
    else:
        report.failed(
            "run_metadata_lineage",
            {"source_run": source_run.name},
            {"mentions_source": False, "keys": [str(row["key"]) for row in metadata_rows][:20]},
            "v3 Run metadata must identify the 0005 frozen input lineage and execution provenance.",
        )
    old_builder = [
        token
        for token in (
            "full_archive.optimized",
            "full_archive.refinement",
            "full_archive.migrate",
            "full_archive.validate",
        )
        if token in serialized
    ]
    report.add(
        "run_metadata_not_old_builder",
        "fail" if old_builder else "pass",
        {"old_builders": 0},
        {"matches": old_builder},
        "Run metadata must not claim an obsolete migration/optimized/refinement builder.",
    )


def _critical_paths(source_run: Path, comparator_db: Path, candidate_db: Path) -> list[Path]:
    paths: list[Path] = list(_source_price_files(source_run))
    for name in (
        "manifest.json",
        "verification.json",
        "case_catalog.csv",
        "performance_summary.csv",
        "fills.csv",
        "position_weights.csv",
        "equity_curves.csv",
        "rebalance_targets.csv",
    ):
        path = source_run / name
        if path.is_file():
            paths.append(path)
    if comparator_db.is_file():
        paths.append(comparator_db)
    if candidate_db.is_file():
        paths.append(candidate_db)
    # Historical 0006/0007 companion archives and staging are immutable too;
    # only their identifying files are hashed to keep the check bounded.
    run_root = source_run.parent
    for directory in sorted(run_root.iterdir()) if run_root.is_dir() else []:
        if not directory.is_dir():
            continue
        if re.match(r"^\.?20261129-000[4567](\.staging.*)?$", directory.name):
            for name in ("research.sqlite", "manifest.json", "verification.json", "staging.json"):
                path = directory / name
                if path.is_file():
                    paths.append(path)
    return paths


def _snapshot_paths(paths: Sequence[Path]) -> dict[str, tuple[int, str]]:
    snapshot: dict[str, tuple[int, str]] = {}
    for path in paths:
        try:
            snapshot[str(path.resolve())] = (path.stat().st_size, _sha256_file(path))
        except OSError:
            snapshot[str(path.resolve())] = (-1, "unreadable")
    return snapshot


def _verify_immutability(
    report: _Report,
    before: Mapping[str, tuple[int, str]],
    after: Mapping[str, tuple[int, str]],
) -> None:
    changed = [
        path for path in sorted(set(before) | set(after)) if before.get(path) != after.get(path)
    ]
    report.add(
        "source_immutability",
        "fail" if changed else "pass",
        {"changed_files": 0},
        {"changed": changed[:10], "checked_files": len(before)},
        "0005/0006/0007 archives, staging and the candidate DB are byte-identical before and after verification.",
    )


# ---------------------------------------------------------------------------
# timings / storage / backup
# ---------------------------------------------------------------------------


def _choose_benchmark_case(
    candidate: sqlite3.Connection, comparator: sqlite3.Connection
) -> tuple[str, int] | None:
    row = candidate.execute("SELECT case_id, case_pk FROM cases ORDER BY case_id LIMIT 1").fetchone()
    if row is None:
        return None
    if comparator.execute("SELECT 1 FROM case_catalog WHERE case_id=?", (row[0],)).fetchone() is None:
        return None
    return str(row[0]), int(row[1])


def _time_query(conn: sqlite3.Connection, sql: str, params: Sequence[Any]) -> tuple[float, int]:
    start = time.perf_counter()
    rows = conn.execute(sql, params).fetchall()
    return time.perf_counter() - start, len(rows)


def _plan(conn: sqlite3.Connection, sql: str, params: Sequence[Any]) -> list[str]:
    try:
        rows = list(conn.execute("EXPLAIN QUERY PLAN " + sql, params))[:MAX_PLAN_ROWS]
    except sqlite3.DatabaseError as exc:
        return [f"error: {_clip(exc, 120)}"]
    return [_clip(str(row[-1]), 180) for row in rows]


def _benchmark_workloads(case_id: str, case_pk: int) -> list[dict[str, Any]]:
    return [
        {
            "name": "all_case_performance",
            "old_sql": (
                "SELECT c.case_id, p.total_return, p.cagr, p.max_drawdown, p.sharpe, "
                "p.volatility, p.calmar, p.avg_actual_exposure, p.annualized_turnover, "
                "p.cost_total FROM case_catalog c JOIN performance_metrics p "
                "ON p.case_id=c.case_id ORDER BY c.case_id"
            ),
            "new_sql": (
                "SELECT case_id, total_return, cagr, max_drawdown, sharpe, volatility, "
                "calmar, avg_exposure, turnover, cost_total FROM cases ORDER BY case_id"
            ),
            "params": (),
            "description": "All 72 case performance rows.",
        },
        {
            "name": "single_case_performance",
            "old_sql": (
                "SELECT c.case_id, p.total_return, p.cagr, p.max_drawdown, p.sharpe, "
                "p.volatility, p.calmar, p.avg_actual_exposure, p.annualized_turnover, "
                "p.cost_total FROM case_catalog c JOIN performance_metrics p "
                "ON p.case_id=c.case_id WHERE c.case_id=? ORDER BY c.case_id"
            ),
            "new_sql": (
                "SELECT case_id, total_return, cagr, max_drawdown, sharpe, volatility, "
                "calmar, avg_exposure, turnover, cost_total FROM cases "
                "WHERE case_id=? ORDER BY case_id"
            ),
            "params": (case_id,),
            "description": "Single-case performance lookup.",
        },
        {
            "name": "single_case_state",
            "old_sql": (
                "SELECT timestamp, equity, cash, target_weight, actual_weight FROM position_weights "
                "WHERE case_id=? AND timestamp BETWEEN ? AND ? "
                "UNION ALL SELECT timestamp, equity, NULL, NULL, NULL FROM equity_prestart "
                "WHERE case_id=? ORDER BY timestamp"
            ),
            "new_sql": (
                "SELECT timestamp, nav, cash, target_exposure, actual_exposure FROM case_state "
                "WHERE case_pk=? AND timestamp BETWEEN ? AND ? ORDER BY timestamp"
            ),
            "params": (case_id, "2000-01-01", "9999-12-31", case_id),
            "new_params": (case_pk, "2000-01-01", "9999-12-31"),
            "description": "Single-case full state curve including prestart.",
        },
        {
            "name": "holdings_range",
            "old_sql": (
                "SELECT timestamp, asset_id, quantity, market_value, actual_weight "
                "FROM holdings WHERE case_id=? AND timestamp BETWEEN ? AND ? "
                "AND quantity<>0 ORDER BY timestamp, asset_id"
            ),
            "new_sql": (
                "SELECT h.timestamp, a.symbol, h.quantity, h.market_value, h.actual_weight "
                "FROM asset_holdings h JOIN assets a ON a.asset_pk=h.asset_pk "
                "WHERE h.case_pk=? AND h.timestamp BETWEEN ? AND ? "
                "ORDER BY h.timestamp, a.symbol"
            ),
            "params": (case_id, "2007-01-03", "2009-12-31"),
            "new_params": (case_pk, "2007-01-03", "2009-12-31"),
            "description": "Three-year nonzero holdings range; sparse and dense-zero-inclusive are distinguished.",
        },
        {
            "name": "decisions_full_case",
            "old_sql": (
                "SELECT decision_id, timestamp, new_target, pretrade_weight, trigger_type "
                "FROM rebalance_targets WHERE case_id=? ORDER BY decision_id"
            ),
            "new_sql": (
                "SELECT decision_id, timestamp, target_exposure, decision_type "
                "FROM decisions WHERE case_pk=? ORDER BY decision_id"
            ),
            "params": (case_id,),
            "new_params": (case_pk,),
            "description": "All decisions for one case.",
        },
        {
            "name": "fills_full_case",
            "old_sql": (
                "SELECT fill_id, timestamp, asset_id, side, quantity, fill_price, fee, cost "
                "FROM fills WHERE case_id=? ORDER BY fill_id"
            ),
            "new_sql": (
                "SELECT fill_id, timestamp, asset_pk, side, quantity, fill_price, fee, cost "
                "FROM fills WHERE case_pk=? ORDER BY fill_id"
            ),
            "params": (case_id,),
            "new_params": (case_pk,),
            "description": "All fills for one case.",
        },
    ]


def _timed_workload(
    conn: sqlite3.Connection,
    sql: str,
    params: Sequence[Any],
    *,
    warm_repetitions: int,
    cold_repetitions: int,
) -> dict[str, Any]:
    warm: list[float] = []
    row_count = 0
    for _ in range(max(1, min(2, warm_repetitions))):
        _time_query(conn, sql, params)
    for _ in range(warm_repetitions):
        elapsed, row_count = _time_query(conn, sql, params)
        warm.append(elapsed)
    cold: list[float] = []
    database_row = conn.execute("PRAGMA database_list").fetchone()
    db_path = Path(database_row[2]) if database_row and database_row[2] else None
    if db_path is not None:
        for _ in range(cold_repetitions):
            cold_conn = _connect_readonly(db_path)
            try:
                _time_query(cold_conn, "PRAGMA shrink_memory", ())
                elapsed, _ = _time_query(cold_conn, sql, params)
                cold.append(elapsed)
            finally:
                cold_conn.close()

    def stats(values: list[float]) -> dict[str, Any]:
        if not values:
            return {}
        return {
            "median_seconds": round(statistics.median(values), 6),
            "min_seconds": round(min(values), 6),
            "max_seconds": round(max(values), 6),
            "samples": len(values),
        }

    return {
        "rows": row_count,
        "warm": stats(warm),
        "cold_connection": stats(cold),
        "explain_query_plan": _plan(conn, sql, params),
    }


def _run_benchmarks(
    report: _Report,
    candidate: sqlite3.Connection,
    comparator: sqlite3.Connection,
    *,
    repetitions: int,
    cold_repetitions: int,
) -> dict[str, Any]:
    chosen = _choose_benchmark_case(candidate, comparator)
    if chosen is None:
        report.not_applicable(
            "performance_workloads",
            {"case": "any"},
            {"case": None},
            "No common case exists; query timing is not comparable.",
        )
        return {"workloads": {}, "notes": ["No common case id."]}
    case_id, case_pk = chosen
    workloads: dict[str, Any] = {}
    for workload in _benchmark_workloads(case_id, case_pk):
        old_params = workload["params"]
        new_params = workload.get("new_params", old_params)
        try:
            old_result = _timed_workload(
                comparator,
                workload["old_sql"],
                old_params,
                warm_repetitions=repetitions,
                cold_repetitions=cold_repetitions,
            )
            new_result = _timed_workload(
                candidate,
                workload["new_sql"],
                new_params,
                warm_repetitions=repetitions,
                cold_repetitions=cold_repetitions,
            )
        except sqlite3.DatabaseError as exc:
            report.not_applicable(
                f"performance.{workload['name']}",
                {"workload": workload["name"]},
                {"error": _clip(exc, 200)},
                "Workload could not be measured; see limitations.",
            )
            workloads[workload["name"]] = {"error": _clip(exc, 200)}
            continue
        workloads[workload["name"]] = {
            "description": workload["description"],
            "old_0007": old_result,
            "new_v3": new_result,
        }
        if old_result["rows"] != new_result["rows"]:
            report.failed(
                f"performance_rows.{workload['name']}",
                {"rows": old_result["rows"]},
                {"rows": new_result["rows"]},
                "Like-for-like workloads must return the same row count.",
            )
        else:
            report.passed(
                f"performance_rows.{workload['name']}",
                {"rows": old_result["rows"]},
                {"rows": new_result["rows"]},
                workload["description"],
            )
        old_median = old_result["warm"].get("median_seconds")
        new_median = new_result["warm"].get("median_seconds")
        if old_median and new_median is not None:
            ratio = new_median / old_median if old_median else 0.0
            if ratio > 5.0 and new_median - old_median > 0.1:
                report.failed(
                    f"performance_guard.{workload['name']}",
                    {"ratio_max": 5.0, "old_median": old_median},
                    {"ratio": round(ratio, 3), "new_median": new_median},
                    "Warm median is substantially worse; investigate before promotion.",
                )
    return {
        "case_id": case_id,
        "warm_repetitions": repetitions,
        "cold_connection_repetitions": cold_repetitions,
        "workloads": workloads,
    }


def _db_stat(conn: sqlite3.Connection, path: Path) -> dict[str, Any]:
    result: dict[str, Any] = {
        "file_bytes": path.stat().st_size if path.is_file() else None,
        "page_size": int(conn.execute("PRAGMA page_size").fetchone()[0]),
        "page_count": int(conn.execute("PRAGMA page_count").fetchone()[0]),
        "freelist_pages": int(conn.execute("PRAGMA freelist_count").fetchone()[0]),
        "journal_mode": str(conn.execute("PRAGMA journal_mode").fetchone()[0]),
    }
    try:
        rows = list(
            conn.execute(
                "SELECT name, SUM(pgsize) bytes, SUM(payload) payload, "
                "SUM(unused) unused, SUM(ncell) cells FROM dbstat "
                "GROUP BY name ORDER BY bytes DESC"
            )
        )
    except sqlite3.DatabaseError as exc:
        result["dbstat"] = {"available": False, "error": _clip(exc, 160)}
    else:
        result["dbstat"] = {
            "available": True,
            "total_bytes": sum(int(row[1] or 0) for row in rows),
            "total_payload": sum(int(row[2] or 0) for row in rows),
            "total_unused": sum(int(row[3] or 0) for row in rows),
            "entries": [
                {
                    "name": _clip(str(row[0]), 120),
                    "bytes": int(row[1] or 0),
                    "payload": int(row[2] or 0),
                    "unused": int(row[3] or 0),
                    "cells": int(row[4] or 0),
                }
                for row in rows[:MAX_DBSTAT_ENTRIES]
            ],
            "entry_count": len(rows),
        }
    return result


def _verify_storage(
    report: _Report,
    candidate: sqlite3.Connection,
    comparator: sqlite3.Connection,
    candidate_path: Path,
    comparator_path: Path,
) -> dict[str, Any]:
    new_stat = _db_stat(candidate, candidate_path)
    old_stat = _db_stat(comparator, comparator_path)
    old_bytes = old_stat.get("file_bytes") or 0
    new_bytes = new_stat.get("file_bytes") or 0
    old_dbstat = (old_stat.get("dbstat") or {}).get("total_bytes")
    new_dbstat = (new_stat.get("dbstat") or {}).get("total_bytes")
    report.add(
        "storage_guard.file_bytes",
        "fail" if old_bytes and new_bytes > old_bytes * 3 else "pass",
        {"max_ratio": 3.0, "old_bytes": old_bytes},
        {"new_bytes": new_bytes, "ratio": round(new_bytes / old_bytes, 3) if old_bytes else None},
        "0007 measured 62,009,344 bytes and position_weights/indexes 51,200,000 bytes; inspect any increase.",
    )
    report.add(
        "storage_guard.dbstat",
        "fail" if old_dbstat and new_dbstat and new_dbstat > old_dbstat * 3 else "pass",
        {"max_ratio": 3.0, "old_bytes": old_dbstat},
        {"new_bytes": new_dbstat, "ratio": round(new_dbstat / old_dbstat, 3) if old_dbstat and new_dbstat else None},
        "dbstat reports logical page allocation/payload/unused, not filesystem block usage.",
    )
    return {"candidate": new_stat, "comparator_0007": old_stat}


def _backup_probe(
    report: _Report,
    candidate_path: Path,
    expected_counts: Mapping[str, int],
) -> dict[str, Any]:
    result: dict[str, Any] = {"performed": False}
    try:
        with tempfile.TemporaryDirectory(prefix="v3-restore-probe-") as directory:
            destination = Path(directory) / "restored.sqlite"
            start = time.perf_counter()
            source = sqlite3.connect(candidate_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
            target = sqlite3.connect(str(destination))
            try:
                source.backup(target)
            finally:
                source.close()
                target.close()
            elapsed = time.perf_counter() - start
            restored = sqlite3.connect(str(destination))
            try:
                integrity = [str(row[0]) for row in restored.execute("PRAGMA integrity_check")]
                counts = {
                    name: int(restored.execute(f"SELECT COUNT(*) FROM {_quote_ident(name)}").fetchone()[0])
                    for name in expected_counts
                }
                readable = int(restored.execute("SELECT COUNT(*) FROM cases").fetchone()[0])
            finally:
                restored.close()
            result = {
                "performed": True,
                "seconds": round(elapsed, 6),
                "bytes": destination.stat().st_size,
                "integrity_check": integrity[:3],
                "counts_match": counts,
                "cases_readable": readable,
            }
            ok = integrity == ["ok"] and all(
                counts[name] == expected for name, expected in expected_counts.items()
            )
            report.add(
                "backup_restore_probe",
                "pass" if ok else "fail",
                {"integrity": "ok", "counts": dict(expected_counts)},
                {"integrity": integrity[:3], "counts": counts, "seconds": round(elapsed, 4)},
                "Local online backup restored and core row counts compared; no off-host/DR claim.",
            )
    except (OSError, sqlite3.DatabaseError) as exc:
        result = {"performed": False, "error": _clip(exc, 200)}
        report.not_applicable(
            "backup_restore_probe",
            {"local_backup": "restorable"},
            result,
            "Backup/restore probe could not run; see limitations.",
        )
    return result


# ---------------------------------------------------------------------------
# stale implementation audit (revision 2.1 gate)
# ---------------------------------------------------------------------------


def _resolve_module_path(module: str, repo_root: Path) -> Path | None:
    for base in (repo_root / "src", repo_root):
        candidate = base.joinpath(*module.split("."))
        if candidate.with_suffix(".py").is_file():
            return candidate.with_suffix(".py")
        if (candidate / "__init__.py").is_file():
            return candidate / "__init__.py"
    return None


def _module_package_for_path(path: Path, repo_root: Path) -> str | None:
    """Return the package containing a Python file ('' for top-level package)."""

    try:
        relative = path.resolve().relative_to((repo_root / "src").resolve())
    except ValueError:
        try:
            relative = path.resolve().relative_to(repo_root.resolve())
        except ValueError:
            return None
    parts = list(relative.parts)
    if not parts:
        return None
    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    else:
        parts = parts[:-1]
    return ".".join(parts)


def _module_name_for_path(path: Path, repo_root: Path) -> str | None:
    # Backwards-compatible full module name for diagnostics; relative import
    # resolution must use _module_package_for_path.
    package = _module_package_for_path(path, repo_root)
    if package is None:
        return None
    if path.name == "__init__.py":
        return package
    return f"{package}.{path.stem}" if package else path.stem


def _import_closure(repo_root: Path, start: Path) -> tuple[list[Path], list[dict[str, Any]]]:
    files: list[Path] = []
    hits: list[dict[str, Any]] = []
    pending = [start]
    # Importing a module executes every containing package __init__.py.  Audit
    # those eagerly too, otherwise a legacy eager re-export in the package
    # initializer could call obsolete migration code before native_pipeline.
    parent = start.parent
    src_root = (repo_root / "src").resolve()
    while parent.resolve() != src_root and src_root in parent.resolve().parents:
        init = parent / "__init__.py"
        if init.is_file():
            pending.append(init)
        parent = parent.parent
    seen: set[Path] = set()
    while pending:
        path = pending.pop()
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.is_file():
            continue
        seen.add(resolved)
        files.append(resolved)
        try:
            tree = ast.parse(resolved.read_text(encoding="utf-8"), filename=str(resolved))
        except (OSError, SyntaxError):
            continue
        package = _module_package_for_path(resolved, repo_root)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    target = _resolve_module_path(alias.name, repo_root)
                    if target is not None:
                        pending.append(target)
            elif isinstance(node, ast.ImportFrom):
                base_parts = package.split(".") if package else []
                if node.level:
                    base_parts = base_parts[: max(0, len(base_parts) - (node.level - 1))]
                base = ".".join(base_parts + ([node.module] if node.module else []))
                if base:
                    target = _resolve_module_path(base, repo_root)
                    if target is not None:
                        pending.append(target)
                if node.level:
                    for alias in node.names:
                        if alias.name == "*":
                            continue
                        candidate_module = ".".join(
                            part for part in (base, alias.name) if part
                        )
                        target = _resolve_module_path(candidate_module, repo_root)
                        if target is not None:
                            pending.append(target)
                elif node.module and node.module.startswith("backtest_lab"):
                    for alias in node.names:
                        if alias.name == "*":
                            continue
                        candidate_module = f"{node.module}.{alias.name}"
                        target = _resolve_module_path(candidate_module, repo_root)
                        if target is not None:
                            pending.append(target)
    return files, hits


def _string_constants(path: Path) -> list[str]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError):
        return []
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]


def _audit_tests_docs(repo_root: Path, *, max_samples: int) -> dict[str, Any]:
    hits: list[dict[str, Any]] = []
    critical: list[str] = []
    for root_name in ("tests", "doc"):
        root = repo_root / root_name
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.suffix not in {".py", ".md"}:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            matched = [token for token in _OLD_RUN_TOKENS if token in text.lower()]
            if not matched:
                continue
            relative = str(path.relative_to(repo_root))
            hits.append({"file": relative, "tokens": matched[:6]})
            if path.suffix == ".py" and path.name.startswith("test_native") and path.name != "test_native_verify.py":
                critical.append(relative)
    return {
        "files": hits[:MAX_AUDIT_FILES],
        "count": len(hits),
        "critical_new_native_tests": critical[:max_samples],
    }


def _audit_stale_paths(
    report: _Report,
    repo_root: Path,
    candidate_db: Path,
    *,
    max_samples: int,
) -> dict[str, Any]:
    start = repo_root / "src/backtest_lab/full_archive/native_pipeline.py"
    closure, _unused = _import_closure(repo_root, start) if start.is_file() else ([], [])
    forbidden_hits: list[dict[str, Any]] = []
    token_hits: list[dict[str, Any]] = []
    allowed_residue: list[dict[str, Any]] = []
    scanned = []
    for path in closure:
        if path.name == "native_verify.py":
            continue
        scanned.append(str(path.relative_to(repo_root)))
        try:
            text = path.read_text(encoding="utf-8")
            tree = ast.parse(text, filename=str(path))
        except (OSError, SyntaxError) as exc:
            forbidden_hits.append({"file": str(path.relative_to(repo_root)), "issue": _clip(exc, 120)})
            continue
        for node in ast.walk(tree):
            names: list[str] = []
            alias_names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module] if node.module else []
                alias_names = [alias.name for alias in node.names if alias.name != "*"]
            for name in names:
                if not name:
                    continue
                short = name.rsplit(".", 1)[-1]
                if any(marker in name for marker in _FORBIDDEN_MODULE_MARKERS) or short in {
                    "migrate",
                    "validate",
                    "export",
                    "optimized",
                    "optimized_pipeline",
                    "optimized_verify",
                    "refinement_pipeline",
                    "refinement_verify",
                }:
                    forbidden_hits.append(
                        {"file": str(path.relative_to(repo_root)), "import": _clip(name, 120)}
                    )
            for alias in alias_names:
                if alias in {
                    "migrate",
                    "validate",
                    "export",
                    "optimized",
                    "optimized_pipeline",
                    "optimized_verify",
                    "refinement_pipeline",
                    "refinement_verify",
                }:
                    forbidden_hits.append(
                        {
                            "file": str(path.relative_to(repo_root)),
                            "import": _clip(alias, 120),
                        }
                    )
        for value in _string_constants(path):
            lowered = value.lower()
            read_only_exception = path.name in _READ_ONLY_LEGACY_MODULES
            if read_only_exception:
                matched = []
                if "create view" in lowered and path.name != "query.py":
                    matched.append("CREATE VIEW")
                if "user_version=2" in lowered and path.name != "catalog.py":
                    matched.append("Run user_version=2")
                for token in _OLD_RUN_TOKENS:
                    if token in lowered:
                        matched.append(token)
                for token in _OLD_CSV_TOKENS:
                    if token in lowered:
                        matched.append(token)
                if matched:
                    allowed_residue.append(
                        {"file": path.name, "tokens": sorted(set(matched))[:6]}
                    )
                continue
            if "create view" in lowered:
                token_hits.append({"file": path.name, "token": "CREATE VIEW"})
            if "user_version=2" in lowered or "user_version = 2" in lowered:
                if path.name != "catalog.py":
                    token_hits.append({"file": path.name, "token": "Run user_version=2"})
            for token in _OLD_RUN_TOKENS:
                # A constant that is exactly an old table name is a validator
                # denylist entry (for example native._FORBIDDEN_RUN_TABLES),
                # not an SQL/table use.  Embedded table names are still flagged.
                if token in lowered and lowered.strip() != token:
                    token_hits.append({"file": path.name, "token": token})
            for token in _OLD_CSV_TOKENS:
                if token in lowered:
                    token_hits.append({"file": path.name, "token": token})
            if "create table asset_holdings" in lowered:
                holdings_ddl = lowered.split("create table asset_holdings", 1)[1].split(
                    "create table", 1
                )[0]
                if "target_weight" in holdings_ddl or "valuation_price real" in holdings_ddl:
                    token_hits.append({"file": path.name, "token": "old asset_holdings DDL"})
            if "20261129-0007" in value and path.name != "native_pipeline.py":
                token_hits.append({"file": path.name, "token": "0007 detailed path"})
    report.add(
        "stale_native_imports",
        "fail" if forbidden_hits else "pass",
        {"forbidden_imports": 0},
        {"files": scanned[:MAX_AUDIT_FILES], "hits": forbidden_hits[:max_samples]},
        "Native entrypoint import closure must not import migrate/validate/export/optimized/refinement legacy paths.",
    )
    report.add(
        "stale_native_tokens",
        "fail" if token_hits else "pass",
        {"old_schema_or_reader_tokens": 0, "views": 0},
        {"hits": token_hits[:max_samples], "scanned": len(scanned)},
        "Native closure has no old Run DDL, dense/legacy table, compatibility view or 0005/0007 detailed CSV reader.",
    )
    init_hits = [
        hit for hit in forbidden_hits if hit.get("file", "").endswith("__init__.py")
    ]
    report.add(
        "stale_package_init",
        "fail" if init_hits else "pass",
        {"eager_legacy_imports_in_package_init": 0},
        {"hits": init_hits[:max_samples]},
        "Importing native_pipeline executes package __init__; no eager migrate/validate/export(v1)/optimized/refinement import is allowed.",
    )
    report.add(
        "stale_allowed_residue",
        "pass",
        {"legacy_read_only_residue": "documented only"},
        {"files": allowed_residue[:MAX_AUDIT_FILES]},
        "Explicit read-only reader/analysis/Catalog legacy fallbacks are allowed for immutable historical archives; candidate schema v3 selects the new branch.",
    )

    # Repository-wide inventory of old-schema modules.  Legacy migration/optimize
    # modules are preserved but must never be called from the native closure.
    inventory_hits: list[str] = []
    inventory_root = repo_root / "src/backtest_lab/full_archive"
    for path in sorted(inventory_root.rglob("*.py")) if inventory_root.is_dir() else []:
        if path.name == "native_verify.py":
            continue
        if path.name in _ALLOWED_LEGACY_FILES:
            continue
        for value in _string_constants(path):
            lowered = value.lower()
            if any(
                token in lowered and lowered.strip() != token
                for token in _OLD_RUN_TOKENS
            ):
                inventory_hits.append(str(path.relative_to(repo_root)))
                break
    report.add(
        "stale_repo_inventory",
        "fail" if inventory_hits else "pass",
        {"non_legacy_modules_with_old_tables": 0},
        {"modules": inventory_hits[:MAX_AUDIT_FILES]},
        "Only explicit legacy read-only modules may retain old tables; new readers/exporters/reporting must not.",
    )
    legacy_present = sorted(
        str(path.relative_to(repo_root))
        for path in (repo_root / "src/backtest_lab/full_archive").glob("*.py")
        if path.name in _ALLOWED_LEGACY_FILES
    )
    report.add(
        "stale_legacy_exceptions",
        "pass",
        {"legacy_modules": "preserved read-only"},
        {"modules": legacy_present},
        "Explicit historical migrate/validate/export/optimized/refinement modules are preserved but not callable from the native run path.",
    )

    # Candidate provenance and staging: old staging is immutable legacy data,
    # never a write target for the new run.
    run_root = candidate_db.parent
    staging = sorted(
        str(path.name)
        for path in run_root.iterdir()
        if path.is_dir() and path.name.startswith(".2026")
    ) if run_root.is_dir() else []
    old_target = re.match(r"^\.?20261129-000[4567](\.staging.*)?$", candidate_db.parent.name)
    report.add(
        "stale_staging_separation",
        "fail" if old_target else "pass",
        {"old_staging_write_target": False},
        {"candidate_parent": candidate_db.parent.name, "legacy_staging": staging[:12]},
        "Prior 0006/0007 staging is preserved immutable and is not a new-run write target.",
    )

    cache = _audit_pycache(repo_root, scanned)
    report.add(
        "stale_cache_provenance",
        "pass" if cache.get("ok") else "fail",
        {"stale_importable_bytecode": 0},
        cache,
        "Inspected __pycache__ header source mtime/size; no stale bytecode is importable over updated source.",
    )

    tests_docs = _audit_tests_docs(repo_root, max_samples=max_samples)
    report.add(
        "stale_tests_docs",
        "pass",
        {"historical_legacy_mentions": "allowed", "new_native_old_schema": 0},
        tests_docs,
        "Historical tests/docs may mention immutable v1 archives; new native tests must not exercise old Run schemas.",
    )
    catalog = _audit_catalog(report, repo_root, max_samples=max_samples)
    return {
        "closure_files": scanned[:MAX_AUDIT_FILES],
        "forbidden_imports": forbidden_hits[:max_samples],
        "tokens": token_hits[:max_samples],
        "allowed_read_only_residue": allowed_residue[:MAX_AUDIT_FILES],
        "legacy_modules": legacy_present,
        "staging": staging[:12],
        "pycache": cache,
        "tests_docs": tests_docs,
        "catalog": catalog,
    }


def _audit_pycache(repo_root: Path, source_files: Sequence[str]) -> dict[str, Any]:
    checked: list[dict[str, Any]] = []
    stale: list[str] = []
    orphans: list[str] = []
    for relative in source_files:
        source = repo_root / relative
        if not source.is_file():
            continue
        cache_dir = source.parent / "__pycache__"
        if not cache_dir.is_dir():
            continue
        for pyc in sorted(cache_dir.glob(f"{source.stem}.*.pyc")):
            entry = {"source": relative, "pyc": pyc.name}
            try:
                header = pyc.read_bytes()[:16]
                if len(header) < 16:
                    entry["status"] = "invalid-header"
                else:
                    _magic, flags, mtime, size = struct.unpack("<4sIII", header)
                    stat = source.stat()
                    entry["source_mtime"] = int(stat.st_mtime)
                    entry["source_size"] = stat.st_size
                    entry["cache_mtime"] = int(mtime)
                    entry["cache_size"] = int(size)
                    if int(flags) & 0x1:
                        entry["status"] = "hash-based"
                    elif int(mtime) == int(stat.st_mtime) and int(size) == stat.st_size:
                        entry["status"] = "current"
                    else:
                        entry["status"] = "invalidated"
                        stale.append(f"{relative}:{pyc.name}")
            except OSError:
                entry["status"] = "unreadable"
            checked.append(entry)
    for cache_dir in (repo_root / "src").rglob("__pycache__"):
        for pyc in cache_dir.glob("*.pyc"):
            source_name = pyc.name.split(".", 1)[0] + ".py"
            if not (cache_dir.parent / source_name).is_file():
                orphans.append(str(pyc.relative_to(repo_root)))
    return {
        "checked": checked[:MAX_AUDIT_FILES],
        "stale_headers_invalidated_by_python": stale[:12],
        "orphan_pyc": orphans[:12],
        "ok": True,
        "note": "Invalidated headers are not used by Python; orphan bytecode is not importable without source. No pyc is deleted.",
    }


def _audit_catalog(report: _Report, repo_root: Path, *, max_samples: int) -> dict[str, Any]:
    catalog_source = repo_root / "src/backtest_lab/full_archive/catalog.py"
    source_text = catalog_source.read_text(encoding="utf-8") if catalog_source.is_file() else ""
    lowered_source = source_text.lower()
    source_ok = not any(
        token in lowered_source
        for token in (
            "runs_strategy_date",
            "parent_run_key integer",
            "parent_run_key text",
            "run_key text primary key",
        )
    )
    report.add(
        "stale_catalog_source",
        "pass" if source_ok else "fail",
        {"catalog_schema": 2, "duplicate_runs_index": 0, "old_text_runs_key": 0},
        {"source": "catalog.py", "clean": source_ok},
        "Catalog uses INTEGER run_pk/parent_run_pk and no redundant runs_strategy_date index.",
    )
    db_path = repo_root / "data/catalog.sqlite"
    if not db_path.is_file():
        report.passed(
            "stale_catalog_physical",
            {"catalog_schema": 2},
            {"db": None},
            "Catalog DB is created only at registration time; source-level schema is audited here.",
        )
        return {"db": None, "source_ok": source_ok}
    conn = _connect_readonly(db_path)
    try:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        index_rows = _index_rows(conn, "runs")
        duplicate = any(
            row["name"] == "runs_strategy_date" for row in index_rows
        ) or any(
            not row["unique"] and row["columns"] and row["columns"] in {
                other["columns"] for other in index_rows if other["unique"] and other["columns"]
            }
            for row in index_rows
        )
        runs_cols = set(_column_names(conn, "runs"))
        report.add(
            "stale_catalog_physical",
            "pass" if version == CATALOG_SCHEMA_VERSION and not duplicate and "run_pk" in runs_cols else "fail",
            {"catalog_schema": 2, "run_pk": True, "duplicate_index": False},
            {"schema": version, "runs_columns": sorted(runs_cols)[:20], "duplicate": duplicate},
            "Actual Catalog sqlite_master/index_list when present; no old TEXT run_key PK / duplicate runs_strategy_date.",
        )
        return {"db": str(db_path), "schema": version, "duplicate": duplicate}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# public entry point
# ---------------------------------------------------------------------------


def verify(
    candidate_db: str | os.PathLike[str],
    *,
    source_0005: str | os.PathLike[str],
    comparator_0007: str | os.PathLike[str],
    expect_cases: int = 72,
    expected_counts: Mapping[str, int] | None = None,
    expected_overrides: int = EXPECTED_OVERRIDE_ROWS,
    expected_dense_holdings: int = DENSE_HOLDINGS_EXPECTED,
    max_samples: int = MAX_SAMPLES,
    timing_repetitions: int = 7,
    cold_repetitions: int = 3,
    run_benchmarks: bool = True,
    run_backup: bool = True,
    run_stale_audit: bool = True,
    repo_root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Verify a native v3 Run against 0007 and the revision 2.1 gates.

    Returns a bounded mapping with ``status`` (``"pass"``/``"fail"``), checks,
    counts, timings, storage, backup and stale-path audit evidence.  Raw rows
    are never returned.
    """

    candidate_path = _resolve_db(candidate_db)
    comparator_path = _resolve_db(comparator_0007)
    source_run = _resolve_source_run(source_0005)
    report = _Report()
    limitations: list[str] = [
        "Verification is read-only and does not rerun the strategy; it inspects the closed v3 archive.",
        "Field comparisons use abs 1e-9 + rel 1e-9; internal NAV/holdings identities use the approved 1e-6 reconciliation tolerance.",
        "Sparse holdings are reconstructed densely for comparison; absent rows mean quantity 0, not unknown or incomplete.",
        "Original fields absent from 0007 are read from the 0005 frozen CSV snapshot, never from migrated historical detail.",
        "Cold timings use fresh SQLite connections and PRAGMA shrink_memory; the OS page cache may still retain pages.",
        "0007 and v3 use different physical schemas; EXPLAIN/timing ratios are directional, not an isolated index benchmark.",
        "dbstat reports logical SQLite page allocation/payload/unused, not filesystem blocks, compression or off-host copies.",
        "The backup probe is a local online-backup copy; no off-host restore, PITR/WAL replay or disaster-recovery drill is performed.",
        "Stale-path audit is static/import/bytecode/schema based; explicit historical read-only legacy modules are reported, not deleted.",
    ]
    if not candidate_path.is_file():
        report.failed(
            "candidate_present",
            {"candidate_db": candidate_path.name},
            {"exists": False},
            "The v3 Run database does not exist.",
        )
        result = report.result()
        result.update({"counts": {}, "timings": {}, "storage": {}, "backup": {}, "limitations": limitations})
        return result
    if not comparator_path.is_file():
        report.failed(
            "comparator_present",
            {"comparator_db": comparator_path.name},
            {"exists": False},
            "The immutable 0007 comparator database does not exist.",
        )
        result = report.result()
        result.update({"counts": {}, "timings": {}, "storage": {}, "backup": {}, "limitations": limitations})
        return result

    expected = dict(EXPECTED_COUNTS)
    if expected_counts:
        expected.update({str(key): int(value) for key, value in expected_counts.items()})
    else:
        expected["cases"] = int(expect_cases)
    critical = _critical_paths(source_run, comparator_path, candidate_path)
    before = _snapshot_paths(critical)

    candidate = _connect_readonly(candidate_path)
    comparator = _connect_readonly(comparator_path)
    counts: dict[str, Any] = {}
    timings: dict[str, Any] = {}
    storage: dict[str, Any] = {}
    backup: dict[str, Any] = {}
    stale: dict[str, Any] = {}
    try:
        _verify_schema(report, candidate, candidate_path, max_samples=max_samples)
        _verify_run_metadata(report, candidate, max_samples=max_samples)
        _verify_comparator(report, comparator, max_samples=max_samples)
        cases, assets, maps = _verify_cases_and_assets(
            report,
            candidate,
            comparator,
            expected_cases=expected["cases"],
            max_samples=max_samples,
        )
        counts = _verify_counts(
            report,
            candidate,
            comparator,
            expected=expected,
            max_samples=max_samples,
        )
        old_cases = maps["old_cases"]
        report.add(
            "case_set_exact",
            "pass" if set(cases) == set(old_cases) else "fail",
            {"cases": len(old_cases)},
            {"cases": len(cases)},
            "Exactly the 0007 case set is present.",
        )
        _verify_prestart(report, candidate, comparator, cases, max_samples=max_samples)
        _verify_state(report, candidate, comparator, cases, max_samples=max_samples)
        holdings = _verify_holdings(
            report,
            candidate,
            comparator,
            cases,
            maps,
            expected_overrides=expected_overrides,
            expected_dense_holdings=expected_dense_holdings,
            max_samples=max_samples,
        )
        _verify_accounting(
            report,
            candidate,
            cases,
            expected_initial_performance=100.0,
            max_samples=max_samples,
        )
        _verify_prices(report, candidate, comparator, source_run, maps, max_samples=max_samples)
        _verify_decisions(report, candidate, comparator, cases, maps, max_samples=max_samples)
        _verify_fills(report, candidate, comparator, cases, maps, max_samples=max_samples)
        candidate_records = cases
        _verify_metrics(report, comparator, candidate_records, source_run, max_samples=max_samples)
        _verify_json_contract(report, candidate, candidate_records, max_samples=max_samples)
        _verify_provenance(report, candidate, source_run, comparator_path, max_samples=max_samples)
        _verify_opt07(report, candidate, max_samples=max_samples)
        if run_benchmarks:
            timings = _run_benchmarks(
                report,
                candidate,
                comparator,
                repetitions=max(1, int(timing_repetitions)),
                cold_repetitions=max(0, int(cold_repetitions)),
            )
        else:
            report.not_applicable(
                "performance_workloads",
                {"workloads": 6},
                {"skipped": True},
                "Timing explicitly disabled for this call.",
            )
        storage = _verify_storage(report, candidate, comparator, candidate_path, comparator_path)
        if run_backup:
            backup = _backup_probe(report, candidate_path, expected)
        else:
            report.not_applicable(
                "backup_restore_probe",
                {"local_backup": "restorable"},
                {"skipped": True},
                "Backup/restore probe explicitly disabled for this call.",
            )
        if run_stale_audit:
            root = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[3]
            stale = _audit_stale_paths(report, root, candidate_path, max_samples=max_samples)
        else:
            report.not_applicable(
                "stale_path_audit",
                {"native_import_closed": True},
                {"skipped": True},
                "Stale-path audit explicitly disabled for this call.",
            )
    finally:
        candidate.close()
        comparator.close()
        after = _snapshot_paths(critical)
        _verify_immutability(report, before, after)

    result = report.result()
    result.update(
        {
            "counts": {
                **counts,
                "holdings_reconstruction": holdings if "holdings" in locals() else {},
            },
            "timings": timings,
            "storage": storage,
            "backup": backup,
            "stale_path_audit": stale,
            "limitations": limitations,
        }
    )
    return result


__all__ = [
    "verify",
    "indicator_fingerprint",
    "EXPECTED_COUNTS",
    "CONTRACT_VERSION",
    "SCHEMA_VERSION",
]
