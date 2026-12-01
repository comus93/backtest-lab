"""Metadata-only validation for FULL run archives.

The validator is deliberately independent from the migration writer: it opens the
SQLite database read-only, inspects the physical schema, and compares every cell
of every original CSV against the matching ``source_<stem>`` table.  It never
prints rows; mismatch evidence is limited to a handful of clipped scalar values
per check.

Contract: doc/run-output-contract.md v1.1 (FULL SQLite schema v1).
"""

from __future__ import annotations

import bisect
import csv
import datetime
import hashlib
import json
import math
import os
import sqlite3
from pathlib import Path
from typing import Any, Iterable, Sequence

CONTRACT_VERSION = "1.1"

# Canonical tables/columns from doc/run-output-contract.md section 3.  Physical
# DDL may add columns; missing required columns are a failure.
CANONICAL_SCHEMA: dict[str, tuple[str, ...]] = {
    "run_metadata": ("key", "value_json"),
    "assets": ("asset_id", "symbol", "currency", "source", "calendar", "price_basis"),
    "input_prices": ("asset_id", "timestamp", "close"),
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
    "equity_curves": (
        "case_id",
        "timestamp",
        "equity",
        "performance_index",
    ),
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
    "run_metadata": ("key",),
    "assets": ("asset_id",),
    "input_prices": ("asset_id", "timestamp"),
    "case_catalog": ("case_id",),
    "position_weights": ("case_id", "timestamp"),
    "holdings": ("case_id", "timestamp", "asset_id"),
    "equity_curves": ("case_id", "timestamp"),
    "rebalance_targets": ("case_id", "decision_id"),
    "fills": ("case_id", "fill_id"),
    "performance_metrics": ("case_id",),
    "verification": ("check_id",),
}

REQUIRED_FOREIGN_KEYS: dict[str, tuple[tuple[str, str], ...]] = {
    "input_prices": (("asset_id", "assets"),),
    "case_catalog": (("asset_id", "assets"),),
    "position_weights": (("case_id", "case_catalog"),),
    "holdings": (("case_id", "case_catalog"), ("asset_id", "assets")),
    "equity_curves": (("case_id", "case_catalog"),),
    "rebalance_targets": (("case_id", "case_catalog"),),
    "fills": (("case_id", "case_catalog"), ("asset_id", "assets")),
    "performance_metrics": (("case_id", "case_catalog"),),
}

REQUIRED_INDEXES: dict[str, tuple[str, ...]] = {
    "input_prices": ("asset_id",),
    "position_weights": ("case_id",),
    "holdings": ("case_id",),
    "equity_curves": ("case_id",),
    "rebalance_targets": ("case_id",),
    "fills": ("case_id",),
}

# Source values are expected to preserve the original decimal text.  When a
# source table uses REAL/INTEGER affinity the parser round-trip is compared with
# this explicit tolerance; any larger drift is reported.
SOURCE_NUMERIC_REL_TOL = 1e-12
SOURCE_NUMERIC_ABS_TOL = 1e-12

# Cross-table reconciliation tolerances (sums of floats across tables).
RECON_REL_TOL = 1e-9
RECON_ABS_TOL = 1e-6

MAX_EVIDENCE_CHARS = 700
MAX_SCALAR_CHARS = 220

_NUMERIC_TYPE_TOKENS = ("INT", "REAL", "FLOA", "DOUB", "NUM", "DEC")


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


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


def _bounded(value: Any, *, depth: int = 0, string_limit: int = MAX_SCALAR_CHARS) -> Any:
    """JSON-safe, size-bounded representation used in check metadata."""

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
        out = {str(k)[:80]: _bounded(v, depth=depth + 1, string_limit=string_limit) for k, v in items}
        if len(value) > len(items):
            out["..."] = f"{len(value) - len(items)} more"
        return out
    if isinstance(value, (list, tuple, set)):
        items = list(value)[:12]
        out = [_bounded(v, depth=depth + 1, string_limit=string_limit) for v in items]
        if len(value) > len(items):
            out.append(f"... {len(value) - len(items)} more")
        return out
    return _clip(value)


def _json_safe(value: Any) -> Any:
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return repr(value)
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _num_equal(expected: Any, actual: Any, rel_tol: float, abs_tol: float) -> bool:
    ev = _as_float(expected)
    av = _as_float(actual)
    if ev is None or av is None:
        return False
    if ev == av:
        return True
    return math.isclose(ev, av, rel_tol=rel_tol, abs_tol=abs_tol)


def _text_equal(expected: Any, actual: Any) -> bool:
    if expected is None:
        return actual is None
    if actual is None:
        return False
    if isinstance(actual, bytes):
        try:
            actual = actual.decode("utf-8")
        except UnicodeDecodeError:
            return False
    return str(actual) == str(expected)


def _is_numeric_type(declared: str | None) -> bool:
    upper = (declared or "").upper()
    return any(token in upper for token in _NUMERIC_TYPE_TOKENS)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    uri = db_path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30)
    conn.execute("PRAGMA query_only = ON")
    return conn


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND lower(name)=lower(?)",
        (table,),
    ).fetchone()
    return row is not None


def _actual_table_name(conn: sqlite3.Connection, table: str) -> str | None:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table','view') AND lower(name)=lower(?)",
        (table,),
    ).fetchone()
    return row[0] if row else None


def _table_columns(conn: sqlite3.Connection, table: str) -> list[tuple[str, str]]:
    """Return (name, declared_type) in physical order."""

    actual = _actual_table_name(conn, table)
    if actual is None:
        return []
    return [(row[1], row[2] or "") for row in conn.execute(f"PRAGMA table_info({_quote_ident(actual)})")]


def _table_column_names(conn: sqlite3.Connection, table: str) -> list[str]:
    return [name for name, _ in _table_columns(conn, table)]


def _count(conn: sqlite3.Connection, table: str) -> int | None:
    if not _table_exists(conn, table):
        return None
    return int(conn.execute(f"SELECT COUNT(*) FROM {_quote_ident(table)}").fetchone()[0])


def _csv_header(path: Path) -> list[str]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle)
        try:
            return next(reader)
        except StopIteration:
            return []


def _csv_rows_and_header(path: Path) -> tuple[list[str], Iterable[list[str]]]:
    handle = path.open("r", encoding="utf-8", newline="")
    reader = csv.reader(handle)
    try:
        header = next(reader)
    except StopIteration:
        handle.close()
        return [], iter(())
    return header, _closing_iter(reader, handle)


def _closing_iter(iterator: Iterable[list[str]], handle: Any) -> Iterable[list[str]]:
    try:
        yield from iterator
    finally:
        handle.close()


def _row_count_csv(path: Path) -> int:
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle)
        next(reader, None)
        return sum(1 for _ in reader)


def _read_json(path: Path) -> Any:
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def _walk_files(root: Path) -> list[Path]:
    return sorted((p for p in root.rglob("*") if p.is_file()), key=lambda p: p.as_posix())


# ---------------------------------------------------------------------------
# report builder
# ---------------------------------------------------------------------------


class _Report:
    def __init__(self) -> None:
        self.checks: list[dict[str, Any]] = []

    def add(
        self,
        check_id: str,
        status: str,
        expected: Any,
        actual: Any,
        evidence: str,
    ) -> None:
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
        counts = {"total": len(self.checks), "pass": 0, "fail": 0, "not_applicable": 0}
        failures: list[str] = []
        for check in self.checks:
            counts[check["status"]] += 1
            if check["status"] == "fail":
                failures.append(check["check_id"])
        status = "failed" if counts["fail"] else "passed"
        return {
            "contract_version": CONTRACT_VERSION,
            "status": status,
            "summary": counts,
            "failed_checks": failures[:40],
            "limitations": [
                "Validation is read-only and does not rerun the strategy or recompute research outputs.",
                "Source tables are compared cell-for-cell against the original CSV text; canonical numeric checks use explicit tolerances.",
                "External inputs outside the archived source directory and unapproved regime/weakness rules are out of scope.",
            ],
            "checks": self.checks,
        }


# ---------------------------------------------------------------------------
# validation entry point
# ---------------------------------------------------------------------------


def validate_archive(
    source_dir: str | os.PathLike[str],
    db_path: str | os.PathLike[str],
    *,
    max_mismatches: int = 5,
) -> dict[str, Any]:
    """Validate a migrated FULL archive without mutating it.

    ``source_dir`` is the immutable original CSV run directory; ``db_path`` is
    the migrated SQLite file.  Returns a JSON-serialisable report with one entry
    per check (``check_id``, ``status``, ``expected``, ``actual``, ``evidence``)
    plus a summary.  No raw rows are returned: mismatch samples are clipped
    scalar values and are limited to ``max_mismatches`` per check.
    """

    source_root = Path(source_dir)
    database = Path(db_path)
    report = _Report()

    if not source_root.is_dir():
        report.failed("archive_source", "existing directory", "missing", f"source directory not found: {_clip(source_root)}")
        return report.result()
    if not database.is_file():
        report.failed("database_open", "existing SQLite file", "missing", f"database not found: {_clip(database)}")
        return report.result()

    try:
        conn = _connect_readonly(database)
    except sqlite3.Error as exc:
        report.failed("database_open", "read-only SQLite connection", "error", f"{type(exc).__name__}: {_clip(exc)}")
        return report.result()

    try:
        context = _ValidationContext(conn, source_root, report, max_mismatches=max(1, int(max_mismatches)))
        context.run()
    finally:
        conn.close()
    return report.result()


