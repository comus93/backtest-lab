"""Independent optimized FULL SQLite v1 archive.

The builder reads a completed canonical archive (a ``research.sqlite`` produced
by :mod:`backtest_lab.full_archive.migrate`) strictly read-only and emits a new
SQLite v1 database that keeps the same logical schema while removing physical
duplication:

* no ``source_<stem>`` copies of the immutable source CSVs; instead a small
  ``source_files`` registry records the original 0005 locator, exact byte size
  and SHA-256 of every source file, all re-verified before and during a build;
* ``holdings`` is a view derived from ``position_weights`` for cases whose
  single-asset holdings are provably reconstructible, with a physical
  ``holdings_multi_asset`` fallback for everything else;
* ``equity_curves`` is a view composed of the exact pre-start anchor rows plus
  either a NAV-derived index (cases with no external cash flow) or the stored
  flow-adjusted index (cases with external cash flow).  NAV is never assumed to
  equal performance when flows exist: such a case is rejected unless its stored
  index is consistent with the equity path adjusted for the recorded flow.

Safety properties mirror the canonical builder:

* the source database and source run directory are never written to;
* an existing destination database is never overwritten;
* the database is written to an isolated temporary file, validated against
  every original canonical row, and only then atomically renamed into place;
* every check is bounded (no raw rows or files are echoed into metadata).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

CONTRACT_VERSION = "1.1"
SCHEMA_VERSION = 1
PROFILE = "FULL"
BUILDER = "backtest_lab.full_archive.optimized"
BUILDER_VERSION = 1
DEFAULT_RUN_ID = "20261129-0007"
SOURCE_RUN_ID = "20261129-0005"
SOURCE_ARCHIVE_RUN_ID = "20261129-0006"

CHUNK_ROWS = 2000
MAX_MISMATCHES = 1000
MAX_SAMPLES = 5
FLOW_INDEX_REL_TOL = 1e-9
FLOW_INDEX_ABS_TOL = 1e-9

#: Canonical tables copied row-for-row from the source archive.
_COPY_TABLES: tuple[str, ...] = (
    "assets",
    "case_catalog",
    "input_prices",
    "position_weights",
    "rebalance_targets",
    "fills",
    "performance_metrics",
)

#: Housekeeping tables whose DDL is copied but whose rows are rebuilt.
_INFRA_TABLES: tuple[str, ...] = ("run_metadata", "verification")

#: Logical v1 tables that become views in the optimized archive.
_VIEW_TABLES: tuple[str, ...] = ("holdings", "equity_curves")

_LOGICAL_TABLES: tuple[str, ...] = (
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

_KEY_COLUMNS: dict[str, tuple[str, ...]] = {
    "assets": ("asset_id",),
    "case_catalog": ("case_id",),
    "input_prices": ("asset_id", "timestamp"),
    "position_weights": ("case_id", "timestamp"),
    "rebalance_targets": ("case_id", "decision_id"),
    "fills": ("case_id", "fill_id"),
    "performance_metrics": ("case_id",),
    "equity_curves": ("case_id", "timestamp"),
    "holdings": ("case_id", "timestamp", "asset_id"),
}

#: Metadata keys replaced rather than copied verbatim from the source archive.
_REWRITTEN_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "run_id",
        "fingerprint",
        "builder",
        "builder_version",
        "counts_json",
        "source_files_json",
        "source_tables_json",
        "lineage_json",
        "optimized_json",
    }
)

_EXPECTED_INDEXES: frozenset[str] = frozenset(
    {
        "idx_input_prices_timestamp",
        "idx_case_catalog_asset",
        "idx_case_catalog_benchmark",
        "idx_position_weights_timestamp",
        "idx_rebalance_targets_timestamp",
        "idx_fills_timestamp",
        "idx_fills_asset",
        "idx_holdings_multi_asset_asset",
        "idx_holdings_multi_asset_timestamp",
        "idx_holdings_single_asset_asset",
        "idx_equity_flow_index_timestamp",
    }
)

_EXTENSION_DDL: tuple[str, ...] = (
    """
    CREATE TABLE holdings_single_asset (
        case_id TEXT PRIMARY KEY NOT NULL REFERENCES case_catalog(case_id),
        asset_id TEXT NOT NULL REFERENCES assets(asset_id)
    )
    """,
    """
    CREATE TABLE holdings_multi_asset (
        case_id TEXT NOT NULL REFERENCES case_catalog(case_id),
        timestamp TEXT NOT NULL,
        asset_id TEXT NOT NULL REFERENCES assets(asset_id),
        quantity REAL,
        market_value REAL,
        actual_weight REAL,
        target_weight REAL,
        price REAL,
        PRIMARY KEY (case_id, timestamp, asset_id)
    )
    """,
    """
    CREATE TABLE equity_prestart (
        case_id TEXT PRIMARY KEY NOT NULL REFERENCES case_catalog(case_id),
        timestamp TEXT NOT NULL,
        equity REAL NOT NULL,
        performance_index REAL NOT NULL,
        external_flow REAL
    )
    """,
    """
    CREATE TABLE equity_flow_index (
        case_id TEXT NOT NULL REFERENCES case_catalog(case_id),
        timestamp TEXT NOT NULL,
        equity REAL NOT NULL,
        performance_index REAL NOT NULL,
        external_flow REAL,
        PRIMARY KEY (case_id, timestamp)
    )
    """,
    """
    CREATE TABLE source_files (
        relative_path TEXT PRIMARY KEY NOT NULL,
        role TEXT NOT NULL,
        format TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        bytes INTEGER NOT NULL,
        rows INTEGER,
        columns INTEGER,
        header_json TEXT,
        locator TEXT NOT NULL,
        present INTEGER NOT NULL
    )
    """,
)

_INDEX_DDL: tuple[str, ...] = (
    "CREATE INDEX idx_input_prices_timestamp ON input_prices(timestamp)",
    "CREATE INDEX idx_case_catalog_asset ON case_catalog(asset_id)",
    "CREATE INDEX idx_case_catalog_benchmark ON case_catalog(benchmark_case_id)",
    "CREATE INDEX idx_position_weights_timestamp ON position_weights(timestamp)",
    "CREATE INDEX idx_rebalance_targets_timestamp ON rebalance_targets(timestamp)",
    "CREATE INDEX idx_fills_timestamp ON fills(timestamp)",
    "CREATE INDEX idx_fills_asset ON fills(asset_id)",
    "CREATE INDEX idx_holdings_multi_asset_asset ON holdings_multi_asset(asset_id)",
    "CREATE INDEX idx_holdings_multi_asset_timestamp ON holdings_multi_asset(timestamp)",
    "CREATE INDEX idx_holdings_single_asset_asset ON holdings_single_asset(asset_id)",
    "CREATE INDEX idx_equity_flow_index_timestamp ON equity_flow_index(timestamp)",
)

_VIEW_DDL: tuple[str, ...] = (
    """
    CREATE VIEW holdings AS
    SELECT p.case_id AS case_id,
           p.timestamp AS timestamp,
           s.asset_id AS asset_id,
           p.quantity AS quantity,
           p.quantity * p.price AS market_value,
           p.actual_weight AS actual_weight,
           p.target_weight AS target_weight,
           p.price AS price
    FROM position_weights AS p
    JOIN holdings_single_asset AS s ON s.case_id = p.case_id
    UNION ALL
    SELECT case_id, timestamp, asset_id, quantity, market_value,
           actual_weight, target_weight, price
    FROM holdings_multi_asset
    """,
    """
    CREATE VIEW equity_curves AS
    SELECT case_id, timestamp, equity, performance_index, external_flow
    FROM equity_prestart
    UNION ALL
    SELECT p.case_id AS case_id,
           p.timestamp AS timestamp,
           p.equity AS equity,
           a.performance_index * p.equity / a.equity AS performance_index,
           NULL AS external_flow
    FROM position_weights AS p
    JOIN equity_prestart AS a ON a.case_id = p.case_id
    WHERE NOT EXISTS (
        SELECT 1 FROM equity_flow_index AS f WHERE f.case_id = p.case_id
    )
    UNION ALL
    SELECT case_id, timestamp, equity, performance_index, external_flow
    FROM equity_flow_index
    """,
)


class OptimizedArchiveError(RuntimeError):
    """The optimized archive could not be produced or validated."""

    def __init__(self, message: str, report: Mapping[str, Any] | None = None):
        super().__init__(message)
        self.report: Mapping[str, Any] | None = report


class OptimizedArchiveConflictError(OptimizedArchiveError):
    """The destination exists or a precondition forbids the conversion."""


@dataclass
class _LayoutPlan:
    cases: list[str]
    single_asset: list[tuple[str, str]]
    multi_asset: list[str]
    prestart_rows: list[tuple[Any, ...]]
    prestart_by_case: dict[str, tuple[Any, ...]]
    flow_cases: list[str]
    no_flow_cases: list[str]
    flow_rows: list[tuple[Any, ...]]
    position_counts: dict[str, int]


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _lap(start: float) -> float:
    return round(time.perf_counter() - start, 6)


def _sha256_file(path: Path, chunk_size: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _scalar(conn: sqlite3.Connection, sql: str, params: Sequence[Any] = ()) -> Any:
    row = conn.execute(sql, params).fetchone()
    return None if row is None else row[0]


def _count(conn: sqlite3.Connection, name: str) -> int:
    return int(_scalar(conn, f"SELECT COUNT(*) FROM {_quote(name)}") or 0)


def _object_type(conn: sqlite3.Connection, name: str) -> str | None:
    row = conn.execute(
        "SELECT type FROM sqlite_master WHERE name = ?", (name,)
    ).fetchone()
    return None if row is None else str(row[0])


def _close_enough(left: Any, right: Any) -> bool:
    if left is None or right is None:
        return left is None and right is None
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return math.isclose(
            float(left),
            float(right),
            rel_tol=FLOW_INDEX_REL_TOL,
            abs_tol=FLOW_INDEX_ABS_TOL,
        )
    return left == right


def _bounded(value: Any, text_limit: int = 300, items_limit: int = MAX_SAMPLES) -> Any:
    if isinstance(value, str):
        return value if len(value) <= text_limit else value[:text_limit] + "..."
    if isinstance(value, (list, tuple)):
        items = [_bounded(item, text_limit, items_limit) for item in value[:items_limit]]
        if len(value) > items_limit:
            items.append(f"... ({len(value) - items_limit} more)")
        return items
    if isinstance(value, Mapping):
        items = list(value.items())[:items_limit]
        result = {str(key): _bounded(item, text_limit, items_limit) for key, item in items}
        if len(value) > items_limit:
            result["..."] = f"{len(value) - items_limit} more keys"
        return result
    return value


def _check(
    check_id: str,
    ok: bool,
    expected: Any,
    actual: Any,
    evidence: str,
) -> dict[str, Any]:
    return {
        "check_id": check_id,
        "status": "pass" if ok else "fail",
        "expected": _bounded(expected),
        "actual": _bounded(actual),
        "evidence": evidence,
    }


# ---------------------------------------------------------------------------
# Connections and source identity
# ---------------------------------------------------------------------------


def _connect_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    conn.execute("PRAGMA query_only = ON")
    return conn


def _connect_build(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode = OFF")
    conn.execute("PRAGMA synchronous = OFF")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA defer_foreign_keys = ON")
    conn.execute("PRAGMA temp_store = MEMORY")
    return conn


def _ensure_dbstat(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("SELECT COUNT(*) FROM dbstat").fetchone()
    except sqlite3.OperationalError as exc:  # pragma: no cover - build dependent
        raise OptimizedArchiveError(
            "this SQLite build lacks the dbstat virtual table required for size accounting"
        ) from exc


def _read_run_metadata(conn: sqlite3.Connection) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value_json in conn.execute("SELECT key, value_json FROM run_metadata"):
        try:
            result[str(key)] = json.loads(value_json)
        except (TypeError, ValueError) as exc:
            raise OptimizedArchiveError(
                f"run_metadata value for {key!r} is not valid JSON"
            ) from exc
    return result


def _require_source_metadata(meta: Mapping[str, Any]) -> None:
    if int(meta.get("schema_version") or 0) != SCHEMA_VERSION:
        raise OptimizedArchiveError(
            f"source archive schema_version is not {SCHEMA_VERSION}"
        )
    if str(meta.get("profile") or "") != PROFILE:
        raise OptimizedArchiveError("source archive profile is not FULL")
    if str(meta.get("contract_version") or "") != CONTRACT_VERSION:
        raise OptimizedArchiveError(
            f"source archive contract_version is not {CONTRACT_VERSION}"
        )
    for key in (
        "initial_nav",
        "run_id",
        "source_run_id",
        "source_files_json",
        "counts_json",
        "lineage_json",
    ):
        if key not in meta:
            raise OptimizedArchiveError(f"source run_metadata is missing {key!r}")


def _source_entries(meta: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    raw = meta.get("source_files_json")
    if not isinstance(raw, Mapping) or not raw:
        raise OptimizedArchiveError("source archive has no source_files_json entries")
    entries: dict[str, dict[str, Any]] = {}
    for relative, item in sorted(raw.items()):
        if not isinstance(item, Mapping):
            raise OptimizedArchiveError(f"source file entry {relative!r} is not an object")
        digest = str(item.get("sha256") or "")
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise OptimizedArchiveError(f"source file entry {relative!r} has no sha256")
        try:
            size = int(item.get("bytes"))
        except (TypeError, ValueError) as exc:
            raise OptimizedArchiveError(
                f"source file entry {relative!r} has no byte size"
            ) from exc
        entries[str(relative)] = dict(item)
    return entries


def _resolve_source_path(root: Path, relative: str) -> Path:
    candidate = (root / relative).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise OptimizedArchiveError(
            f"source file path escapes the source run directory: {relative!r}"
        ) from exc
    return candidate


def _verify_source_files(
    root: Path, entries: Mapping[str, Mapping[str, Any]]
) -> dict[str, dict[str, Any]]:
    verified: dict[str, dict[str, Any]] = {}
    for relative, item in sorted(entries.items()):
        path = _resolve_source_path(root, relative)
        if not path.is_file():
            raise OptimizedArchiveError(f"immutable source file is missing: {relative}")
        actual_bytes = path.stat().st_size
        expected_bytes = int(item["bytes"])
        if actual_bytes != expected_bytes:
            raise OptimizedArchiveError(
                f"immutable source file size changed: {relative} "
                f"(expected {expected_bytes}, found {actual_bytes})"
            )
        actual_sha = _sha256_file(path)
        expected_sha = str(item["sha256"])
        if actual_sha != expected_sha:
            raise OptimizedArchiveError(
                f"immutable source file hash changed: {relative}"
            )
        verified[relative] = {
            "relative_path": relative,
            "role": str(item.get("role") or "raw_csv"),
            "format": str(item.get("format") or "csv"),
            "sha256": actual_sha,
            "bytes": actual_bytes,
            "rows": None if item.get("rows") is None else int(item["rows"]),
            "columns": None if item.get("columns") is None else int(item["columns"]),
            "header": item.get("header"),
            "locator": str(path),
            "present": 1,
        }
    return verified


# ---------------------------------------------------------------------------
# Layout planning
# ---------------------------------------------------------------------------


def _plan_layout(conn: sqlite3.Connection) -> _LayoutPlan:
    cases = [
        str(row[0])
        for row in conn.execute("SELECT case_id FROM case_catalog ORDER BY case_id")
    ]
    if not cases:
        raise OptimizedArchiveError("source archive has no cases")
    if len(set(cases)) != len(cases):
        raise OptimizedArchiveError("source case_catalog contains duplicate case_ids")
    catalog_assets = {
        str(row[0]): (None if row[1] is None else str(row[1]))
        for row in conn.execute("SELECT case_id, asset_id FROM case_catalog")
    }

    single_asset: list[tuple[str, str]] = []
    multi_asset: list[str] = []
    for case_id in cases:
        row = conn.execute(
            "SELECT COUNT(*), COUNT(DISTINCT asset_id), MIN(asset_id), MAX(asset_id) "
            "FROM holdings WHERE case_id = ?",
            (case_id,),
        ).fetchone()
        n_rows = int(row[0] or 0)
        n_assets = int(row[1] or 0)
        low, high = row[2], row[3]
        n_positions = int(
            _scalar(
                conn,
                "SELECT COUNT(*) FROM position_weights WHERE case_id = ?",
                (case_id,),
            )
            or 0
        )
        catalog_asset = catalog_assets.get(case_id)
        derivable = (
            n_rows > 0
            and n_rows == n_positions
            and n_assets == 1
            and low is not None
            and low == high
            and catalog_asset is not None
            and str(low) == catalog_asset
        )
        if derivable:
            missing = int(
                _scalar(
                    conn,
                    "SELECT COUNT(*) FROM ("
                    " SELECT timestamp FROM position_weights WHERE case_id = ?1"
                    " EXCEPT SELECT timestamp FROM holdings WHERE case_id = ?1)",
                    (case_id,),
                )
                or 0
            )
            extra = int(
                _scalar(
                    conn,
                    "SELECT COUNT(*) FROM ("
                    " SELECT timestamp FROM holdings WHERE case_id = ?1"
                    " EXCEPT SELECT timestamp FROM position_weights WHERE case_id = ?1)",
                    (case_id,),
                )
                or 0
            )
            mismatched = int(
                _scalar(
                    conn,
                    "SELECT COUNT(*) FROM holdings AS h "
                    "JOIN position_weights AS p "
                    "  ON p.case_id = h.case_id AND p.timestamp = h.timestamp "
                    "WHERE h.case_id = ? AND ("
                    " h.market_value IS NOT (p.quantity * p.price)"
                    " OR h.target_weight IS NOT p.target_weight"
                    " OR h.actual_weight IS NOT p.actual_weight"
                    " OR h.price IS NOT p.price"
                    " OR h.quantity IS NOT p.quantity)",
                    (case_id,),
                )
                or 0
            )
            derivable = missing == 0 and extra == 0 and mismatched == 0
        if derivable:
            single_asset.append((case_id, str(catalog_asset)))
        else:
            multi_asset.append(case_id)

    non_position = conn.execute(
        "SELECT case_id, timestamp, equity, performance_index, external_flow "
        "FROM equity_curves AS e "
        "WHERE NOT EXISTS ("
        "  SELECT 1 FROM position_weights AS p "
        "  WHERE p.case_id = e.case_id AND p.timestamp = e.timestamp"
        ") ORDER BY case_id, timestamp"
    ).fetchall()
    prestart_by_case: dict[str, tuple[Any, ...]] = {}
    duplicate_prestart: list[str] = []
    for row in non_position:
        case_id = str(row[0])
        if case_id in prestart_by_case:
            duplicate_prestart.append(case_id)
        prestart_by_case[case_id] = tuple(row)
    if duplicate_prestart:
        raise OptimizedArchiveError(
            "source equity_curves has more than one non-position row for cases: "
            + ", ".join(duplicate_prestart[:5])
        )
    missing_prestart = [case for case in cases if case not in prestart_by_case]
    if missing_prestart:
        raise OptimizedArchiveError(
            "source equity_curves has no pre-start reference for cases: "
            + ", ".join(missing_prestart[:5])
        )

    for case_id in cases:
        anchor = prestart_by_case[case_id]
        first_position = _scalar(
            conn,
            "SELECT MIN(timestamp) FROM position_weights WHERE case_id = ?",
            (case_id,),
        )
        if first_position is not None and not str(anchor[1]) < str(first_position):
            raise OptimizedArchiveError(
                f"case {case_id}: pre-start reference is not before the first position"
            )
        if anchor[2] is None or anchor[3] is None:
            raise OptimizedArchiveError(
                f"case {case_id}: pre-start reference has no equity/performance_index"
            )
        missing_daily = int(
            _scalar(
                conn,
                "SELECT COUNT(*) FROM position_weights AS p "
                "WHERE p.case_id = ? AND NOT EXISTS ("
                "  SELECT 1 FROM equity_curves AS e "
                "  WHERE e.case_id = p.case_id AND e.timestamp = p.timestamp)",
                (case_id,),
            )
            or 0
        )
        if missing_daily:
            raise OptimizedArchiveError(
                f"case {case_id}: {missing_daily} position rows have no equity_curves row"
            )

    flow_cases = [
        str(row[0])
        for row in conn.execute(
            "SELECT DISTINCT case_id FROM equity_curves "
            "WHERE external_flow IS NOT NULL ORDER BY case_id"
        )
    ]
    unknown_flow = sorted(set(flow_cases) - set(cases))
    if unknown_flow:
        raise OptimizedArchiveError(
            "equity_curves references unknown flow cases: " + ", ".join(unknown_flow[:5])
        )
    flow_set = set(flow_cases)
    no_flow_cases = [case for case in cases if case not in flow_set]

    for case_id in no_flow_cases:
        anchor = prestart_by_case[case_id]
        mismatched = int(
            _scalar(
                conn,
                "SELECT COUNT(*) FROM equity_curves AS e "
                "JOIN position_weights AS p "
                "  ON p.case_id = e.case_id AND p.timestamp = e.timestamp "
                "WHERE e.case_id = ? AND ("
                " e.equity IS NOT p.equity"
                " OR e.performance_index IS NOT (? * p.equity / ?)"
                " OR e.external_flow IS NOT NULL)",
                (case_id, anchor[3], anchor[2]),
            )
            or 0
        )
        if mismatched:
            raise OptimizedArchiveError(
                f"case {case_id}: {mismatched} equity rows are not a pure "
                "NAV-derived index without flows; cannot compact safely"
            )

    flow_rows: list[tuple[Any, ...]] = []
    for case_id in flow_cases:
        anchor = prestart_by_case[case_id]
        rows = conn.execute(
            "SELECT timestamp, equity, performance_index, external_flow "
            "FROM equity_curves WHERE case_id = ? ORDER BY timestamp",
            (case_id,),
        ).fetchall()
        n_positions = int(
            _scalar(
                conn,
                "SELECT COUNT(*) FROM position_weights WHERE case_id = ?",
                (case_id,),
            )
            or 0
        )
        if not rows or str(rows[0][0]) != str(anchor[1]):
            raise OptimizedArchiveError(
                f"case {case_id}: flow case equity series does not start at the pre-start row"
            )
        if len(rows) != n_positions + 1:
            raise OptimizedArchiveError(
                f"case {case_id}: flow case equity rows ({len(rows)}) do not match "
                f"positions ({n_positions}) plus one pre-start row"
            )
        joined_rows = int(
            _scalar(
                conn,
                "SELECT COUNT(*) FROM equity_curves AS e "
                "JOIN position_weights AS p "
                "  ON p.case_id = e.case_id AND p.timestamp = e.timestamp "
                "WHERE e.case_id = ?",
                (case_id,),
            )
            or 0
        )
        if joined_rows != n_positions:
            raise OptimizedArchiveError(
                f"case {case_id}: flow case equity timestamps do not align with positions"
            )
        mismatched_equity = int(
            _scalar(
                conn,
                "SELECT COUNT(*) FROM equity_curves AS e "
                "JOIN position_weights AS p "
                "  ON p.case_id = e.case_id AND p.timestamp = e.timestamp "
                "WHERE e.case_id = ? AND e.equity IS NOT p.equity",
                (case_id,),
            )
            or 0
        )
        if mismatched_equity:
            raise OptimizedArchiveError(
                f"case {case_id}: {mismatched_equity} flow-case equity rows disagree "
                "with position_weights.equity"
            )
        previous_equity = float(anchor[2])
        previous_index = float(anchor[3])
        if previous_equity == 0.0:
            raise OptimizedArchiveError(f"case {case_id}: pre-start equity is zero")
        for timestamp, equity, index, flow in rows[1:]:
            if equity is None or index is None:
                raise OptimizedArchiveError(
                    f"case {case_id}@{timestamp}: flow row has no equity/index"
                )
            net_flow = 0.0 if flow is None else float(flow)
            expected_index = previous_index * (float(equity) - net_flow) / previous_equity
            if not _close_enough(index, expected_index):
                raise OptimizedArchiveError(
                    f"case {case_id}@{timestamp}: stored performance_index is not "
                    "flow-adjusted; refusing to assume NAV equals performance"
                )
            flow_rows.append((case_id, timestamp, equity, index, flow))
            previous_equity = float(equity)
            previous_index = float(index)

    position_counts = {
        str(row[0]): int(row[1])
        for row in conn.execute(
            "SELECT case_id, COUNT(*) FROM position_weights GROUP BY case_id"
        )
    }
    return _LayoutPlan(
        cases=cases,
        single_asset=single_asset,
        multi_asset=multi_asset,
        prestart_rows=[tuple(prestart_by_case[case]) for case in cases],
        prestart_by_case=prestart_by_case,
        flow_cases=flow_cases,
        no_flow_cases=no_flow_cases,
        flow_rows=flow_rows,
        position_counts=position_counts,
    )


# ---------------------------------------------------------------------------
# Schema, copy and derived rows
# ---------------------------------------------------------------------------


def _source_ddl(conn: sqlite3.Connection, name: str) -> str:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    if row is None or not row[0]:
        raise OptimizedArchiveError(f"source archive has no table {name!r}")
    return str(row[0])


def _create_schema(dest: sqlite3.Connection, source: sqlite3.Connection) -> None:
    for name in (*_INFRA_TABLES, *_COPY_TABLES):
        dest.execute(_source_ddl(source, name))
    for statement in _EXTENSION_DDL:
        dest.execute(statement)
    dest.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _copy_table(
    dest: sqlite3.Connection, source: sqlite3.Connection, name: str
) -> int:
    columns = [
        str(row[1]) for row in source.execute(f"PRAGMA table_info({_quote(name)})")
    ]
    if not columns:
        raise OptimizedArchiveError(f"source table {name!r} has no columns")
    placeholders = ", ".join("?" for _ in columns)
    sql = f"INSERT INTO {_quote(name)} VALUES ({placeholders})"
    cursor = source.execute(f"SELECT * FROM {_quote(name)}")
    buffer: list[tuple[Any, ...]] = []
    total = 0
    for row in cursor:
        buffer.append(tuple(row))
        total += 1
        if len(buffer) >= CHUNK_ROWS:
            dest.executemany(sql, buffer)
            buffer.clear()
    if buffer:
        dest.executemany(sql, buffer)
    return total


def _copy_plain_tables(
    dest: sqlite3.Connection, source: sqlite3.Connection
) -> dict[str, int]:
    counts: dict[str, int] = {}
    for name in _COPY_TABLES:
        counts[name] = _copy_table(dest, source, name)
    return counts


def _load_derived_rows(
    dest: sqlite3.Connection,
    source: sqlite3.Connection,
    plan: _LayoutPlan,
) -> dict[str, int]:
    if plan.single_asset:
        dest.executemany(
            "INSERT INTO holdings_single_asset (case_id, asset_id) VALUES (?, ?)",
            plan.single_asset,
        )
    holdings_multi = 0
    for case_id in plan.multi_asset:
        rows = source.execute(
            "SELECT case_id, timestamp, asset_id, quantity, market_value, "
            "actual_weight, target_weight, price "
            "FROM holdings WHERE case_id = ?",
            (case_id,),
        )
        buffer: list[tuple[Any, ...]] = []
        for row in rows:
            buffer.append(tuple(row))
            holdings_multi += 1
            if len(buffer) >= CHUNK_ROWS:
                dest.executemany(
                    "INSERT INTO holdings_multi_asset VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    buffer,
                )
                buffer.clear()
        if buffer:
            dest.executemany(
                "INSERT INTO holdings_multi_asset VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                buffer,
            )
    dest.executemany(
        "INSERT INTO equity_prestart VALUES (?, ?, ?, ?, ?)",
        plan.prestart_rows,
    )
    if plan.flow_rows:
        dest.executemany(
            "INSERT INTO equity_flow_index VALUES (?, ?, ?, ?, ?)",
            plan.flow_rows,
        )
    return {
        "holdings_single_asset": len(plan.single_asset),
        "holdings_multi_asset": holdings_multi,
        "equity_prestart": len(plan.prestart_rows),
        "equity_flow_index": len(plan.flow_rows),
    }


def _create_views_and_indexes(conn: sqlite3.Connection) -> None:
    for statement in _VIEW_DDL:
        conn.execute(statement)
    for statement in _INDEX_DDL:
        conn.execute(statement)


# ---------------------------------------------------------------------------
# Metadata and verification rows
# ---------------------------------------------------------------------------


def _source_counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {name: _count(conn, name) for name in _LOGICAL_TABLES}


def _fingerprint(
    source_sha: str,
    entries: Mapping[str, Mapping[str, Any]],
    run_id: str,
) -> str:
    payload = {
        "builder": BUILDER,
        "builder_version": BUILDER_VERSION,
        "schema_version": SCHEMA_VERSION,
        "contract_version": CONTRACT_VERSION,
        "run_id": run_id,
        "source_db_sha256": source_sha,
        "source_files": {
            relative: str(item["sha256"]) for relative, item in sorted(entries.items())
        },
    }
    return hashlib.sha256(_json(payload).encode("utf-8")).hexdigest()


def _write_optimized_metadata(
    conn: sqlite3.Connection,
    *,
    source_meta: Mapping[str, Any],
    entries: Mapping[str, Mapping[str, Any]],
    verified: Mapping[str, Mapping[str, Any]],
    source_path: Path,
    source_sha: str,
    source_bytes: int,
    source_dir: Path,
    run_id: str,
    fingerprint: str,
    counts: Mapping[str, int],
    plan: _LayoutPlan,
) -> None:
    values: dict[str, Any] = {
        key: value
        for key, value in source_meta.items()
        if key not in _REWRITTEN_METADATA_KEYS
    }
    values["run_id"] = run_id
    values["fingerprint"] = fingerprint
    values["builder"] = BUILDER
    values["builder_version"] = BUILDER_VERSION
    values["counts_json"] = dict(counts)
    values["source_files_json"] = {
        relative: {**dict(item), "locator": verified[relative]["locator"], "present": 1}
        for relative, item in sorted(entries.items())
    }
    lineage = dict(source_meta.get("lineage_json") or {})
    lineage["optimized_from_archive_run_id"] = str(source_meta.get("run_id"))
    lineage["optimized_from_archive"] = {
        "path": str(source_path),
        "sha256": source_sha,
        "bytes": source_bytes,
        "profile": PROFILE,
        "schema_version": SCHEMA_VERSION,
        "contract_version": CONTRACT_VERSION,
    }
    lineage["optimization"] = {
        "builder": BUILDER,
        "builder_version": BUILDER_VERSION,
        "source_tables": "immutable 0005 locator + sha256 registry only",
        "holdings": "view for verified single-asset cases; physical multi-asset fallback",
        "equity_curves": "view with exact pre-start rows and flow-adjusted index",
        "source_run_id": str(source_meta.get("source_run_id") or SOURCE_RUN_ID),
    }
    values["lineage_json"] = lineage
    values["source_root"] = str(source_dir)
    values["optimized_json"] = {
        "builder": BUILDER,
        "builder_version": BUILDER_VERSION,
        "generated_at_utc": _utc_now(),
        "layout": {
            "holdings": "view",
            "equity_curves": "view",
            "source_tables": "locator_only",
        },
        "derived": {
            "holdings_single_asset_cases": len(plan.single_asset),
            "holdings_multi_asset_cases": len(plan.multi_asset),
            "equity_flow_cases": len(plan.flow_cases),
            "equity_no_flow_cases": len(plan.no_flow_cases),
        },
        "source_file_count": len(entries),
        "counts": dict(counts),
    }
    conn.executemany(
        "INSERT INTO run_metadata (key, value_json) VALUES (?, ?)",
        [(key, _json(value)) for key, value in sorted(values.items())],
    )
    conn.executemany(
        "INSERT INTO source_files "
        "(relative_path, role, format, sha256, bytes, rows, columns, header_json, locator, present) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                relative,
                item["role"],
                item["format"],
                item["sha256"],
                item["bytes"],
                item["rows"],
                item["columns"],
                None if item["header"] is None else _json(item["header"]),
                item["locator"],
                1,
            )
            for relative, item in sorted(verified.items())
        ],
    )


def _update_optimized_metadata(
    conn: sqlite3.Connection, payload: Mapping[str, Any]
) -> None:
    row = conn.execute(
        "SELECT value_json FROM run_metadata WHERE key = 'optimized_json'"
    ).fetchone()
    if row is None:
        raise OptimizedArchiveError("optimized_json metadata row disappeared")
    data = json.loads(row[0])
    data.update(dict(payload))
    conn.execute(
        "UPDATE run_metadata SET value_json = ? WHERE key = 'optimized_json'",
        (_json(data),),
    )


def _copy_source_verification(
    dest: sqlite3.Connection, source: sqlite3.Connection
) -> int:
    rows = source.execute(
        "SELECT check_id, status, expected_json, actual_json, evidence "
        "FROM verification ORDER BY check_id"
    ).fetchall()
    payload = [
        (
            f"source_{SOURCE_ARCHIVE_RUN_ID.replace('-', '_')[-4:]}:{row[0]}",
            row[1],
            row[2],
            row[3],
            row[4],
        )
        for row in rows
    ]
    dest.executemany(
        "INSERT INTO verification "
        "(check_id, status, expected_json, actual_json, evidence) "
        "VALUES (?, ?, ?, ?, ?)",
        payload,
    )
    return len(payload)


def _insert_optimized_verification(
    conn: sqlite3.Connection, checks: Sequence[Mapping[str, Any]]
) -> int:
    payload = [
        (
            f"optimized:{check['check_id']}",
            str(check["status"]),
            _json(check.get("expected")),
            _json(check.get("actual")),
            str(check.get("evidence") or "")[:2000],
        )
        for check in checks
    ]
    conn.executemany(
        "INSERT OR REPLACE INTO verification "
        "(check_id, status, expected_json, actual_json, evidence) "
        "VALUES (?, ?, ?, ?, ?)",
        payload,
    )
    return len(payload)


# ---------------------------------------------------------------------------
# Row comparison and checks
# ---------------------------------------------------------------------------


def _columns(conn: sqlite3.Connection, name: str) -> tuple[str, ...]:
    return tuple(
        str(row[1]) for row in conn.execute(f"PRAGMA table_info({_quote(name)})")
    )


def _ordered_cursor(
    conn: sqlite3.Connection, name: str, columns: Sequence[str]
) -> tuple[tuple[str, ...], Iterator[tuple[Any, ...]]]:
    order = ", ".join(_quote(column) for column in columns)
    cursor = conn.execute(f"SELECT * FROM {_quote(name)} ORDER BY {order}")
    names = tuple(str(item[0]) for item in cursor.description or ())
    return names, iter(cursor)


def _compare_table(
    source: sqlite3.Connection,
    dest: sqlite3.Connection,
    name: str,
    *,
    flow_cases: set[str],
) -> dict[str, Any]:
    keys = _KEY_COLUMNS[name]
    source_columns = _columns(source, name)
    dest_columns = _columns(dest, name)
    if source_columns != dest_columns:
        return _check(
            f"rows:{name}",
            False,
            {"columns": list(source_columns)},
            {"columns": list(dest_columns)},
            "Canonical column layout differs between source and optimized archive.",
        )
    source_names, source_rows = _ordered_cursor(source, name, keys)
    dest_names, dest_rows = _ordered_cursor(dest, name, keys)
    if source_names != dest_names or source_names != source_columns:
        return _check(
            f"rows:{name}",
            False,
            {"columns": list(source_names or source_columns)},
            {"columns": list(dest_names)},
            "Row projection differs between source and optimized archive.",
        )
    case_index = 0 if "case_id" in source_columns else None
    index_position = (
        source_columns.index("performance_index")
        if "performance_index" in source_columns
        else None
    )
    mismatches = 0
    samples: list[dict[str, Any]] = []
    rows_read = 0
    truncated = False
    sentinel = object()
    while True:
        left = next(source_rows, sentinel)
        right = next(dest_rows, sentinel)
        if left is sentinel or right is sentinel:
            if left is not sentinel or right is not sentinel:
                # One side has extra rows; keep reading counts bounded.
                extra = 0
                remaining = source_rows if left is not sentinel else dest_rows
                for _ in remaining:
                    extra += 1
                    if extra >= MAX_MISMATCHES:
                        truncated = True
                        break
                mismatches += extra if extra else 1
            break
        rows_read += 1
        if left == right:
            continue
        case_id = (
            str(left[case_index])
            if case_index is not None and left[case_index] is not None
            else None
        )
        for position, (a, b) in enumerate(zip(left, right)):
            tolerant = (
                name == "equity_curves"
                and position == index_position
                and case_id in flow_cases
            )
            equal = _close_enough(a, b) if tolerant else (a == b)
            if equal:
                continue
            mismatches += 1
            if len(samples) < MAX_SAMPLES:
                samples.append(
                    {
                        "keys": [left[index] for index in range(len(keys))],
                        "column": source_columns[position],
                        "source": _bounded(a, 80),
                        "optimized": _bounded(b, 80),
                    }
                )
            break
        if mismatches >= MAX_MISMATCHES:
            truncated = True
            break
    expected_rows = _count(source, name)
    actual_rows = _count(dest, name)
    ok = (
        not truncated
        and mismatches == 0
        and expected_rows == actual_rows
        and rows_read == expected_rows
    )
    return _check(
        f"rows:{name}",
        ok,
        {"rows": expected_rows, "columns": list(source_columns)},
        {
            "rows": actual_rows,
            "mismatch_count": mismatches,
            "samples": samples,
            "truncated": truncated,
        },
        "Every canonical row (ordered by primary key) matches the original archive.",
    )


def _dest_flow_cases(conn: sqlite3.Connection) -> set[str]:
    try:
        return {
            str(row[0])
            for row in conn.execute("SELECT case_id FROM equity_flow_index")
        }
    except sqlite3.OperationalError:
        return set()


def _schema_checks(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    expected: dict[str, str] = {
        name: "table" for name in (*_INFRA_TABLES, *_COPY_TABLES)
    }
    expected.update(
        {
            "holdings_single_asset": "table",
            "holdings_multi_asset": "table",
            "equity_prestart": "table",
            "equity_flow_index": "table",
            "source_files": "table",
        }
    )
    expected.update({name: "view" for name in _VIEW_TABLES})
    actual: dict[str, str | None] = {}
    wrong: dict[str, str | None] = {}
    for name, kind in expected.items():
        found = _object_type(conn, name)
        actual[name] = found
        if found != kind:
            wrong[name] = found
    checks = [
        _check(
            "schema:objects",
            not wrong,
            {"required": expected},
            {"wrong": wrong},
            "Logical v1 table/view names and kinds are present.",
        )
    ]
    user_version = conn.execute("PRAGMA user_version").fetchone()[0]
    checks.append(
        _check(
            "schema:user_version",
            user_version == SCHEMA_VERSION,
            {"user_version": SCHEMA_VERSION},
            {"user_version": user_version},
            "SQLite user_version pins logical schema v1.",
        )
    )
    indexes = {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND name LIKE 'idx_%'"
        )
    }
    checks.append(
        _check(
            "schema:indexes",
            _EXPECTED_INDEXES.issubset(indexes),
            sorted(_EXPECTED_INDEXES),
            {"present": sorted(_EXPECTED_INDEXES.intersection(indexes)),
             "missing": sorted(_EXPECTED_INDEXES - indexes)},
            "Case/time and asset lookup indexes exist on the physical tables.",
        )
    )
    return checks


def _count_checks(
    source: sqlite3.Connection, dest: sqlite3.Connection
) -> tuple[list[dict[str, Any]], dict[str, int], dict[str, int]]:
    source_counts = _source_counts(source)
    dest_counts = _source_counts(dest)
    return (
        [
            _check(
                "counts:canonical",
                source_counts == dest_counts,
                source_counts,
                dest_counts,
                "Every logical v1 row count is preserved.",
            )
        ],
        source_counts,
        dest_counts,
    )


def _integrity_checks(conn: sqlite3.Connection, *, label: str) -> list[dict[str, Any]]:
    violations = [tuple(row) for row in conn.execute("PRAGMA foreign_key_check")]
    integrity = _scalar(conn, "PRAGMA integrity_check")
    return [
        _check(
            f"{label}:foreign_keys",
            not violations,
            [],
            violations[:MAX_SAMPLES],
            "PRAGMA foreign_key_check returned no rows (bounded sample if any).",
        ),
        _check(
            f"{label}:integrity",
            integrity == "ok",
            "ok",
            integrity,
            "PRAGMA integrity_check returned ok.",
        ),
    ]


def _source_copy_checks(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    tables = [
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    ]
    copies = sorted(
        name for name in tables if name.startswith("source_") and name != "source_files"
    )
    return [
        _check(
            "layout:source_tables_eliminated",
            not copies,
            {"source_data_tables": []},
            {"source_data_tables": copies},
            "No physical source_* CSV mirror table remains; only the locator registry does.",
        )
    ]


def _source_file_checks(
    source_dir: Path,
    entries: Mapping[str, Mapping[str, Any]],
    dest: sqlite3.Connection,
    *,
    verified_files: Mapping[str, Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    try:
        verified = (
            dict(verified_files)
            if verified_files is not None
            else _verify_source_files(source_dir, entries)
        )
    except OptimizedArchiveError as exc:
        return [
            _check(
                "source_files:immutable",
                False,
                {"files": len(entries)},
                {"error": str(exc)[:500]},
                "Immutable 0005 source files could not be verified.",
            )
        ]
    registry = {
        str(row[0]): tuple(row[1:])
        for row in dest.execute(
            "SELECT relative_path, role, format, sha256, bytes, rows, columns, "
            "header_json, locator, present FROM source_files"
        )
    }
    mismatched: list[dict[str, Any]] = []
    for relative, item in sorted(verified.items()):
        row = registry.get(relative)
        expected = (
            item["role"],
            item["format"],
            item["sha256"],
            item["bytes"],
            item["rows"],
            item["columns"],
            None if item["header"] is None else _json(item["header"]),
            item["locator"],
            1,
        )
        if row != expected and len(mismatched) < MAX_SAMPLES:
            mismatched.append({"path": relative})
    ok = (
        len(registry) == len(verified)
        and not mismatched
        and set(registry) == set(verified)
    )
    return [
        _check(
            "source_files:immutable",
            ok,
            {"files": len(verified), "bytes": sum(int(i["bytes"]) for i in verified.values())},
            {
                "registered": len(registry),
                "mismatched": mismatched,
                "missing": sorted(set(verified) - set(registry))[:MAX_SAMPLES],
            },
            "Retained 0005 originals match their recorded SHA-256, byte size and locator.",
        )
    ]


def _verification_checks(
    source: sqlite3.Connection, dest: sqlite3.Connection
) -> list[dict[str, Any]]:
    prefix = f"source_{SOURCE_ARCHIVE_RUN_ID.replace('-', '_')[-4:]}:"
    source_rows = source.execute(
        "SELECT check_id, status, expected_json, actual_json, evidence "
        "FROM verification ORDER BY check_id"
    ).fetchall()
    dest_rows = {
        str(row[0]): tuple(row[1:])
        for row in dest.execute(
            "SELECT check_id, status, expected_json, actual_json, evidence "
            "FROM verification"
        )
    }
    missing: list[str] = []
    mismatched: list[str] = []
    for row in source_rows:
        target = dest_rows.get(prefix + str(row[0]))
        if target is None:
            if len(missing) < MAX_SAMPLES:
                missing.append(str(row[0]))
            continue
        if target != tuple(row[1:]):
            if len(mismatched) < MAX_SAMPLES:
                mismatched.append(str(row[0]))
    optimized_checks = sum(1 for key in dest_rows if key.startswith("optimized:"))
    return [
        _check(
            "verification:source_preserved",
            not missing and not mismatched,
            {"source_checks": len(source_rows), "prefix": prefix},
            {
                "missing": missing,
                "mismatched": mismatched,
                "optimized_checks": optimized_checks,
            },
            "Every 0006 verification row is preserved under a source-specific prefix.",
        )
    ]


def _metadata_checks(
    source: sqlite3.Connection,
    dest: sqlite3.Connection,
    entries: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    source_meta = _read_run_metadata(source)
    dest_meta = _read_run_metadata(dest)
    wrong: dict[str, Any] = {}
    for key, value in source_meta.items():
        if key in _REWRITTEN_METADATA_KEYS:
            continue
        if dest_meta.get(key) != value:
            if len(wrong) < MAX_SAMPLES:
                wrong[key] = {
                    "source": _bounded(value, 120),
                    "optimized": _bounded(dest_meta.get(key), 120),
                }
    checks = [
        _check(
            "metadata:preserved",
            not wrong,
            {"keys": len(source_meta) - len(_REWRITTEN_METADATA_KEYS)},
            {"mismatched": wrong},
            "All non-rewritten run_metadata values are identical to the source archive.",
        )
    ]

    source_run_id = str(source_meta.get("run_id") or "")
    dest_run_id = str(dest_meta.get("run_id") or "")
    lineage = dest_meta.get("lineage_json")
    lineage = lineage if isinstance(lineage, Mapping) else {}
    run_identity_ok = (
        bool(re.fullmatch(r"\d{8}-\d{4}", dest_run_id))
        and dest_run_id != source_run_id
        and str(lineage.get("optimized_from_archive_run_id") or "") == source_run_id
        and str(dest_meta.get("source_run_id") or "")
        == str(source_meta.get("source_run_id") or SOURCE_RUN_ID)
    )
    checks.append(
        _check(
            "metadata:run_identity",
            run_identity_ok,
            {
                "new_run_id": "assigned 0007",
                "source_archive_run_id": source_run_id,
                "source_run_id": SOURCE_RUN_ID,
            },
            {
                "run_id": dest_run_id,
                "source_archive_run_id": lineage.get("optimized_from_archive_run_id"),
                "source_run_id": dest_meta.get("source_run_id"),
            },
            "The optimized archive has its own Run ID and explicit lineage to 0006/0005.",
        )
    )

    source_counts = source_meta.get("counts_json")
    dest_counts = dest_meta.get("counts_json")
    checks.append(
        _check(
            "metadata:counts_json",
            source_counts == dest_counts,
            _bounded(source_counts),
            _bounded(dest_counts),
            "run_metadata.counts_json still declares the canonical logical counts.",
        )
    )

    dest_files = dest_meta.get("source_files_json")
    dest_files = dest_files if isinstance(dest_files, Mapping) else {}
    file_mismatches: dict[str, Any] = {}
    for relative, item in sorted(entries.items()):
        candidate = dest_files.get(relative)
        if not isinstance(candidate, Mapping):
            if len(file_mismatches) < MAX_SAMPLES:
                file_mismatches[relative] = "missing"
            continue
        for field in ("sha256", "bytes", "rows", "columns", "role", "format"):
            if candidate.get(field) != item.get(field):
                if len(file_mismatches) < MAX_SAMPLES:
                    file_mismatches[relative] = field
                break
        if not candidate.get("locator") or candidate.get("present") != 1:
            if len(file_mismatches) < MAX_SAMPLES:
                file_mismatches.setdefault(relative, "locator")
    checks.append(
        _check(
            "metadata:source_files",
            not file_mismatches and set(dest_files) == set(entries),
            {"files": len(entries)},
            {
                "registered": len(dest_files),
                "mismatched": file_mismatches,
            },
            "run_metadata.source_files_json retains 0005 hash, size and locator entries.",
        )
    )
    return checks


def _dbstat(conn: sqlite3.Connection) -> dict[str, Any]:
    page_size = int(_scalar(conn, "PRAGMA page_size") or 0)
    page_count = int(_scalar(conn, "PRAGMA page_count") or 0)
    rows = conn.execute(
        "SELECT name, COALESCE(SUM(pgsize), 0) AS bytes, COUNT(*) AS pages "
        "FROM dbstat GROUP BY name ORDER BY bytes DESC"
    ).fetchall()
    objects: dict[str, dict[str, int]] = {}
    for name, size, pages in rows:
        key = str(name) if name is not None else "(freelist/none)"
        objects[key] = {"bytes": int(size), "pages": int(pages)}
    total = sum(item["bytes"] for item in objects.values())
    return {
        "page_size": page_size,
        "page_count": page_count,
        "file_bytes": page_size * page_count,
        "dbstat_total_bytes": total,
        "objects": dict(list(objects.items())[:30]),
    }


def _dbstat_checks(
    source: sqlite3.Connection, dest: sqlite3.Connection
) -> list[dict[str, Any]]:
    source_stats = _dbstat(source)
    dest_stats = _dbstat(dest)
    materialized = {
        name: _object_type(dest, name)
        for name in _VIEW_TABLES
        if _object_type(dest, name) == "table"
    }
    dbstat_names = {
        str(row[0])
        for row in dest.execute("SELECT DISTINCT name FROM dbstat WHERE name IS NOT NULL")
    }
    materialized.update(
        {name: "dbstat" for name in _VIEW_TABLES if name in dbstat_names}
    )
    return [
        _check(
            "dbstat:no_materialized_views",
            not materialized,
            {"views": list(_VIEW_TABLES), "materialized": {}},
            {
                "materialized": materialized,
                "source_bytes": source_stats["file_bytes"],
                "optimized_bytes": dest_stats["file_bytes"],
                "optimized_dbstat_bytes": dest_stats["dbstat_total_bytes"],
            },
            "holdings/equity_curves have no physical b-tree pages in the optimized archive.",
        )
    ]


def _validation_checks(
    source: sqlite3.Connection,
    dest: sqlite3.Connection,
    source_dir: Path,
    entries: Mapping[str, Mapping[str, Any]],
    *,
    verified_files: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    started = time.perf_counter()
    flow_cases = _dest_flow_cases(dest)
    checks: list[dict[str, Any]] = []
    checks.extend(_schema_checks(dest))
    count_checks, source_counts, dest_counts = _count_checks(source, dest)
    checks.extend(count_checks)
    for name in _KEY_COLUMNS:
        checks.append(_compare_table(source, dest, name, flow_cases=flow_cases))
    checks.extend(_integrity_checks(dest, label="integrity"))
    checks.extend(_source_copy_checks(dest))
    checks.extend(_source_file_checks(source_dir, entries, dest, verified_files=verified_files))
    checks.extend(_verification_checks(source, dest))
    checks.extend(_metadata_checks(source, dest, entries))
    checks.extend(_dbstat_checks(source, dest))
    failed = [check for check in checks if check["status"] == "fail"]
    return {
        "status": "pass" if not failed else "fail",
        "checks": checks,
        "counts": {"source": source_counts, "optimized": dest_counts},
        "dbstat": _dbstat(dest),
        "timings": {"checks_seconds": _lap(started)},
    }


def _closed_checks(
    db_path: Path, expected_counts: Mapping[str, int]
) -> list[dict[str, Any]]:
    conn = _connect_ro(db_path)
    try:
        integrity = _scalar(conn, "PRAGMA integrity_check")
        violations = [tuple(row) for row in conn.execute("PRAGMA foreign_key_check")]
        actual = {name: _count(conn, name) for name in expected_counts}
        return [
            _check(
                "closed:integrity",
                integrity == "ok",
                "ok",
                integrity,
                "integrity_check ran on the closed optimized database file.",
            ),
            _check(
                "closed:foreign_keys",
                not violations,
                [],
                violations[:MAX_SAMPLES],
                "foreign_key_check ran on the closed optimized database file.",
            ),
            _check(
                "closed:counts",
                dict(actual) == dict(expected_counts),
                dict(expected_counts),
                actual,
                "Logical row counts re-read from the closed optimized database file.",
            ),
        ]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def build_optimized(
    source_db: str | Path,
    dest_db: str | Path,
    source_dir: str | Path,
    *,
    run_id: str = DEFAULT_RUN_ID,
) -> dict[str, Any]:
    """Build the optimized archive at ``dest_db`` without ever overwriting it.

    ``source_db`` is the canonical 0006 ``research.sqlite`` and ``source_dir``
    is the immutable 0005 Run directory whose files the 0006 metadata records.
    """

    total_start = time.perf_counter()
    source_path = Path(source_db).resolve()
    dest_path = Path(dest_db).resolve()
    source_dir_path = Path(source_dir).resolve()
    if not source_path.is_file():
        raise OptimizedArchiveError(f"source database does not exist: {source_path}")
    if not source_dir_path.is_dir():
        raise OptimizedArchiveError(
            f"immutable source run directory does not exist: {source_dir_path}"
        )
    if source_path == dest_path:
        raise OptimizedArchiveConflictError(
            "source and destination databases must be different paths"
        )
    if dest_path.exists():
        raise OptimizedArchiveConflictError(
            f"optimized database already exists and will not be overwritten: {dest_path}"
        )
    dest_path.parent.mkdir(parents=True, exist_ok=True)

    timings: dict[str, float] = {}
    source = _connect_ro(source_path)
    temporary_path: Path | None = None
    try:
        _ensure_dbstat(source)
        start = time.perf_counter()
        source_meta = _read_run_metadata(source)
        _require_source_metadata(source_meta)
        entries = _source_entries(source_meta)
        timings["read_source_metadata"] = _lap(start)

        start = time.perf_counter()
        verified = _verify_source_files(source_dir_path, entries)
        timings["verify_source_files"] = _lap(start)

        start = time.perf_counter()
        source_sha = _sha256_file(source_path)
        source_bytes = source_path.stat().st_size
        timings["hash_source_db"] = _lap(start)

        start = time.perf_counter()
        plan = _plan_layout(source)
        source_counts = _source_counts(source)
        timings["plan_layout"] = _lap(start)
        fingerprint = _fingerprint(source_sha, entries, run_id)

        temporary_path = dest_path.with_name(
            f".{dest_path.name}.tmp-{uuid.uuid4().hex}"
        )
        dest = _connect_build(temporary_path)
        report: dict[str, Any] | None = None
        try:
            dest.execute("BEGIN IMMEDIATE")
            start = time.perf_counter()
            _create_schema(dest, source)
            timings["create_schema"] = _lap(start)

            start = time.perf_counter()
            _copy_plain_tables(dest, source)
            timings["copy_tables"] = _lap(start)

            start = time.perf_counter()
            derived_counts = _load_derived_rows(dest, source, plan)
            _create_views_and_indexes(dest)
            timings["derive_and_index"] = _lap(start)

            _write_optimized_metadata(
                dest,
                source_meta=source_meta,
                entries=entries,
                verified=verified,
                source_path=source_path,
                source_sha=source_sha,
                source_bytes=source_bytes,
                source_dir=source_dir_path,
                run_id=run_id,
                fingerprint=fingerprint,
                counts=source_counts,
                plan=plan,
            )
            _copy_source_verification(dest, source)

            start = time.perf_counter()
            report = _validation_checks(
                source,
                dest,
                source_dir_path,
                entries,
                verified_files=verified,
            )
            timings["validate_in_place"] = _lap(start)
            if report["status"] != "pass":
                failed = [
                    check["check_id"]
                    for check in report["checks"]
                    if check["status"] == "fail"
                ]
                raise OptimizedArchiveError(
                    "optimized archive failed validation: " + ", ".join(failed[:10]),
                    report=report,
                )

            _insert_optimized_verification(dest, report["checks"])
            final_stats = _dbstat(dest)
            _update_optimized_metadata(
                dest,
                {
                    "derived": {
                        "holdings_single_asset_cases": len(plan.single_asset),
                        "holdings_multi_asset_cases": len(plan.multi_asset),
                        "equity_flow_cases": len(plan.flow_cases),
                        "equity_no_flow_cases": len(plan.no_flow_cases),
                        "rows": derived_counts,
                    },
                    "dbstat": final_stats,
                    "fingerprint": fingerprint,
                    "timings_seconds": dict(timings),
                },
            )
            dest.commit()
        except Exception:
            dest.rollback()
            raise
        finally:
            dest.close()

        start = time.perf_counter()
        closed = _closed_checks(temporary_path, source_counts)
        timings["closed_checks"] = _lap(start)
        failed_closed = [check["check_id"] for check in closed if check["status"] == "fail"]
        if failed_closed:
            raise OptimizedArchiveError(
                "optimized archive failed closed-file validation: "
                + ", ".join(failed_closed[:10])
            )

        start = time.perf_counter()
        _verify_source_files(source_dir_path, entries)
        timings["reverify_source_files"] = _lap(start)

        os.replace(temporary_path, dest_path)
        temporary_path = None
        timings["total_seconds"] = round(time.perf_counter() - total_start, 6)
        dest_sha = _sha256_file(dest_path)
        dest_bytes = dest_path.stat().st_size
        return {
            "status": "pass",
            "run_id": run_id,
            "fingerprint": fingerprint,
            "source_db": {
                "path": str(source_path),
                "sha256": source_sha,
                "bytes": source_bytes,
                "run_id": source_meta.get("run_id"),
            },
            "dest_db": {
                "path": str(dest_path),
                "sha256": dest_sha,
                "bytes": dest_bytes,
            },
            "source_dir": str(source_dir_path),
            "source_files": {
                "count": len(verified),
                "bytes": sum(int(item["bytes"]) for item in verified.values()),
            },
            "counts": dict(source_counts),
            "derived": {
                "holdings_single_asset_cases": len(plan.single_asset),
                "holdings_multi_asset_cases": len(plan.multi_asset),
                "equity_flow_cases": len(plan.flow_cases),
                "equity_no_flow_cases": len(plan.no_flow_cases),
                "rows": derived_counts,
            },
            "dbstat": final_stats,
            "timings": timings,
            "checks": [
                {"check_id": check["check_id"], "status": check["status"]}
                for check in report["checks"]
            ],
        }
    finally:
        source.close()
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink(missing_ok=True)


def validate_optimized(
    source_db: str | Path,
    dest_db: str | Path,
    source_dir: str | Path,
) -> dict[str, Any]:
    """Read-only mechanical validation of an optimized archive against its source."""

    total_start = time.perf_counter()
    source_path = Path(source_db).resolve()
    dest_path = Path(dest_db).resolve()
    source_dir_path = Path(source_dir).resolve()
    if not source_path.is_file():
        raise OptimizedArchiveError(f"source database does not exist: {source_path}")
    if not dest_path.is_file():
        raise OptimizedArchiveError(f"optimized database does not exist: {dest_path}")
    if not source_dir_path.is_dir():
        raise OptimizedArchiveError(
            f"immutable source run directory does not exist: {source_dir_path}"
        )
    source = _connect_ro(source_path)
    dest = _connect_ro(dest_path)
    try:
        _ensure_dbstat(source)
        _ensure_dbstat(dest)
        start = time.perf_counter()
        source_meta = _read_run_metadata(source)
        _require_source_metadata(source_meta)
        entries = _source_entries(source_meta)
        timings = {"read_source_metadata": _lap(start)}
        start = time.perf_counter()
        try:
            verified: Mapping[str, Mapping[str, Any]] | None = _verify_source_files(
                source_dir_path, entries
            )
        except OptimizedArchiveError:
            # A mutated/missing 0005 original is reported as a failed check
            # instead of aborting the whole validation run.
            verified = None
        timings["verify_source_files"] = _lap(start)
        start = time.perf_counter()
        report = _validation_checks(
            source,
            dest,
            source_dir_path,
            entries,
            verified_files=verified,
        )
        timings["checks_seconds"] = _lap(start)
        timings["total_seconds"] = round(time.perf_counter() - total_start, 6)
        report["timings"] = timings
        report["source_db"] = {
            "path": str(source_path),
            "run_id": source_meta.get("run_id"),
            "bytes": source_path.stat().st_size,
        }
        report["dest_db"] = {
            "path": str(dest_path),
            "run_id": _read_run_metadata(dest).get("run_id"),
            "bytes": dest_path.stat().st_size,
        }
        return report
    finally:
        dest.close()
        source.close()


__all__ = [
    "BUILDER",
    "BUILDER_VERSION",
    "CONTRACT_VERSION",
    "DEFAULT_RUN_ID",
    "PROFILE",
    "SCHEMA_VERSION",
    "SOURCE_ARCHIVE_RUN_ID",
    "SOURCE_RUN_ID",
    "OptimizedArchiveConflictError",
    "OptimizedArchiveError",
    "build_optimized",
    "validate_optimized",
]