class _ValidationContext:
    def __init__(
        self,
        conn: sqlite3.Connection,
        source_root: Path,
        report: _Report,
        *,
        max_mismatches: int,
    ) -> None:
        self.conn = conn
        self.root = source_root
        self.report = report
        self.max_mismatches = max_mismatches
        self.files = _walk_files(source_root)
        self.root_csvs = sorted(
            (p for p in self.files if p.parent == source_root and p.suffix.lower() == ".csv"),
            key=lambda p: p.name,
        )
        self.snapshot_dir = source_root / "source_snapshot"
        self.snapshot_csvs = sorted(
            (p for p in self.snapshot_dir.glob("*.csv")) if self.snapshot_dir.is_dir() else [],
            key=lambda p: p.name,
        )
        self.source_manifest = _read_json(source_root / "manifest.json")
        if not isinstance(self.source_manifest, dict):
            self.source_manifest = {}
        self.source_run_id = str(self.source_manifest.get("run_id", "") or "")
        self.csv_row_counts: dict[str, int] = {}
        self.csv_headers: dict[str, list[str]] = {}
        self._equity_cache: dict[str, tuple[list[str], dict[str, float]]] = {}

    # -- orchestration -----------------------------------------------------

    def run(self) -> None:
        self._check_database()
        self._check_schema_contract()
        self._check_metadata()
        source_rows = self._check_source_tables()
        snapshot_rows = self._check_snapshot_tables()
        self._check_source_hashes()
        self._check_canonical_rows(source_rows, snapshot_rows)
        self._check_canonical_keys()
        self._check_case_identity()
        self._check_input_prices()
        self._check_equity_wide()
        self._check_metrics_parity()
        self._check_annual_parity()
        self._check_comparative_parity()
        self._check_decisions_parity()
        self._check_fills_parity()
        self._check_position_weights_parity()
        self._check_nav_reconciliation()
        self._check_cost_reconciliation()
        self._check_indexes()

    # -- database-level ----------------------------------------------------

    def _check_database(self) -> None:
        try:
            integrity = [row[0] for row in self.conn.execute("PRAGMA integrity_check")]
        except sqlite3.Error as exc:
            self.report.failed("db_integrity", "integrity_check=ok", "error", f"{type(exc).__name__}: {_clip(exc)}")
        else:
            ok = integrity == ["ok"]
            self.report.add(
                "db_integrity",
                "pass" if ok else "fail",
                "integrity_check=ok",
                "integrity_check=ok" if ok else f"integrity_check={_clip(integrity[:3])}",
                "SQLite page-level integrity check" if ok else f"{len(integrity)} integrity messages; first: {_clip(integrity[0] if integrity else '')}",
            )

        try:
            fk_rows = self.conn.execute("PRAGMA foreign_key_check").fetchall()
        except sqlite3.Error as exc:
            self.report.failed("db_foreign_keys", "no FK violations", "error", f"{type(exc).__name__}: {_clip(exc)}")
        else:
            ok = not fk_rows
            self.report.add(
                "db_foreign_keys",
                "pass" if ok else "fail",
                "PRAGMA foreign_key_check: 0 rows",
                f"{len(fk_rows)} violation rows",
                "no foreign-key violations"
                if ok
                else "violations: " + _clip([(r[0], r[1], r[2]) for r in fk_rows[: self.max_mismatches]]),
            )

    def _check_schema_contract(self) -> None:
        missing_tables: list[str] = []
        missing_columns: dict[str, list[str]] = {}
        for table, columns in CANONICAL_SCHEMA.items():
            if not _table_exists(self.conn, table):
                missing_tables.append(table)
                continue
            actual = set(_table_column_names(self.conn, table))
            missing = [column for column in columns if column not in actual]
            if missing:
                missing_columns[table] = missing
        ok = not missing_tables and not missing_columns
        self.report.add(
            "schema_contract",
            "pass" if ok else "fail",
            f"{len(CANONICAL_SCHEMA)} canonical tables with required columns",
            {"missing_tables": missing_tables, "missing_columns": missing_columns},
            "all canonical tables and required columns present"
            if ok
            else "missing tables/columns listed; contract section 3",
        )

        self._check_foreign_key_declarations()

    def _check_foreign_key_declarations(self) -> None:
        missing: dict[str, list[str]] = {}
        for table, required in REQUIRED_FOREIGN_KEYS.items():
            if not _table_exists(self.conn, table):
                missing[table] = [f"table missing; expected FK {local}->{parent}" for local, parent in required]
                continue
            actual = self.conn.execute(f"PRAGMA foreign_key_list({_quote_ident(table)})").fetchall()
            # row: id, seq, table, from, to, on_update, on_delete, match
            actual_pairs = {(row[3], str(row[2]).lower()) for row in actual}
            absent = [f"{local}->{parent}" for local, parent in required if (local, parent) not in actual_pairs]
            if absent:
                missing[table] = absent
        ok = not missing
        self.report.add(
            "db_foreign_key_design",
            "pass" if ok else "fail",
            "declared FKs for case/asset ownership",
            missing,
            "all required FK declarations present"
            if ok
            else "missing FK declarations; contract section 3 requires case/asset FKs",
        )

    def _check_metadata(self) -> None:
        if not _table_exists(self.conn, "run_metadata"):
            self.report.failed("db_metadata", "run_metadata rows", "table missing", "run_metadata table is absent")
            return
        rows = self.conn.execute("SELECT key, value_json FROM run_metadata").fetchall()
        flat: dict[str, Any] = {}
        invalid = 0
        for key, raw in rows:
            try:
                value = json.loads(raw) if isinstance(raw, str) else raw
            except (TypeError, ValueError):
                invalid += 1
                value = raw
            flat[str(key)] = value

        def find(*names: str, containers: tuple[str, ...] = ()) -> Any:
            for name in names:
                if name in flat:
                    return flat[name]
            for container in containers:
                value = flat.get(container)
                if isinstance(value, dict):
                    for name in names:
                        if name in value:
                            return value[name]
            return None

        run_id = find("run_id", "run_identity", "identity", containers=("run_identity", "identity", "run"))
        if isinstance(run_id, dict):
            run_id = run_id.get("run_id") or run_id.get("identity")
        profile = find("profile", containers=("run_identity", "identity", "manifest"))
        contract_version = find("contract_version", "contractVersion", containers=("run_identity", "manifest"))
        schema_version = find("schema_version", "schemaVersion", containers=("run_identity", "manifest"))
        source_run_id = find("source_run_id", "sourceRunId", "original_run_id", "original_run", containers=("lineage",))
        if isinstance(flat.get("lineage"), dict):
            lineage = flat["lineage"]
            source_run_id = source_run_id or lineage.get("source_run_id") or lineage.get("original_run_id")

        problems: list[str] = []
        if not isinstance(run_id, str) or not run_id.strip():
            problems.append("run_id missing")
        if not isinstance(profile, str) or profile.upper() != "FULL":
            problems.append(f"profile={_clip(profile)} expected FULL")
        if not isinstance(contract_version, str) or CONTRACT_VERSION not in contract_version:
            problems.append(f"contract_version={_clip(contract_version)} expected {CONTRACT_VERSION}")
        if str(schema_version) != "1":
            problems.append(f"schema_version={_clip(schema_version)} expected 1")
        if self.source_run_id:
            if source_run_id is None:
                problems.append("source lineage run id missing")
            elif str(source_run_id) != self.source_run_id:
                problems.append(f"lineage source_run_id={_clip(source_run_id)} expected {self.source_run_id}")
            if isinstance(run_id, str) and run_id == self.source_run_id:
                problems.append("migration must use a new run_id, not the source run id")
        if invalid:
            problems.append(f"{invalid} invalid JSON metadata values")

        ok = not problems
        self.report.add(
            "db_metadata",
            "pass" if ok else "fail",
            {
                "profile": "FULL",
                "contract_version": CONTRACT_VERSION,
                "schema_version": 1,
                "source_run_id": self.source_run_id or None,
            },
            {"run_id": run_id, "profile": profile, "keys": len(flat)},
            "identity, version and lineage metadata present"
            if ok
            else "; ".join(problems)[:MAX_EVIDENCE_CHARS],
        )

    # -- source CSV tables -------------------------------------------------

    @staticmethod
    def _source_table_for(path: Path) -> str:
        return f"source_{path.stem}"

    def _check_source_tables(self) -> dict[str, int]:
        rows_by_stem: dict[str, int] = {}
        for path in self.root_csvs:
            table = self._source_table_for(path)
            self.csv_headers[path.name] = _csv_header(path)
            rows_by_stem[path.name] = _row_count_csv(path)
            self._check_one_source_table(
                path=path,
                table=table,
                check_id=f"source_table_{path.stem}",
                allow_missing_prefix=False,
            )
        self.csv_row_counts = dict(rows_by_stem)
        return rows_by_stem

    def _check_snapshot_tables(self) -> dict[str, int]:
        rows_by_symbol: dict[str, int] = {}
        for path in self.snapshot_csvs:
            symbol = path.stem
            rows_by_symbol[symbol] = _row_count_csv(path)
            candidates = [f"source_snapshot_{symbol}", f"source_snapshot_{symbol.lower()}", "source_snapshot"]
            found = None
            for candidate in candidates:
                if _table_exists(self.conn, candidate):
                    found = candidate
                    break
            if found is None:
                self.report.failed(
                    f"snapshot_raw_{symbol}",
                    f"raw table one of {candidates[0]}/source_snapshot",
                    "not found",
                    "source snapshot CSV is not preserved losslessly in a source_* table",
                )
                continue
            self._check_one_source_table(
                path=path,
                table=found,
                check_id=f"snapshot_raw_{symbol}",
                allow_missing_prefix=True,
                filter_symbol=symbol if found == "source_snapshot" and "symbol" in _table_column_names(self.conn, found) else None,
            )
        return rows_by_symbol

    def _check_one_source_table(
        self,
        *,
        path: Path,
        table: str,
        check_id: str,
        allow_missing_prefix: bool,
        filter_symbol: str | None = None,
    ) -> None:
        if not _table_exists(self.conn, table):
            self.report.failed(check_id, f"table {table}", "table missing", f"expected source table {table} for {path.name}")
            return

        expected_header = self.csv_headers.get(path.name)
        if expected_header is None:
            expected_header = _csv_header(path)
            self.csv_headers[path.name] = expected_header
        actual_columns = _table_columns(self.conn, table)
        actual_names = [name for name, _ in actual_columns]
        compare_names = actual_names
        if filter_symbol is not None and actual_names and actual_names[0] == "symbol":
            compare_names = actual_names[1:]
        header_ok = compare_names == expected_header
        if not header_ok:
            self.report.failed(
                check_id,
                {"table": table, "columns": expected_header},
                {"table": table, "columns": actual_names},
                "source table headers/order differ from the original CSV; lossless preservation requires identical headers",
            )
            return

        numeric_flags = [_is_numeric_type(declared) for _, declared in actual_columns]
        if filter_symbol is not None:
            numeric_flags = numeric_flags[1:]

        sql = f"SELECT * FROM {_quote_ident(table)}"
        params: tuple[Any, ...] = ()
        if filter_symbol is not None:
            sql += " WHERE symbol = ?"
            params = (filter_symbol,)
        cursor = self.conn.execute(sql, params)
        mismatches = 0
        samples: list[str] = []
        max_numeric_diff = 0.0
        rows_compared = 0
        csv_rows = 0
        extra_db_rows = 0
        header, iterator = _csv_rows_and_header(path)
        try:
            for csv_row in iterator:
                csv_rows += 1
                db_row = cursor.fetchone()
                if db_row is None:
                    mismatches += max(1, len(csv_row))
                    if len(samples) < self.max_mismatches:
                        samples.append(f"row {csv_rows}: database row missing")
                    # keep consuming CSV without DB rows; count only.
                    continue
                rows_compared += 1
                if filter_symbol is not None:
                    db_row = db_row[1:]
                width = max(len(csv_row), len(db_row))
                for index in range(width):
                    expected = csv_row[index] if index < len(csv_row) else None
                    actual = db_row[index] if index < len(db_row) else None
                    numeric = numeric_flags[index] if index < len(numeric_flags) else False
                    if numeric:
                        if expected is None or actual is None:
                            equal = expected is None and actual is None
                        else:
                            equal = _num_equal(expected, actual, SOURCE_NUMERIC_REL_TOL, SOURCE_NUMERIC_ABS_TOL)
                            if not equal:
                                ev = _as_float(expected)
                                av = _as_float(actual)
                                if ev is not None and av is not None:
                                    max_numeric_diff = max(max_numeric_diff, abs(ev - av))
                    else:
                        equal = _text_equal(expected, actual)
                    if not equal:
                        mismatches += 1
                        if len(samples) < self.max_mismatches:
                            column_name = expected_header[index] if index < len(expected_header) else f"col{index}"
                            samples.append(
                                f"row {csv_rows} col {column_name!r}: csv={_clip(expected, 60)} db={_clip(actual, 60)}"
                            )
            for db_row in cursor:
                extra_db_rows += 1
                mismatches += max(1, len(db_row))
                if len(samples) < self.max_mismatches:
                    samples.append(f"row {csv_rows + extra_db_rows}: unexpected database row")
        finally:
            cursor.close()

        expected_rows = self.csv_row_counts.get(path.name)
        if expected_rows is None:
            expected_rows = csv_rows
        ok = mismatches == 0 and csv_rows == expected_rows and extra_db_rows == 0
        self.report.add(
            check_id,
            "pass" if ok else "fail",
            {
                "table": table,
                "rows": expected_rows,
                "columns": len(expected_header),
                "numeric_columns": sum(1 for flag in numeric_flags if flag),
            },
            {
                "rows": rows_compared + extra_db_rows,
                "mismatched_cells": mismatches,
                "extra_rows": extra_db_rows,
                "max_numeric_diff": max_numeric_diff,
            },
            "all cells match original CSV (exact text; numeric tolerance "
            f"{SOURCE_NUMERIC_REL_TOL:g}/{SOURCE_NUMERIC_ABS_TOL:g})"
            if ok
            else _clip("; ".join(samples) + (f"; total mismatched cells: {mismatches}" if mismatches else ""), MAX_EVIDENCE_CHARS),
        )

    # -- hashes ------------------------------------------------------------

    def _check_source_hashes(self) -> None:
        actual: dict[str, dict[str, Any]] = {}
        for path in self.files:
            rel = path.relative_to(self.root).as_posix()
            actual[rel] = {"sha256": _sha256_file(path), "bytes": path.stat().st_size}

        recorded, recorded_source = self._recorded_hashes()
        file_metadata = self._source_file_metadata()
        manifest_hashes = self._manifest_hashes()

        mismatch: list[str] = []
        missing: list[str] = []
        metadata_mismatch: list[str] = []
        compared = 0
        for rel, info in actual.items():
            expected_hash = recorded.get(rel)
            if expected_hash is None:
                missing.append(rel)
                continue
            compared += 1
            if expected_hash != info["sha256"]:
                if len(mismatch) < self.max_mismatches:
                    mismatch.append(rel)
            entry = file_metadata.get(rel)
            if entry is None:
                if len(metadata_mismatch) < self.max_mismatches:
                    metadata_mismatch.append(f"{rel}: no source_files_json entry")
                continue
            if entry.get("bytes") is not None and int(entry["bytes"]) != info["bytes"]:
                if len(metadata_mismatch) < self.max_mismatches:
                    metadata_mismatch.append(f"{rel}: bytes {entry['bytes']} != {info['bytes']}")
                continue
            if rel.lower().endswith(".csv"):
                path = self.root / rel
                actual_rows = _row_count_csv(path)
                actual_header = _csv_header(path)
                expected_rows = entry.get("rows")
                if expected_rows is not None and int(expected_rows) != actual_rows:
                    if len(metadata_mismatch) < self.max_mismatches:
                        metadata_mismatch.append(f"{rel}: rows {expected_rows} != {actual_rows}")
                expected_columns = entry.get("columns")
                if expected_columns is not None and int(expected_columns) != len(actual_header):
                    if len(metadata_mismatch) < self.max_mismatches:
                        metadata_mismatch.append(f"{rel}: columns {expected_columns} != {len(actual_header)}")
                expected_header = entry.get("header")
                if isinstance(expected_header, list) and expected_header != actual_header:
                    if len(metadata_mismatch) < self.max_mismatches:
                        metadata_mismatch.append(f"{rel}: header differs")

        manifest_mismatch: list[str] = []
        for rel, expected_hash in manifest_hashes.items():
            info = actual.get(rel)
            if info is not None and info["sha256"] != expected_hash and len(manifest_mismatch) < self.max_mismatches:
                manifest_mismatch.append(rel)

        problems = []
        if not recorded:
            problems.append("no source SHA-256 map in run_metadata")
        if missing:
            problems.append(f"{len(missing)} files without recorded hash")
        if mismatch:
            problems.append(f"{len(mismatch)} hash mismatches")
        if metadata_mismatch:
            problems.append(f"{len(metadata_mismatch)} source_files_json size/header mismatches")
        if manifest_mismatch:
            problems.append(f"{len(manifest_mismatch)} hashes disagree with source manifest")
        ok = not problems
        self.report.add(
            "source_hashes",
            "pass" if ok else "fail",
            {"files": len(actual), "hash_source": recorded_source or "none"},
            {
                "recorded_files": len(recorded),
                "compared_files": compared,
                "manifest_recorded": len(manifest_hashes),
                "missing": missing[: self.max_mismatches],
                "mismatches": mismatch[: self.max_mismatches],
                "metadata_mismatches": metadata_mismatch[: self.max_mismatches],
            },
            "all original source bytes, sizes and CSV headers match recorded metadata"
            if ok
            else _clip("; ".join(problems), MAX_EVIDENCE_CHARS),
        )

        self._check_code_hashes()

    def _source_file_metadata(self) -> dict[str, dict[str, Any]]:
        if not _table_exists(self.conn, "run_metadata"):
            return {}
        row = self.conn.execute(
            "SELECT value_json FROM run_metadata WHERE key = 'source_files_json'"
        ).fetchone()
        if row is None:
            return {}
        try:
            value = json.loads(row[0]) if isinstance(row[0], str) else row[0]
        except (TypeError, ValueError):
            return {}
        if not isinstance(value, dict):
            return {}
        out: dict[str, dict[str, Any]] = {}
        for path, entry in value.items():
            rel = self._relative_source_path(str(path))
            if rel is not None and isinstance(entry, dict):
                out[rel] = entry
        return out

    def _check_code_hashes(self) -> None:
        expected = self.source_manifest.get("git", {}).get("dirty_code_sha256") if isinstance(self.source_manifest.get("git"), dict) else None
        if not _table_exists(self.conn, "run_metadata"):
            self.report.failed("code_hashes", "dirty_code_sha256_json", "metadata table missing", "run_metadata absent")
            return
        row = self.conn.execute(
            "SELECT value_json FROM run_metadata WHERE key = 'dirty_code_sha256_json'"
        ).fetchone()
        if row is None:
            self.report.failed(
                "code_hashes",
                "run_metadata.dirty_code_sha256_json",
                "key missing",
                "dirty code hash map must be preserved verbatim",
            )
            return
        try:
            actual = json.loads(row[0]) if isinstance(row[0], str) else row[0]
        except (TypeError, ValueError):
            actual = "<invalid JSON>"
        ok = actual == expected
        self.report.add(
            "code_hashes",
            "pass" if ok else "fail",
            {"files": len(expected) if isinstance(expected, dict) else 0},
            {"files": len(actual) if isinstance(actual, dict) else 0},
            "dirty code SHA-256 map preserved verbatim"
            if ok
            else "dirty_code_sha256_json differs from source manifest.git.dirty_code_sha256",
        )

    def _recorded_hashes(self) -> tuple[dict[str, str], str]:
        """Extract relative-path -> sha256 from the DB metadata.

        Preferred key is ``source_files_json``; a handful of obvious aliases and
        a structural fallback keep the validator useful if the writer nests the
        map under a manifest blob.
        """

        if not _table_exists(self.conn, "run_metadata"):
            return {}, ""
        rows = self.conn.execute("SELECT key, value_json FROM run_metadata").fetchall()
        parsed: dict[str, Any] = {}
        for key, raw in rows:
            try:
                parsed[str(key)] = json.loads(raw) if isinstance(raw, str) else raw
            except (TypeError, ValueError):
                parsed[str(key)] = raw

        candidates = (
            "source_files_json",
            "source_files",
            "source_hashes_json",
            "source_hashes",
            "source_sha256_json",
            "source_file_hashes",
            "artifacts_json",
        )
        for key in candidates:
            if key in parsed:
                normalized = self._normalize_hash_map(parsed[key])
                if normalized:
                    return normalized, f"run_metadata.{key}"

        # Structural fallback: any metadata value that looks like a file map.
        for key, value in parsed.items():
            normalized = self._normalize_hash_map(value)
            if normalized:
                return normalized, f"run_metadata.{key}"
            if isinstance(value, dict):
                for nested_key, nested_value in value.items():
                    normalized = self._normalize_hash_map(nested_value)
                    if normalized:
                        return normalized, f"run_metadata.{key}.{nested_key}"
        return {}, ""

    def _normalize_hash_map(self, value: Any) -> dict[str, str]:
        out: dict[str, str] = {}

        def add(path: Any, digest: Any) -> None:
            if not isinstance(path, str) or not isinstance(digest, str):
                return
            digest = digest.lower().strip()
            if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
                return
            rel = self._relative_source_path(path)
            if rel is not None:
                out[rel] = digest

        def walk(node: Any, hint: str | None = None) -> None:
            if isinstance(node, dict):
                if "sha256" in node:
                    add(
                        node.get("path")
                        or node.get("relative_path")
                        or node.get("file")
                        or node.get("name")
                        or hint,
                        node.get("sha256"),
                    )
                for key, nested in node.items():
                    if isinstance(nested, str) and isinstance(key, str):
                        add(key, nested)
                    else:
                        walk(nested, hint=str(key))
            elif isinstance(node, list):
                for item in node:
                    walk(item, hint=hint)

        walk(value)
        return out

    def _relative_source_path(self, recorded: str) -> str | None:
        normalized = recorded.replace("\\", "/").strip()
        while normalized.startswith("./"):
            normalized = normalized[2:]
        known = {p.relative_to(self.root).as_posix() for p in self.files}
        if normalized in known:
            return normalized
        root_name = self.root.name
        marker = f"/{root_name}/"
        if marker in normalized:
            candidate = normalized.split(marker, 1)[1]
            if candidate in known:
                return candidate
        if "/" in normalized:
            candidate = normalized.split("/", 1)[1]
            if candidate in known:
                return candidate
        # Unique basename fallback.
        basename = normalized.rsplit("/", 1)[-1]
        matches = [rel for rel in known if rel.rsplit("/", 1)[-1] == basename]
        if len(matches) == 1:
            return matches[0]
        return None

    def _manifest_hashes(self) -> dict[str, str]:
        out: dict[str, str] = {}
        manifest = self.source_manifest
        if not isinstance(manifest, dict):
            return out
        entries: list[Any] = []
        for key in ("outputs", "analysis_outputs"):
            value = manifest.get(key)
            if isinstance(value, list):
                entries.extend(value)
        snapshot = manifest.get("source_snapshot")
        if isinstance(snapshot, dict) and isinstance(snapshot.get("files"), list):
            entries.extend(snapshot["files"])
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            path = entry.get("archived_path") or entry.get("path") or entry.get("source_path")
            digest = entry.get("sha256")
            if not isinstance(path, str) or not isinstance(digest, str):
                continue
            rel = self._relative_source_path(path)
            if rel is not None:
                out[rel] = digest.lower()
        return out

    # -- canonical counts / keys ------------------------------------------

    def _check_canonical_rows(self, source_rows: dict[str, int], snapshot_rows: dict[str, int]) -> None:
        actual = {table: _count(self.conn, table) for table in CANONICAL_SCHEMA}
        expected: dict[str, Any] = {
            "case_catalog": source_rows.get("case_catalog.csv"),
            "position_weights": source_rows.get("position_weights.csv"),
            "holdings": source_rows.get("position_weights.csv"),
            "rebalance_targets": source_rows.get("rebalance_targets.csv"),
            "fills": source_rows.get("fills.csv"),
            "performance_metrics": source_rows.get("performance_summary.csv"),
            "input_prices": sum(snapshot_rows.values()),
        }
        # equity_curves is wide in the source: every timestamp x case cell plus
        # an explicit pre-start reference row per case.
        wide_rows = source_rows.get("equity_curves.csv")
        case_count = _count(self.conn, "case_catalog") if _table_exists(self.conn, "case_catalog") else None
        if wide_rows is not None and case_count is not None:
            cells = wide_rows * case_count
            equity_actual = actual.get("equity_curves")
            expected["equity_curves"] = {"cells": cells, "max_with_prestart": cells + case_count}
            expected["_equity_actual"] = equity_actual
            expected["_equity_rows"] = wide_rows
        else:
            expected["equity_curves"] = "wide cell count unknown"

        problems: dict[str, Any] = {}
        for table, want in expected.items():
            if table.startswith("_"):
                continue
            have = actual.get(table)
            if table == "equity_curves" and isinstance(want, dict):
                cells = want["cells"]
                max_rows = want["max_with_prestart"]
                if have is None or not (cells <= have <= max_rows):
                    problems[table] = {"expected": want, "actual": have}
                continue
            if isinstance(want, int) and have != want:
                problems[table] = {"expected": want, "actual": have}
        for table in ("run_metadata",):
            if actual.get(table) in (None, 0):
                problems[table] = {"expected": ">0", "actual": actual.get(table)}
        # assets must cover each snapshot symbol at least once
        if _table_exists(self.conn, "assets") and snapshot_rows:
            symbols = {
                str(row[0]).upper()
                for row in self.conn.execute("SELECT symbol FROM assets")
                if row[0] is not None
            }
            absent = sorted(symbol for symbol in snapshot_rows if symbol.upper() not in symbols)
            if absent:
                problems["assets"] = {"missing_symbols": absent}

        ok = not problems
        self.report.add(
            "canonical_row_counts",
            "pass" if ok else "fail",
            {key: value for key, value in expected.items() if not key.startswith("_")},
            actual,
            "canonical row counts match original archive"
            if ok
            else _clip(problems, MAX_EVIDENCE_CHARS),
        )

    def _check_canonical_keys(self) -> None:
        problems: dict[str, Any] = {}
        for table, keys in LOGICAL_KEYS.items():
            if not _table_exists(self.conn, table):
                continue
            quoted_keys = ", ".join(_quote_ident(key) for key in keys)
            try:
                duplicates = self.conn.execute(
                    f"SELECT COUNT(*) FROM (SELECT 1 FROM {_quote_ident(table)} "
                    f"GROUP BY {quoted_keys} HAVING COUNT(*) > 1)"
                ).fetchone()[0]
                nulls = self.conn.execute(
                    f"SELECT COUNT(*) FROM {_quote_ident(table)} WHERE "
                    + " OR ".join(f"{_quote_ident(key)} IS NULL" for key in keys)
                ).fetchone()[0]
            except sqlite3.Error as exc:
                problems[table] = f"{type(exc).__name__}: {_clip(exc)}"
                continue
            if duplicates or nulls:
                problems[table] = {"duplicate_keys": duplicates, "null_keys": nulls}
        ok = not problems
        self.report.add(
            "canonical_keys",
            "pass" if ok else "fail",
            "unique non-null logical keys",
            problems,
            "logical keys are unique and non-null" if ok else "duplicate/null keys found",
        )

    def _check_case_identity(self) -> None:
        if not _table_exists(self.conn, "case_catalog") or "case_catalog.csv" not in self.csv_headers:
            self.report.failed("case_identity", "case_catalog rows", "missing table", "case_catalog table missing")
            return
        source_ids: list[str] = []
        params_invalid = 0
        with (self.root / "case_catalog.csv").open("r", encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                source_ids.append(str(row.get("case_id", "")))
        rows = self.conn.execute("SELECT case_id, parameters_json, start_date, end_date FROM case_catalog").fetchall()
        db_ids = [str(row[0]) for row in rows]
        for _, parameters_json, _, _ in rows:
            try:
                json.loads(parameters_json) if parameters_json not in (None, "") else None
            except (TypeError, ValueError):
                params_invalid += 1
        expected_set = {value for value in source_ids if value}
        actual_set = {value for value in db_ids if value}
        missing = sorted(expected_set - actual_set)
        extra = sorted(actual_set - expected_set)
        ordered_source = [value for value in source_ids if value]
        duplicate_source = len(ordered_source) != len(set(ordered_source))
        ok = not missing and not extra and not params_invalid and not duplicate_source
        self.report.add(
            "case_identity",
            "pass" if ok else "fail",
            {"cases": len(expected_set), "source_rows": len(source_ids)},
            {"cases": len(actual_set), "rows": len(db_ids), "invalid_parameters_json": params_invalid},
            "case ids, catalog coverage and parameter JSON match"
            if ok
            else _clip(
                {
                    "missing": missing[: self.max_mismatches],
                    "extra": extra[: self.max_mismatches],
                    "duplicate_source": duplicate_source,
                    "invalid_parameters_json": params_invalid,
                },
                MAX_EVIDENCE_CHARS,
            ),
        )

    # -- prices / equity ---------------------------------------------------

    def _check_input_prices(self) -> None:
        if not self.snapshot_csvs:
            self.report.not_applicable("input_prices", "snapshot CSVs", "none", "no source_snapshot asset CSVs present")
            return
        if not _table_exists(self.conn, "input_prices"):
            self.report.failed("input_prices", "input_prices table", "missing", "input_prices table absent")
            return
        input_columns = _table_column_names(self.conn, "input_prices")
        canonical_map = {
            "timestamp": "timestamp",
            "close": "close",
            "open": "open",
            "high": "high",
            "low": "low",
            "volume": "volume",
            "capital gains": "capital_gains",
            "dividends": "dividends",
            "stock splits": "stock_splits",
        }
        asset_rows = {}
        if _table_exists(self.conn, "assets"):
            for asset_id, symbol in self.conn.execute("SELECT asset_id, symbol FROM assets"):
                if symbol is not None:
                    asset_rows[str(symbol).upper()] = str(asset_id)

        for path in self.snapshot_csvs:
            symbol = path.stem
            asset_id = asset_rows.get(symbol.upper())
            if asset_id is None:
                self.report.failed(
                    f"input_prices_{symbol}",
                    f"assets row for symbol {symbol}",
                    "missing",
                    "source snapshot asset has no assets mapping",
                )
                continue
            canonical_rows = self.conn.execute(
                "SELECT * FROM input_prices WHERE asset_id = ?",
                (asset_id,),
            )
            columns = [description[0] for description in canonical_rows.description]
            by_timestamp: dict[str, tuple[Any, ...]] = {}
            for row in canonical_rows:
                by_timestamp[str(row[columns.index("timestamp")])] = row
            header = _csv_header(path)
            header_map = {name.lower(): index for index, name in enumerate(header)}
            mismatches = 0
            samples: list[str] = []
            seen: set[str] = set()
            rows_checked = 0
            max_diff = 0.0
            with path.open("r", encoding="utf-8", newline="") as handle:
                reader = csv.DictReader(handle)
                for row in reader:
                    rows_checked += 1
                    timestamp = str(row.get("timestamp", ""))
                    seen.add(timestamp)
                    db_row = by_timestamp.get(timestamp)
                    if db_row is None:
                        mismatches += 1
                        if len(samples) < self.max_mismatches:
                            samples.append(f"{timestamp}: missing input_prices row")
                        continue
                    for source_name, canonical_name in canonical_map.items():
                        if source_name not in header_map:
                            continue
                        if canonical_name not in columns:
                            continue
                        expected = row.get(header[header_map[source_name]])
                        actual = db_row[columns.index(canonical_name)]
                        if expected == "":
                            expected = None
                        if expected is None or actual is None:
                            equal = expected is None and actual is None
                        elif source_name in ("timestamp",):
                            equal = _text_equal(expected, actual)
                        else:
                            equal = _num_equal(expected, actual, SOURCE_NUMERIC_REL_TOL, SOURCE_NUMERIC_ABS_TOL)
                            if not equal:
                                ev, av = _as_float(expected), _as_float(actual)
                                if ev is not None and av is not None:
                                    max_diff = max(max_diff, abs(ev - av))
                        if not equal:
                            mismatches += 1
                            if len(samples) < self.max_mismatches:
                                samples.append(
                                    f"{timestamp} {canonical_name}: csv={_clip(expected, 40)} db={_clip(actual, 40)}"
                                )
            extra = sorted(set(by_timestamp) - seen)
            ok = mismatches == 0 and not extra and rows_checked == len(by_timestamp)
            self.report.add(
                f"input_prices_{symbol}",
                "pass" if ok else "fail",
                {"asset_id": asset_id, "rows": rows_checked, "columns": len(header)},
                {"rows": len(by_timestamp), "mismatches": mismatches, "extra_rows": len(extra), "max_diff": max_diff},
                "all source snapshot rows match input_prices"
                if ok
                else _clip(
                    "; ".join(samples) + (f"; extra timestamps: {_clip(extra[: self.max_mismatches])}" if extra else ""),
                    MAX_EVIDENCE_CHARS,
                ),
            )

    def _initial_nav(self) -> float | None:
        """Find the run's initial NAV from source manifest or DB metadata."""

        keys = ("initial_cash_usd", "initial_nav", "initial_cash", "initial_capital", "initial_equity")

        def search(node: Any, depth: int = 0) -> float | None:
            if depth > 5:
                return None
            if isinstance(node, dict):
                for key in keys:
                    if key in node:
                        value = _as_float(node[key])
                        if value:
                            return value
                for value in node.values():
                    found = search(value, depth + 1)
                    if found:
                        return found
            elif isinstance(node, list):
                for item in node:
                    found = search(item, depth + 1)
                    if found:
                        return found
            return None

        found = search(self.source_manifest.get("config"))
        if found:
            return found
        if _table_exists(self.conn, "run_metadata"):
            for (raw,) in self.conn.execute("SELECT value_json FROM run_metadata"):
                try:
                    value = json.loads(raw) if isinstance(raw, str) else raw
                except (TypeError, ValueError):
                    continue
                found = search(value)
                if found:
                    return found
        return None

    def _case_equity(self, case_id: str) -> tuple[list[str], dict[str, float]]:
        cached = self._equity_cache.get(case_id)
        if cached is not None:
            return cached
        rows = self.conn.execute(
            "SELECT timestamp, equity FROM equity_curves WHERE case_id = ? ORDER BY timestamp",
            (case_id,),
        ).fetchall()
        timestamps = [str(row[0]) for row in rows]
        values = {str(row[0]): float(row[1]) for row in rows if row[1] is not None}
        self._equity_cache[case_id] = (timestamps, values)
        return timestamps, values

    def _check_equity_wide(self) -> None:
        path = self.root / "equity_curves.csv"
        if not path.is_file():
            self.report.not_applicable("equity_curves_wide", "equity_curves.csv", "missing", "wide equity CSV absent")
            return
        if not _table_exists(self.conn, "equity_curves") or not _table_exists(self.conn, "case_catalog"):
            self.report.failed("equity_curves_wide", "equity_curves table", "missing", "canonical equity_curves/case_catalog missing")
            return
        catalog_ids = {str(row[0]) for row in self.conn.execute("SELECT case_id FROM case_catalog")}
        initial = self._initial_nav()
        header, iterator = _csv_rows_and_header(path)
        if not header or header[0] != "timestamp":
            self.report.failed("equity_curves_wide", "timestamp first column", _clip(header[:2]), "unexpected wide equity header")
            return
        case_columns = header[1:]
        missing_cases = sorted(set(case_columns) - catalog_ids)
        maps: dict[str, dict[str, float]] = {}
        indexes: dict[str, dict[str, float | None]] = {}
        for case_id in case_columns:
            try:
                rows = self.conn.execute(
                    "SELECT timestamp, equity, performance_index FROM equity_curves WHERE case_id = ? ORDER BY timestamp",
                    (case_id,),
                ).fetchall()
            except sqlite3.Error:
                rows = []
            maps[case_id] = {str(row[0]): float(row[1]) for row in rows if row[1] is not None}
            indexes[case_id] = {str(row[0]): _as_float(row[2]) for row in rows}
        timeline: list[str] = []
        mismatches = 0
        samples: list[str] = []
        cells = 0
        max_diff = 0.0
        for row in iterator:
            if not row:
                continue
            timestamp = str(row[0])
            timeline.append(timestamp)
            for column_index, case_id in enumerate(case_columns, start=1):
                expected = row[column_index] if column_index < len(row) else ""
                if expected == "":
                    expected = None
                actual = maps.get(case_id, {}).get(timestamp)
                cells += 1
                if expected is None or actual is None:
                    equal = expected is None and actual is None
                else:
                    equal = _num_equal(expected, actual, SOURCE_NUMERIC_REL_TOL, SOURCE_NUMERIC_ABS_TOL)
                    if not equal:
                        ev, av = _as_float(expected), _as_float(actual)
                        if ev is not None and av is not None:
                            max_diff = max(max_diff, abs(ev - av))
                if not equal:
                    mismatches += 1
                    if len(samples) < self.max_mismatches:
                        samples.append(f"{timestamp} {case_id}: csv={_clip(expected, 40)} db={_clip(actual, 40)}")

        # Every case has exactly one synthesized pre-start reference row:
        # timestamp = first_date - (second_date - first_date), equity = initial
        # NAV, performance_index = 100.
        extra_bad: list[str] = []
        extra_count = 0
        timeline_set = set(timeline)
        expected_prestart = None
        if len(timeline) >= 2:
            try:
                first_date = datetime.date.fromisoformat(timeline[0])
                second_date = datetime.date.fromisoformat(timeline[1])
                expected_prestart = (first_date - (second_date - first_date)).isoformat()
            except ValueError:
                expected_prestart = None
        for case_id in case_columns:
            extras = [ts for ts in maps.get(case_id, {}) if ts not in timeline_set]
            extra_count += len(extras)
            if len(extras) != 1:
                extra_bad.append(f"{case_id}: {len(extras)} pre-start rows")
                continue
            prestart = extras[0]
            index = indexes.get(case_id, {}).get(prestart)
            equity = maps.get(case_id, {}).get(prestart)
            if expected_prestart is not None and prestart != expected_prestart:
                extra_bad.append(f"{case_id}: prestart {prestart} != {expected_prestart}")
                continue
            if index is None or not _num_equal(index, 100.0, RECON_REL_TOL, RECON_ABS_TOL):
                extra_bad.append(f"{case_id}: prestart index != 100")
                continue
            if initial is not None and (equity is None or not _num_equal(equity, initial, RECON_REL_TOL, RECON_ABS_TOL)):
                extra_bad.append(f"{case_id}: prestart equity != initial NAV")

        index_problems: list[str] = []
        if initial:
            for case_id in case_columns:
                for ts, equity in maps.get(case_id, {}).items():
                    index = indexes.get(case_id, {}).get(ts)
                    if index is None:
                        continue
                    expected_index = equity / initial * 100.0
                    if not _num_equal(index, expected_index, RECON_REL_TOL, RECON_ABS_TOL):
                        if len(index_problems) < self.max_mismatches:
                            index_problems.append(f"{case_id} {ts}")
                        break
        ok = mismatches == 0 and not missing_cases and not extra_bad and not index_problems
        self.report.add(
            "equity_curves_wide",
            "pass" if ok else "fail",
            {
                "rows": len(timeline),
                "case_columns": len(case_columns),
                "initial_nav": initial,
                "prestart_rows_allowed": len(case_columns),
            },
            {
                "cells": cells,
                "mismatches": mismatches,
                "extra_rows": extra_count,
                "index_ratio_errors": len(index_problems),
                "max_diff": max_diff,
            },
            "every wide equity cell matches canonical long equity_curves; "
            "performance_index = equity/initial_nav*100"
            if ok
            else _clip(
                {
                    "missing_case_columns": missing_cases[: self.max_mismatches],
                    "cell_samples": samples,
                    "bad_prestart": extra_bad[: self.max_mismatches],
                    "index_samples": index_problems[: self.max_mismatches],
                },
                MAX_EVIDENCE_CHARS,
            ),
        )

    # -- metric / annual / comparative parity -----------------------------

    def _source_table_rows(self, table: str) -> tuple[list[str], list[tuple[Any, ...]]]:
        if not _table_exists(self.conn, table):
            return [], []
        cursor = self.conn.execute(f"SELECT * FROM {_quote_ident(table)}")
        names = [description[0] for description in cursor.description]
        rows = cursor.fetchall()
        return names, rows

    def _check_metrics_parity(self) -> None:
        table = "source_performance_summary"
        if not _table_exists(self.conn, "performance_metrics") or not _table_exists(self.conn, table):
            self.report.failed(
                "metrics_parity",
                "performance_metrics vs source_performance_summary",
                "missing table",
                "canonical or source performance table absent",
            )
            return
        names, rows = self._source_table_rows(table)
        index = {name: position for position, name in enumerate(names)}
        canonical = {
            str(row[0]): row
            for row in self.conn.execute("SELECT * FROM performance_metrics")
        }
        canonical_columns = [description[0] for description in self.conn.execute("SELECT * FROM performance_metrics").description]
        mapping = (
            ("total_return", "total_return"),
            ("cagr", "cagr"),
            ("max_drawdown", "max_drawdown"),
            ("sharpe", "sharpe"),
            ("volatility", "volatility"),
            ("calmar", "calmar"),
            ("avg_actual_exposure", "avg_actual_exposure"),
            ("turnover", "annualized_turnover"),
            ("cost_total", "cost_total"),
        )
        mismatches = 0
        samples: list[str] = []
        max_diff = 0.0
        compared = 0
        missing_cases: list[str] = []
        for row in rows:
            case_id = str(row[index["case_id"]])
            db_row = canonical.get(case_id)
            if db_row is None:
                missing_cases.append(case_id)
                continue
            for canonical_name, source_name in mapping:
                if canonical_name not in canonical_columns or source_name not in index:
                    continue
                expected = row[index[source_name]]
                actual = db_row[canonical_columns.index(canonical_name)]
                compared += 1
                if expected in (None, "") or actual is None:
                    equal = expected in (None, "") and actual is None
                else:
                    equal = _num_equal(expected, actual, RECON_REL_TOL, RECON_ABS_TOL)
                if not equal:
                    mismatches += 1
                    ev, av = _as_float(expected), _as_float(actual)
                    if ev is not None and av is not None:
                        max_diff = max(max_diff, abs(ev - av))
                    if len(samples) < self.max_mismatches:
                        samples.append(f"{case_id} {canonical_name}: src={_clip(expected, 40)} db={_clip(actual, 40)}")
        ok = not mismatches and not missing_cases and len(canonical) == len(rows)
        self.report.add(
            "metrics_parity",
            "pass" if ok else "fail",
            {"cases": len(rows), "fields": [pair[0] for pair in mapping]},
            {"cases": len(canonical), "compared_values": compared, "mismatches": mismatches, "max_diff": max_diff},
            "canonical performance metrics match original performance_summary.csv"
            if ok
            else _clip({"missing_cases": missing_cases[: self.max_mismatches], "samples": samples}, MAX_EVIDENCE_CHARS),
        )

    def _check_annual_parity(self) -> None:
        table = "source_annual"
        if not _table_exists(self.conn, table):
            self.report.failed("annual_parity", "source_annual table", "missing", "source_annual table absent")
            return
        names, rows = self._source_table_rows(table)
        index = {name: position for position, name in enumerate(names)}
        if not {"case_id", "year", "start", "end", "return"} <= set(index):
            self.report.failed("annual_parity", "annual columns", _clip(names), "required annual columns missing")
            return
        initial = self._initial_nav()
        mismatches = 0
        samples: list[str] = []
        missing_equity: list[str] = []
        max_diff = 0.0
        coverage: dict[str, int] = {}
        for row in rows:
            case_id = str(row[index["case_id"]])
            year = row[index["year"]]
            start = str(row[index["start"]])
            end = str(row[index["end"]])
            reported = _as_float(row[index["return"]])
            coverage[case_id] = coverage.get(case_id, 0) + 1
            timestamps, values = self._case_equity(case_id)
            if not timestamps:
                missing_equity.append(case_id)
                continue
            end_value = values.get(end)
            if end_value is None:
                mismatches += 1
                if len(samples) < self.max_mismatches:
                    samples.append(f"{case_id} {year}: end {end} missing from equity_curves")
                continue
            position = bisect.bisect_left(timestamps, start)
            if position > 0:
                ref_value = values.get(timestamps[position - 1])
            else:
                ref_value = initial
            if ref_value is None or not ref_value:
                mismatches += 1
                if len(samples) < self.max_mismatches:
                    samples.append(f"{case_id} {year}: no pre-start reference NAV")
                continue
            computed = end_value / ref_value - 1.0
            if reported is None or not _num_equal(computed, reported, RECON_REL_TOL, RECON_ABS_TOL):
                mismatches += 1
                diff = abs(computed - reported) if reported is not None else float("inf")
                max_diff = max(max_diff, diff)
                if len(samples) < self.max_mismatches:
                    samples.append(f"{case_id} {year}: computed={computed:.10g} src={_clip(reported, 30)}")
        expected_cases = None
        if _table_exists(self.conn, "case_catalog"):
            expected_cases = int(self.conn.execute("SELECT COUNT(*) FROM case_catalog").fetchone()[0])
        ok = not mismatches and not missing_equity and (expected_cases is None or len(coverage) == expected_cases)
        self.report.add(
            "annual_parity",
            "pass" if ok else "fail",
            {"rows": len(rows), "cases": expected_cases, "initial_nav": initial},
            {"cases": len(coverage), "mismatches": mismatches, "max_diff": max_diff},
            "annual returns recompute from equity_curves (prior reference NAV; initial NAV for first period)"
            if ok
            else _clip(
                {"missing_equity": missing_equity[: self.max_mismatches], "samples": samples},
                MAX_EVIDENCE_CHARS,
            ),
        )

    def _check_comparative_parity(self) -> None:
        table = "source_comparative"
        if not _table_exists(self.conn, table):
            self.report.failed("comparative_parity", "source_comparative table", "missing", "source_comparative table absent")
            return
        if not _table_exists(self.conn, "performance_metrics"):
            self.report.failed("comparative_parity", "performance_metrics table", "missing", "performance_metrics absent")
            return
        names, rows = self._source_table_rows(table)
        index = {name: position for position, name in enumerate(names)}
        required = {
            "left_case_id",
            "right_case_id",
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
        }
        if not required <= set(index):
            self.report.failed("comparative_parity", "comparative columns", _clip(names), "required comparative columns missing")
            return
        cursor = self.conn.execute("SELECT * FROM performance_metrics")
        columns = [description[0] for description in cursor.description]
        metrics = {str(row[0]): row for row in cursor.fetchall()}
        mismatches = 0
        samples: list[str] = []
        max_diff = 0.0
        missing_cases: set[str] = set()

        def metric_value(case_id: str, name: str) -> float | None:
            row = metrics.get(case_id)
            if row is None or name not in columns:
                return None
            return _as_float(row[columns.index(name)])

        for row in rows:
            left = str(row[index["left_case_id"]])
            right = str(row[index["right_case_id"]])
            if left not in metrics or right not in metrics:
                missing_cases.update(value for value in (left, right) if value not in metrics)
                continue
            checks = (
                ("cagr_left", left, "cagr"),
                ("cagr_right", right, "cagr"),
                ("max_drawdown_left", left, "max_drawdown"),
                ("max_drawdown_right", right, "max_drawdown"),
                ("sharpe_left", left, "sharpe"),
                ("sharpe_right", right, "sharpe"),
                ("avg_exposure_left", left, "avg_actual_exposure"),
                ("avg_exposure_right", right, "avg_actual_exposure"),
            )
            for source_name, case_id, metric_name in checks:
                expected = row[index[source_name]]
                actual = metric_value(case_id, metric_name)
                if expected in (None, "") or actual is None:
                    continue
                if not _num_equal(expected, actual, RECON_REL_TOL, RECON_ABS_TOL):
                    mismatches += 1
                    diff = abs((_as_float(expected) or 0.0) - actual)
                    max_diff = max(max_diff, diff)
                    if len(samples) < self.max_mismatches:
                        samples.append(f"{left}/{right} {source_name}: src={_clip(expected, 30)} metric={_clip(actual, 30)}")
            for diff_name, left_name, right_name in (
                ("cagr_diff", "cagr_left", "cagr_right"),
                ("max_drawdown_diff", "max_drawdown_left", "max_drawdown_right"),
                ("sharpe_diff", "sharpe_left", "sharpe_right"),
                ("avg_exposure_diff", "avg_exposure_left", "avg_exposure_right"),
            ):
                expected = _as_float(row[index[diff_name]])
                left_value = _as_float(row[index[left_name]])
                right_value = _as_float(row[index[right_name]])
                if expected is None or left_value is None or right_value is None:
                    continue
                computed = left_value - right_value
                if not _num_equal(expected, computed, RECON_REL_TOL, RECON_ABS_TOL):
                    mismatches += 1
                    max_diff = max(max_diff, abs(expected - computed))
                    if len(samples) < self.max_mismatches:
                        samples.append(f"{left}/{right} {diff_name}: src={_clip(expected, 30)} computed={computed:.10g}")
        ok = not mismatches and not missing_cases
        self.report.add(
            "comparative_parity",
            "pass" if ok else "fail",
            {"pairs": len(rows), "diff_semantics": "left - right"},
            {"mismatches": mismatches, "missing_cases": len(missing_cases), "max_diff": max_diff},
            "comparative values match canonical metrics and diffs equal left-right"
            if ok
            else _clip({"missing_cases": sorted(missing_cases)[: self.max_mismatches], "samples": samples}, MAX_EVIDENCE_CHARS),
        )

    # -- decisions / fills / positions ------------------------------------

    def _check_decisions_parity(self) -> None:
        if not _table_exists(self.conn, "source_rebalance_targets") or not _table_exists(self.conn, "rebalance_targets"):
            self.report.failed(
                "decisions_parity",
                "rebalance_targets vs source_rebalance_targets",
                "missing table",
                "source or canonical decision table absent",
            )
            return
        source_names, source_rows = self._source_table_rows("source_rebalance_targets")
        index = {name: position for position, name in enumerate(source_names)}
        cursor = self.conn.execute("SELECT * FROM rebalance_targets")
        canonical_columns = [description[0] for description in cursor.description]
        canonical_rows = cursor.fetchall()
        canonical_by_case: dict[str, list[tuple[Any, ...]]] = {}
        for row in canonical_rows:
            canonical_by_case.setdefault(str(row[canonical_columns.index("case_id")]), []).append(row)
        for case_rows in canonical_by_case.values():
            case_rows.sort(key=lambda row: (str(row[canonical_columns.index("timestamp")]), row[canonical_columns.index("decision_id")]))

        numeric_fields = (
            "prior_ref_close",
            "close",
            "sampled_return",
            "previous_target",
            "new_target",
            "pretrade_weight",
            "target_change",
        )
        mismatches = 0
        samples: list[str] = []
        no_fill = 0
        triggers: dict[str, int] = {}
        source_by_case: dict[str, list[tuple[Any, ...]]] = {}
        for row in source_rows:
            source_by_case.setdefault(str(row[index["case_id"]]), []).append(row)
            trigger = str(row[index["trigger_type"]] if "trigger_type" in index else "")
            triggers[trigger] = triggers.get(trigger, 0) + 1
        for case_rows in source_by_case.values():
            case_rows.sort(key=lambda row: str(row[index["timestamp"]]))

        fill_timestamps: dict[str, set[str]] = {}
        if _table_exists(self.conn, "fills"):
            for case_id, timestamp in self.conn.execute("SELECT case_id, timestamp FROM fills"):
                fill_timestamps.setdefault(str(case_id), set()).add(str(timestamp))

        for case_id, rows in source_by_case.items():
            canonical_case = canonical_by_case.get(case_id, [])
            if len(rows) != len(canonical_case):
                mismatches += abs(len(rows) - len(canonical_case))
                if len(samples) < self.max_mismatches:
                    samples.append(f"{case_id}: decisions src={len(rows)} db={len(canonical_case)}")
            for position, row in enumerate(rows):
                timestamp = str(row[index["timestamp"]])
                if timestamp not in fill_timestamps.get(case_id, set()):
                    no_fill += 1
                if position >= len(canonical_case):
                    continue
                db_row = canonical_case[position]
                db_timestamp = str(db_row[canonical_columns.index("timestamp")])
                if db_timestamp != timestamp:
                    mismatches += 1
                    if len(samples) < self.max_mismatches:
                        samples.append(f"{case_id} row {position + 1}: timestamp src={timestamp} db={db_timestamp}")
                    continue
                for name in numeric_fields:
                    if name not in index or name not in canonical_columns:
                        continue
                    expected = row[index[name]]
                    actual = db_row[canonical_columns.index(name)]
                    if expected in (None, ""):
                        if actual is not None:
                            mismatches += 1
                    elif actual is None or not _num_equal(expected, actual, RECON_REL_TOL, RECON_ABS_TOL):
                        mismatches += 1
                        if len(samples) < self.max_mismatches:
                            samples.append(f"{case_id} {timestamp} {name}: src={_clip(expected, 30)} db={_clip(actual, 30)}")
                if "trigger_type" in index and "trigger_type" in canonical_columns:
                    if str(row[index["trigger_type"]]) != str(db_row[canonical_columns.index("trigger_type")]):
                        mismatches += 1
                        if len(samples) < self.max_mismatches:
                            samples.append(f"{case_id} {timestamp}: trigger_type mismatch")

        decision_ids = [row[canonical_columns.index("decision_id")] for row in canonical_rows]
        null_decision_ids = sum(1 for value in decision_ids if value is None)
        per_case_ids: dict[str, set[Any]] = {}
        duplicate_decisions = 0
        for row in canonical_rows:
            case_id = str(row[canonical_columns.index("case_id")])
            value = row[canonical_columns.index("decision_id")]
            seen = per_case_ids.setdefault(case_id, set())
            if value in seen:
                duplicate_decisions += 1
            seen.add(value)
        ok = not mismatches and not null_decision_ids and not duplicate_decisions and len(canonical_rows) == len(source_rows)
        self.report.add(
            "decisions_parity",
            "pass" if ok else "fail",
            {"decisions": len(source_rows), "includes_no_fill": True, "triggers": triggers},
            {
                "canonical_decisions": len(canonical_rows),
                "no_fill_decisions": no_fill,
                "null_decision_ids": null_decision_ids,
                "duplicate_decision_ids": duplicate_decisions,
                "mismatches": mismatches,
            },
            "all decisions including no-fill preserved with target/trigger values"
            if ok
            else _clip(samples + [f"mismatches={mismatches}"], MAX_EVIDENCE_CHARS),
        )

    def _check_fills_parity(self) -> None:
        if not _table_exists(self.conn, "source_fills") or not _table_exists(self.conn, "fills"):
            self.report.failed("fills_parity", "fills vs source_fills", "missing table", "source or canonical fills table absent")
            return
        source_names, source_rows = self._source_table_rows("source_fills")
        index = {name: position for position, name in enumerate(source_names)}
        cursor = self.conn.execute("SELECT * FROM fills")
        canonical_columns = [description[0] for description in cursor.description]
        canonical_rows = cursor.fetchall()
        canonical_by_case: dict[str, list[tuple[Any, ...]]] = {}
        for row in canonical_rows:
            canonical_by_case.setdefault(str(row[canonical_columns.index("case_id")]), []).append(row)
        for rows in canonical_by_case.values():
            rows.sort(key=lambda row: row[canonical_columns.index("fill_id")])
        source_by_case: dict[str, list[tuple[Any, ...]]] = {}
        for row in source_rows:
            source_by_case.setdefault(str(row[index["case_id"]]), []).append(row)

        numeric_fields = ("quantity", "reference_price", "fill_price", "notional", "fee", "slippage", "cost")
        text_fields = ("timestamp", "side")
        mismatches = 0
        samples: list[str] = []
        for case_id, rows in source_by_case.items():
            canonical_case = canonical_by_case.get(case_id, [])
            if len(rows) != len(canonical_case):
                mismatches += abs(len(rows) - len(canonical_case))
                if len(samples) < self.max_mismatches:
                    samples.append(f"{case_id}: fills src={len(rows)} db={len(canonical_case)}")
            for position, row in enumerate(rows):
                if position >= len(canonical_case):
                    continue
                db_row = canonical_case[position]
                for name in text_fields:
                    if name in index and name in canonical_columns:
                        if str(row[index[name]]) != str(db_row[canonical_columns.index(name)]):
                            mismatches += 1
                            if len(samples) < self.max_mismatches:
                                samples.append(f"{case_id} fill {position + 1}: {name} mismatch")
                for name in numeric_fields:
                    if name not in index or name not in canonical_columns:
                        continue
                    expected = row[index[name]]
                    actual = db_row[canonical_columns.index(name)]
                    if expected in (None, ""):
                        if actual is not None:
                            mismatches += 1
                    elif actual is None or not _num_equal(expected, actual, RECON_REL_TOL, RECON_ABS_TOL):
                        mismatches += 1
                        if len(samples) < self.max_mismatches:
                            samples.append(f"{case_id} fill {position + 1} {name}: src={_clip(expected, 30)} db={_clip(actual, 30)}")
        fill_ids = [row[canonical_columns.index("fill_id")] for row in canonical_rows]
        ok = not mismatches and len(canonical_rows) == len(source_rows) and all(value is not None for value in fill_ids)
        self.report.add(
            "fills_parity",
            "pass" if ok else "fail",
            {"fills": len(source_rows)},
            {"canonical_fills": len(canonical_rows), "mismatches": mismatches},
            "all fills preserved in original sequence with source values"
            if ok
            else _clip(samples + [f"mismatches={mismatches}"], MAX_EVIDENCE_CHARS),
        )

    def _check_position_weights_parity(self) -> None:
        if not _table_exists(self.conn, "source_position_weights") or not _table_exists(self.conn, "position_weights"):
            self.report.failed(
                "position_weights_parity",
                "position_weights/holdings vs source",
                "missing table",
                "source or canonical position table absent",
            )
            return
        if not _table_exists(self.conn, "holdings"):
            self.report.failed("position_weights_parity", "holdings table", "missing", "holdings table absent")
            return

        source_names = _table_column_names(self.conn, "source_position_weights")
        index = {name: position for position, name in enumerate(source_names)}
        cursor = self.conn.execute("SELECT * FROM position_weights LIMIT 0")
        position_columns = [description[0] for description in cursor.description]
        cursor = self.conn.execute("SELECT * FROM holdings LIMIT 0")
        holding_columns = [description[0] for description in cursor.description]
        case_ids = [
            str(row[0])
            for row in self.conn.execute(
                "SELECT case_id FROM source_position_weights "
                "GROUP BY case_id ORDER BY MIN(rowid)"
            )
        ]

        mismatches = 0
        samples: list[str] = []
        nav_errors = 0
        max_nav_error = 0.0
        weight_errors = 0
        total_source = 0
        total_positions = 0
        total_holdings = 0
        for case_id in case_ids:
            source_cursor = self.conn.execute(
                "SELECT * FROM source_position_weights WHERE case_id = ? ORDER BY rowid",
                (case_id,),
            )
            positions = self.conn.execute(
                "SELECT * FROM position_weights WHERE case_id = ? ORDER BY timestamp",
                (case_id,),
            ).fetchall()
            holdings = self.conn.execute(
                "SELECT * FROM holdings WHERE case_id = ? ORDER BY timestamp, asset_id",
                (case_id,),
            ).fetchall()
            total_positions += len(positions)
            total_holdings += len(holdings)
            source_count = 0
            for position, row in enumerate(source_cursor):
                source_count += 1
                if position >= len(positions) or position >= len(holdings):
                    continue
                timestamp = str(row[index["timestamp"]])
                db_position = positions[position]
                db_holding = holdings[position]
                position_timestamp = str(db_position[position_columns.index("timestamp")])
                holding_timestamp = str(db_holding[holding_columns.index("timestamp")])
                if position_timestamp != timestamp or holding_timestamp != timestamp:
                    mismatches += 1
                    if len(samples) < self.max_mismatches:
                        samples.append(f"{case_id} row {position + 1}: timestamp mismatch")
                    continue
                for name in ("target_weight", "actual_weight", "cash", "equity"):
                    if name not in index or name not in position_columns:
                        continue
                    expected = row[index[name]]
                    actual = db_position[position_columns.index(name)]
                    if expected in (None, ""):
                        if actual is not None:
                            mismatches += 1
                    elif actual is None or not _num_equal(expected, actual, RECON_REL_TOL, RECON_ABS_TOL):
                        mismatches += 1
                        if len(samples) < self.max_mismatches:
                            samples.append(f"{case_id} {timestamp} {name}: src={_clip(expected, 30)} db={_clip(actual, 30)}")
                quantity = _as_float(row[index["quantity"]]) if "quantity" in index else None
                price = _as_float(row[index["price"]]) if "price" in index else None
                equity = _as_float(row[index["equity"]]) if "equity" in index else None
                cash = _as_float(row[index["cash"]]) if "cash" in index else None
                db_quantity = _as_float(db_holding[holding_columns.index("quantity")])
                db_value = _as_float(db_holding[holding_columns.index("market_value")])
                if quantity is not None and db_quantity is not None and not _num_equal(quantity, db_quantity, RECON_REL_TOL, RECON_ABS_TOL):
                    mismatches += 1
                    if len(samples) < self.max_mismatches:
                        samples.append(f"{case_id} {timestamp} quantity: src={_clip(quantity, 30)} db={_clip(db_quantity, 30)}")
                if quantity is not None and price is not None and db_value is not None:
                    computed = quantity * price
                    if not _num_equal(computed, db_value, RECON_REL_TOL, RECON_ABS_TOL):
                        mismatches += 1
                        if len(samples) < self.max_mismatches:
                            samples.append(f"{case_id} {timestamp} market_value: computed={computed:.8g} db={db_value:.8g}")
                if equity is not None and cash is not None and db_value is not None:
                    error = abs(equity - (cash + db_value))
                    if error > max(RECON_ABS_TOL, abs(equity) * RECON_REL_TOL):
                        nav_errors += 1
                        max_nav_error = max(max_nav_error, error)
                        if len(samples) < self.max_mismatches:
                            samples.append(f"{case_id} {timestamp} NAV: equity-cash-holdings={error:.6g}")
                actual_weight = _as_float(row[index["actual_weight"]]) if "actual_weight" in index else None
                if actual_weight is not None and db_value is not None and equity:
                    computed_weight = db_value / equity
                    if not _num_equal(actual_weight, computed_weight, RECON_REL_TOL, 1e-9):
                        weight_errors += 1
            source_cursor.close()
            total_source += source_count
            if source_count != len(positions) or source_count != len(holdings):
                mismatches += abs(source_count - len(positions)) + abs(source_count - len(holdings))
                if len(samples) < self.max_mismatches:
                    samples.append(
                        f"{case_id}: rows src={source_count} positions={len(positions)} holdings={len(holdings)}"
                    )
        ok = not mismatches and not nav_errors and not weight_errors
        self.report.add(
            "position_weights_parity",
            "pass" if ok else "fail",
            {"rows": total_source, "equity = cash + holdings": True},
            {
                "canonical_positions": total_positions,
                "canonical_holdings": total_holdings,
                "mismatches": mismatches,
                "nav_errors": nav_errors,
                "max_nav_error": max_nav_error,
                "weight_errors": weight_errors,
            },
            "every position row, holding quantity/value and NAV identity reconciled"
            if ok
            else _clip(samples, MAX_EVIDENCE_CHARS),
        )

    # -- reconciliations ---------------------------------------------------

    def _check_nav_reconciliation(self) -> None:
        if not _table_exists(self.conn, "equity_curves") or not _table_exists(self.conn, "position_weights"):
            self.report.failed("nav_reconciliation", "equity_curves/position_weights", "missing", "canonical equity/position tables absent")
            return
        mismatch = self.conn.execute(
            "SELECT COUNT(*) FROM equity_curves e JOIN position_weights p "
            "ON e.case_id = p.case_id AND e.timestamp = p.timestamp "
            "WHERE ABS(e.equity - p.equity) > MAX(?, ABS(e.equity) * ?)",
            (RECON_ABS_TOL, RECON_REL_TOL),
        ).fetchone()[0]
        only_equity = self.conn.execute(
            "SELECT COUNT(*) FROM equity_curves e WHERE NOT EXISTS ("
            "SELECT 1 FROM position_weights p WHERE p.case_id=e.case_id AND p.timestamp=e.timestamp)"
        ).fetchone()[0]
        only_positions = self.conn.execute(
            "SELECT COUNT(*) FROM position_weights p WHERE NOT EXISTS ("
            "SELECT 1 FROM equity_curves e WHERE e.case_id=p.case_id AND e.timestamp=p.timestamp)"
        ).fetchone()[0]
        # Pre-start reference rows are intentionally equity-only (one per case).
        case_count = int(self.conn.execute("SELECT COUNT(*) FROM case_catalog").fetchone()[0]) if _table_exists(self.conn, "case_catalog") else 0
        unexpected_only_equity = max(0, only_equity - case_count)
        ok = mismatch == 0 and unexpected_only_equity == 0 and only_positions == 0
        self.report.add(
            "nav_reconciliation",
            "pass" if ok else "fail",
            "equity_curves.equity == position_weights.equity at each timestamp",
            {
                "value_mismatches": mismatch,
                "equity_only": only_equity,
                "prestart_allowed": case_count,
                "position_only": only_positions,
            },
            "NAV series match between canonical tables"
            if ok
            else "equity/position series disagree; see counts (pre-start rows allowed per case)",
        )

        # Cash + holdings is validated in _check_position_weights_parity; here
        # check holdings prices against input_prices independently.
        if _table_exists(self.conn, "holdings") and _table_exists(self.conn, "input_prices"):
            value_mismatch = self.conn.execute(
                "SELECT COUNT(*) FROM holdings h JOIN input_prices i "
                "ON h.asset_id = i.asset_id AND h.timestamp = i.timestamp "
                "WHERE h.market_value IS NOT NULL AND i.close IS NOT NULL AND "
                "ABS(h.market_value - h.quantity * i.close) > MAX(?, ABS(h.market_value) * ?)",
                (RECON_ABS_TOL, RECON_REL_TOL),
            ).fetchone()[0]
            missing_price = self.conn.execute(
                "SELECT COUNT(*) FROM holdings h WHERE NOT EXISTS ("
                "SELECT 1 FROM input_prices i WHERE i.asset_id=h.asset_id AND i.timestamp=h.timestamp)"
            ).fetchone()[0]
            ok2 = value_mismatch == 0 and missing_price == 0
            self.report.add(
                "holdings_pricing",
                "pass" if ok2 else "fail",
                "holdings.market_value == quantity * input_prices.close",
                {"value_mismatches": value_mismatch, "missing_prices": missing_price},
                "holdings marked at canonical input close"
                if ok2
                else "holding valuations do not reconcile to input_prices",
            )

    def _check_cost_reconciliation(self) -> None:
        if not _table_exists(self.conn, "fills"):
            self.report.failed("cost_reconciliation", "fills table", "missing", "fills table absent")
            return
        identity_errors = self.conn.execute(
            "SELECT COUNT(*) FROM fills WHERE "
            "cost IS NULL OR fee IS NULL OR slippage IS NULL OR notional IS NULL OR "
            "ABS(cost - (fee + slippage)) > MAX(?, ABS(cost) * ?) OR "
            "ABS(notional - ABS(quantity * fill_price)) > MAX(?, ABS(notional) * ?)",
            (RECON_ABS_TOL, RECON_REL_TOL, RECON_ABS_TOL, RECON_REL_TOL),
        ).fetchone()[0]
        sum_mismatch = 0
        max_diff = 0.0
        samples: list[str] = []
        if _table_exists(self.conn, "performance_metrics"):
            rows = self.conn.execute(
                "SELECT p.case_id, p.cost_total, COALESCE(SUM(f.cost), 0) "
                "FROM performance_metrics p LEFT JOIN fills f ON f.case_id = p.case_id "
                "GROUP BY p.case_id"
            ).fetchall()
            for case_id, reported, computed in rows:
                if reported is None:
                    sum_mismatch += 1
                    if len(samples) < self.max_mismatches:
                        samples.append(f"{case_id}: cost_total NULL")
                    continue
                difference = abs(float(reported) - float(computed))
                if difference > max(RECON_ABS_TOL, abs(float(reported)) * RECON_REL_TOL):
                    sum_mismatch += 1
                    max_diff = max(max_diff, difference)
                    if len(samples) < self.max_mismatches:
                        samples.append(f"{case_id}: reported={reported:.8g} sum={float(computed):.8g}")
        negative_cost = self.conn.execute("SELECT COUNT(*) FROM fills WHERE cost < 0").fetchone()[0]
        ok = identity_errors == 0 and sum_mismatch == 0 and negative_cost == 0
        self.report.add(
            "cost_reconciliation",
            "pass" if ok else "fail",
            "cost = fee + slippage per fill; performance_metrics.cost_total = SUM(fills.cost)",
            {
                "fills_identity_errors": identity_errors,
                "cost_total_mismatches": sum_mismatch,
                "negative_costs": negative_cost,
                "max_diff": max_diff,
            },
            "per-fill cost identities and per-case cost totals reconcile"
            if ok
            else _clip(samples + [f"fill_identity_errors={identity_errors}"], MAX_EVIDENCE_CHARS),
        )

    def _check_indexes(self) -> None:
        missing: dict[str, str] = {}
        for table, required_columns in REQUIRED_INDEXES.items():
            if not _table_exists(self.conn, table):
                missing[table] = "table missing"
                continue
            usable = False
            for row in self.conn.execute(f"PRAGMA index_list({_quote_ident(table)})"):
                index_name = row[1]
                columns = [info[2] for info in self.conn.execute(f"PRAGMA index_info({_quote_ident(index_name)})")]
                if columns[: len(required_columns)] == list(required_columns):
                    usable = True
                    break
            if not usable:
                missing[table] = "no index with leading " + ", ".join(required_columns)
        ok = not missing
        self.report.add(
            "query_indexes",
            "pass" if ok else "fail",
            {table: list(columns) for table, columns in REQUIRED_INDEXES.items()},
            missing,
            "case/timestamp lookup indexes present" if ok else "missing indexes for contract query patterns",
        )


__all__ = [
    "CANONICAL_SCHEMA",
    "CONTRACT_VERSION",
    "LOGICAL_KEYS",
    "validate_archive",
]
