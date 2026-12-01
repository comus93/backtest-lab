"""Deterministic migration of an immutable CSV Run archive into FULL SQLite v1.

The module is intentionally independent of any strategy implementation.  It
reads a completed source Run directory (never re-executes the strategy),
preserves every source CSV verbatim in ``source_<stem>`` tables, and derives the
canonical FULL schema v1 tables described by ``doc/run-output-contract.md``.

Safety properties:

* source bytes are hashed before and after the build and never modified;
* the database is written to an isolated temporary file, validated after the
  writer closes, and only then atomically renamed to ``research.sqlite``;
* an existing staging directory is reused only when its builder fingerprint
  (contract/schema/builder versions plus every source hash) is identical;
  otherwise the build refuses to overwrite it;
* research manifests never declare an unapproved analysis rule as approved.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import sqlite3
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

CONTRACT_VERSION = "1.1"
SCHEMA_VERSION = 1
BUILDER = "backtest_lab.full_archive.migrate"
BUILDER_VERSION = 1
PROFILE = "FULL"
MIGRATED_RUN_ID = "20261129-0006"
SOURCE_RUN_ID = "20261129-0005"
STRATEGY_ID = "gold_trend_research"
REVISION = "r01"
CHUNK_SIZE = 400
EXCHANGE_TIMEZONE = "America/New_York"
VALUATION_CALENDAR = "US equity regular trading sessions (source: Yahoo ^GSPC session reference)"
DEFAULT_PRICE_SOURCE = "Yahoo Finance via yfinance.download (auto_adjust=True, actions=True)"
DEFAULT_PRICE_BASIS = (
    "adjusted OHLC; split/dividend-adjusted total-return basis; volume in adjusted units; "
    "actions columns preserved verbatim in source_snapshot tables"
)

# Rules that the user has not approved.  They are recorded as blocked/pending;
# no value, threshold or event is computed or promoted to an approved rule.
BLOCKED_RULES: dict[str, Any] = {
    "regime": {
        "status": "blocked",
        "approval_status": "pending",
        "approved": False,
        "reason": (
            "No user-approved asset/proxy, lookback, return threshold(s), "
            "classification time/lag, warm-up policy or non-contiguous return "
            "aggregation rule."
        ),
        "candidate_example": {
            "description": "126 trading sessions and +/-10% band",
            "approved": False,
            "computed": False,
            "note": "Candidate only; not approved and not calculated.",
        },
    },
    "weakness": {
        "status": "blocked",
        "approval_status": "pending",
        "approved": False,
        "reason": (
            "No user-approved event types, thresholds, peak/trough/recovery "
            "boundaries, overlap/merge policy, open-event handling, reference/"
            "benchmark or minimum-observation rule."
        ),
        "rules": [],
        "computed": False,
    },
}

_PERFORMANCE_CORE = (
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
_PERFORMANCE_EXTRA_FLOAT = (
    "sortino",
    "avg_target_exposure",
    "annualized_turnover",
    "annualized_turnover_ex_initial",
    "avg_monthly_turnover",
    "gross_traded_notional",
    "buy_notional",
    "sell_notional",
    "fee_total",
    "slippage_total",
    "initial_trade_notional",
    "annualized_cost_drag",
    "cost_bps_of_traded_notional",
    "days_at_lower_bound",
)
_PERFORMANCE_EXTRA_INT = (
    "trade_count",
    "buy_count",
    "sell_count",
    "turnover_includes_initial_trade",
)


class ArchiveError(RuntimeError):
    """Base class for migration failures."""


class ArchiveBuildError(ArchiveError):
    """The source archive could not be converted safely."""


class ArchiveConflictError(ArchiveError):
    """An existing staging directory does not match this build fingerprint."""


@dataclass(frozen=True)
class SourceFile:
    path: Path
    relative_path: str
    role: str
    format: str
    table: str | None


@dataclass
class SourceTableInfo:
    relative_path: str
    table: str
    header: list[str]
    rows: int
    sha256: str
    bytes: int
    role: str
    format: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "sha256": self.sha256,
            "bytes": self.bytes,
            "rows": self.rows,
            "columns": len(self.header),
            "header": list(self.header),
            "table": self.table,
            "format": self.format,
            "role": self.role,
        }


@dataclass
class BuildState:
    source_dir: Path
    staging_dir: Path
    db_path: Path
    research_dir: Path
    run_id: str
    strategy_id: str
    revision: str
    source_manifest: dict[str, Any]
    source_verification: dict[str, Any]
    source_provenance: dict[str, Any]
    source_files: dict[str, dict[str, Any]]
    source_tables: dict[str, SourceTableInfo]
    canonical_counts: dict[str, int]
    case_count: int
    case_kinds: dict[str, int]
    asset_count: int
    base_cases: int
    calibrated_matches: int
    comparison_pairs: int
    initial_nav: float
    currency: str
    fingerprint: str
    db_sha256: str
    db_bytes: int
    checks: list[dict[str, Any]] = field(default_factory=list)
    upstream: Path | None = None

    @property
    def prestart_method(self) -> str:
        return (
            "Runtime._pre_start_timestamp: first active timestamp - "
            "(second active timestamp - first active timestamp)"
        )


@dataclass
class ArchiveResult:
    status: str
    run_id: str
    strategy_id: str
    revision: str
    source_dir: Path
    staging_dir: Path
    db_path: Path
    research_dir: Path
    reused: bool
    fingerprint: str
    db_sha256: str
    counts: dict[str, int]
    checks: list[dict[str, Any]]
    artifacts: list[dict[str, Any]]
    manifest_path: Path | None
    verification_path: Path | None
    limitations: list[str]

    @property
    def official(self) -> bool:
        return False

    def summary(self) -> dict[str, Any]:
        passed = sum(1 for c in self.checks if c.get("status") == "pass")
        failed = sum(1 for c in self.checks if c.get("status") == "fail")
        return {
            "status": self.status,
            "official": False,
            "run_id": self.run_id,
            "strategy_id": self.strategy_id,
            "revision": self.revision,
            "reused": self.reused,
            "staging_dir": str(self.staging_dir),
            "db_path": str(self.db_path),
            "db_sha256": self.db_sha256,
            "research_dir": str(self.research_dir),
            "checks": {"pass": passed, "fail": failed, "total": len(self.checks)},
            "counts": self.counts,
            "artifacts": len(self.artifacts),
        }


# ---------------------------------------------------------------------------
# Small deterministic helpers
# ---------------------------------------------------------------------------


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_file(path: Path, chunk_size: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            block = handle.read(chunk_size)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _sanitize_identifier(value: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z_]", "_", value).strip("_")
    if not cleaned:
        raise ArchiveBuildError(f"cannot derive a SQL identifier from {value!r}")
    if cleaned[0].isdigit():
        cleaned = "_" + cleaned
    return cleaned


def _source_table_name(stem: str) -> str:
    return "source_" + _sanitize_identifier(stem)


def _snapshot_table_name(symbol: str) -> str:
    return "source_snapshot_" + _sanitize_identifier(symbol)


def _relative_posix(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def _parse_number(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        text = str(value).strip()
        if text == "" or text.lower() in {"nan", "na", "n/a", "null", "none"}:
            return None
        number = float(text)
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _parse_int(value: Any) -> int | None:
    number = _parse_number(value)
    if number is None:
        return None
    return int(number)


def _parse_bool01(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, (int, float)):
        return 1 if value else 0
    text = str(value).strip().lower()
    if text == "":
        return None
    if text in {"true", "1", "yes", "y"}:
        return 1
    if text in {"false", "0", "no", "n"}:
        return 0
    raise ArchiveBuildError(f"cannot interpret boolean value {value!r}")


def _text_or_none(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if text != "" else None


def _parse_iso(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text)


def _format_iso(value: datetime, date_only: bool) -> str:
    return value.date().isoformat() if date_only else value.isoformat()


def _prestart_timestamp(first: str, second: str | None) -> str:
    """Mirror Runtime._pre_start_timestamp for ISO day/datetime strings."""
    first_dt = _parse_iso(first)
    date_only = len(first.strip()) == 10
    delta = None
    if second is not None:
        second_dt = _parse_iso(second)
        candidate = second_dt - first_dt
        if candidate.total_seconds() > 0:
            delta = candidate
    if delta is None:
        delta = _date_delta() if date_only else _microsecond_delta()
    return _format_iso(first_dt - delta, date_only)


def _date_delta():
    from datetime import timedelta

    return timedelta(days=1)


def _microsecond_delta():
    from datetime import timedelta

    return timedelta(microseconds=1)


# ---------------------------------------------------------------------------
# Source discovery and raw-load helpers
# ---------------------------------------------------------------------------


def _discover_source_files(source_dir: Path) -> list[SourceFile]:
    if not source_dir.is_dir():
        raise ArchiveBuildError(f"source run directory does not exist: {source_dir}")

    found: list[SourceFile] = []
    root_csvs = sorted(p for p in source_dir.glob("*.csv") if p.is_file())
    if not root_csvs:
        raise ArchiveBuildError(f"no root CSV files found in {source_dir}")
    for path in root_csvs:
        stem = path.stem
        found.append(
            SourceFile(
                path=path,
                relative_path=_relative_posix(path, source_dir),
                role="raw_csv",
                format="csv",
                table=_source_table_name(stem),
            )
        )

    for name in ("manifest.json", "verification.json"):
        path = source_dir / name
        if not path.is_file():
            raise ArchiveBuildError(f"required source document is missing: {path}")
        found.append(
            SourceFile(
                path=path,
                relative_path=name,
                role="source_json",
                format="json",
                table=None,
            )
        )

    snapshot_dir = source_dir / "source_snapshot"
    if not snapshot_dir.is_dir():
        raise ArchiveBuildError(f"source snapshot directory is missing: {snapshot_dir}")
    snapshot_csvs = sorted(p for p in snapshot_dir.glob("*.csv") if p.is_file())
    if not snapshot_csvs:
        raise ArchiveBuildError(f"no snapshot price CSVs found in {snapshot_dir}")
    for path in snapshot_csvs:
        found.append(
            SourceFile(
                path=path,
                relative_path=_relative_posix(path, source_dir),
                role="snapshot_price",
                format="csv",
                table=_snapshot_table_name(path.stem),
            )
        )

    provenance = snapshot_dir / "provenance.json"
    if not provenance.is_file():
        raise ArchiveBuildError(f"snapshot provenance is missing: {provenance}")
    found.append(
        SourceFile(
            path=provenance,
            relative_path=_relative_posix(provenance, source_dir),
            role="snapshot_metadata",
            format="json",
            table=None,
        )
    )

    names = [item.table or item.relative_path for item in found]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise ArchiveBuildError(f"duplicate source table/name mapping: {duplicates}")
    return sorted(found, key=lambda item: item.relative_path)


def _hash_source_files(source_files: Sequence[SourceFile]) -> dict[str, dict[str, Any]]:
    mapping: dict[str, dict[str, Any]] = {}
    for item in source_files:
        mapping[item.relative_path] = {
            "sha256": _sha256_file(item.path),
            "bytes": item.path.stat().st_size,
            "format": item.format,
            "role": item.role,
            "table": item.table,
        }
    return mapping


def _fingerprint(
    run_id: str,
    strategy_id: str,
    revision: str,
    hashes: Mapping[str, Mapping[str, Any]],
) -> str:
    payload = {
        "builder": BUILDER,
        "builder_version": BUILDER_VERSION,
        "contract_version": CONTRACT_VERSION,
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "strategy_id": strategy_id,
        "revision": revision,
        "source_files": {
            path: {"sha256": meta["sha256"], "bytes": meta["bytes"]}
            for path, meta in sorted(hashes.items())
        },
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _create_source_table(conn: sqlite3.Connection, table: str, header: Sequence[str]) -> None:
    if not header:
        raise ArchiveBuildError(f"CSV has an empty header: {table}")
    if len({name.lower() for name in header}) != len(header):
        raise ArchiveBuildError(f"CSV header has duplicate names for {table}: {header}")
    columns = ", ".join(f"{_quote_ident(name)} TEXT" for name in header)
    conn.execute(f"CREATE TABLE {_quote_ident(table)} ({columns})")


def _load_source_table(conn: sqlite3.Connection, item: SourceFile, hashes: Mapping[str, dict[str, Any]]) -> SourceTableInfo:
    assert item.table is not None
    header: list[str] | None = None
    row_count = 0
    with item.path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        try:
            header = next(reader)
        except StopIteration as exc:
            raise ArchiveBuildError(f"empty CSV file: {item.path}") from exc
        _create_source_table(conn, item.table, header)
        placeholders = ", ".join("?" for _ in header)
        sql = f"INSERT INTO {_quote_ident(item.table)} VALUES ({placeholders})"
        buffer: list[list[str]] = []
        for line_number, row in enumerate(reader, start=2):
            if len(row) != len(header):
                raise ArchiveBuildError(
                    f"{item.relative_path}:{line_number}: expected {len(header)} fields, got {len(row)}"
                )
            buffer.append(row)
            row_count += 1
            if len(buffer) >= CHUNK_SIZE:
                conn.executemany(sql, buffer)
                buffer.clear()
        if buffer:
            conn.executemany(sql, buffer)
    return SourceTableInfo(
        relative_path=item.relative_path,
        table=item.table,
        header=list(header),
        rows=row_count,
        sha256=hashes[item.relative_path]["sha256"],
        bytes=hashes[item.relative_path]["bytes"],
        role=item.role,
        format=item.format,
    )


def _load_snapshot_table(
    conn: sqlite3.Connection,
    item: SourceFile,
    hashes: Mapping[str, dict[str, Any]],
    *,
    asset_id: str,
) -> SourceTableInfo:
    assert item.table is not None
    header: list[str] | None = None
    row_count = 0
    with item.path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        try:
            header = next(reader)
        except StopIteration as exc:
            raise ArchiveBuildError(f"empty snapshot CSV: {item.path}") from exc
        _create_source_table(conn, item.table, header)
        index = {name: position for position, name in enumerate(header)}
        required = {"timestamp", "Close"}
        missing = required.difference(index)
        if missing:
            raise ArchiveBuildError(f"{item.relative_path}: missing snapshot columns {sorted(missing)}")
        placeholders = ", ".join("?" for _ in header)
        raw_sql = f"INSERT INTO {_quote_ident(item.table)} VALUES ({placeholders})"
        price_sql = (
            "INSERT INTO input_prices "
            "(asset_id, timestamp, close, open, high, low, volume, dividends, stock_splits, capital_gains) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        )
        raw_buffer: list[list[str]] = []
        price_buffer: list[tuple[Any, ...]] = []
        for line_number, row in enumerate(reader, start=2):
            if len(row) != len(header):
                raise ArchiveBuildError(
                    f"{item.relative_path}:{line_number}: expected {len(header)} fields, got {len(row)}"
                )
            timestamp = row[index["timestamp"]]
            close = _parse_number(row[index["Close"]])
            if timestamp == "" or close is None:
                raise ArchiveBuildError(
                    f"{item.relative_path}:{line_number}: timestamp and Close are required"
                )
            raw_buffer.append(row)
            price_buffer.append(
                (
                    asset_id,
                    timestamp,
                    close,
                    _parse_number(row[index["Open"]]) if "Open" in index else None,
                    _parse_number(row[index["High"]]) if "High" in index else None,
                    _parse_number(row[index["Low"]]) if "Low" in index else None,
                    _parse_number(row[index["Volume"]]) if "Volume" in index else None,
                    _parse_number(row[index["Dividends"]]) if "Dividends" in index else None,
                    _parse_number(row[index["Stock Splits"]]) if "Stock Splits" in index else None,
                    _parse_number(row[index["Capital Gains"]]) if "Capital Gains" in index else None,
                )
            )
            row_count += 1
            if len(raw_buffer) >= CHUNK_SIZE:
                conn.executemany(raw_sql, raw_buffer)
                conn.executemany(price_sql, price_buffer)
                raw_buffer.clear()
                price_buffer.clear()
        if raw_buffer:
            conn.executemany(raw_sql, raw_buffer)
            conn.executemany(price_sql, price_buffer)
    return SourceTableInfo(
        relative_path=item.relative_path,
        table=item.table,
        header=list(header),
        rows=row_count,
        sha256=hashes[item.relative_path]["sha256"],
        bytes=hashes[item.relative_path]["bytes"],
        role=item.role,
        format=item.format,
    )


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE run_metadata (
        key TEXT PRIMARY KEY NOT NULL,
        value_json TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE assets (
        asset_id TEXT PRIMARY KEY NOT NULL,
        symbol TEXT NOT NULL,
        currency TEXT NOT NULL,
        source TEXT NOT NULL,
        calendar TEXT NOT NULL,
        price_basis TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE input_prices (
        asset_id TEXT NOT NULL REFERENCES assets(asset_id),
        timestamp TEXT NOT NULL,
        close REAL NOT NULL,
        open REAL,
        high REAL,
        low REAL,
        volume REAL,
        dividends REAL,
        stock_splits REAL,
        capital_gains REAL,
        PRIMARY KEY (asset_id, timestamp)
    )
    """,
    """
    CREATE TABLE case_catalog (
        case_id TEXT PRIMARY KEY NOT NULL,
        strategy_id TEXT NOT NULL,
        revision TEXT NOT NULL,
        label TEXT,
        parameters_json TEXT,
        start_date TEXT,
        end_date TEXT,
        currency TEXT NOT NULL,
        asset_id TEXT REFERENCES assets(asset_id),
        benchmark_case_id TEXT REFERENCES case_catalog(case_id),
        case_kind TEXT,
        case_index INTEGER
    )
    """,
    """
    CREATE TABLE position_weights (
        case_id TEXT NOT NULL REFERENCES case_catalog(case_id),
        timestamp TEXT NOT NULL,
        equity REAL,
        cash REAL,
        target_weight REAL,
        actual_weight REAL,
        price REAL,
        quantity REAL,
        PRIMARY KEY (case_id, timestamp)
    )
    """,
    """
    CREATE TABLE holdings (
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
    CREATE TABLE equity_curves (
        case_id TEXT NOT NULL REFERENCES case_catalog(case_id),
        timestamp TEXT NOT NULL,
        equity REAL NOT NULL,
        performance_index REAL NOT NULL,
        external_flow REAL,
        PRIMARY KEY (case_id, timestamp)
    )
    """,
    """
    CREATE TABLE rebalance_targets (
        case_id TEXT NOT NULL REFERENCES case_catalog(case_id),
        decision_id TEXT NOT NULL,
        timestamp TEXT NOT NULL,
        prior_ref_close REAL,
        close REAL,
        sampled_return REAL,
        previous_target REAL,
        new_target REAL,
        pretrade_weight REAL,
        trigger_type TEXT,
        target_change REAL,
        PRIMARY KEY (case_id, decision_id)
    )
    """,
    """
    CREATE TABLE fills (
        case_id TEXT NOT NULL REFERENCES case_catalog(case_id),
        fill_id TEXT NOT NULL,
        timestamp TEXT NOT NULL,
        asset_id TEXT NOT NULL REFERENCES assets(asset_id),
        side TEXT,
        quantity REAL,
        reference_price REAL,
        fill_price REAL,
        notional REAL,
        fee REAL,
        slippage REAL,
        cost REAL,
        PRIMARY KEY (case_id, fill_id)
    )
    """,
    """
    CREATE TABLE performance_metrics (
        case_id TEXT PRIMARY KEY NOT NULL REFERENCES case_catalog(case_id),
        total_return REAL,
        cagr REAL,
        max_drawdown REAL,
        sharpe REAL,
        volatility REAL,
        calmar REAL,
        avg_actual_exposure REAL,
        turnover REAL,
        cost_total REAL,
        sortino REAL,
        avg_target_exposure REAL,
        annualized_turnover REAL,
        annualized_turnover_ex_initial REAL,
        avg_monthly_turnover REAL,
        gross_traded_notional REAL,
        buy_notional REAL,
        sell_notional REAL,
        fee_total REAL,
        slippage_total REAL,
        initial_trade_notional REAL,
        annualized_cost_drag REAL,
        cost_bps_of_traded_notional REAL,
        days_at_lower_bound REAL,
        trade_count INTEGER,
        buy_count INTEGER,
        sell_count INTEGER,
        turnover_includes_initial_trade INTEGER
    )
    """,
    """
    CREATE TABLE verification (
        check_id TEXT PRIMARY KEY NOT NULL,
        status TEXT NOT NULL,
        expected_json TEXT,
        actual_json TEXT,
        evidence TEXT
    )
    """,
)

_INDEX_STATEMENTS: tuple[str, ...] = (
    "CREATE INDEX idx_input_prices_timestamp ON input_prices(timestamp)",
    "CREATE INDEX idx_case_catalog_asset ON case_catalog(asset_id)",
    "CREATE INDEX idx_case_catalog_benchmark ON case_catalog(benchmark_case_id)",
    "CREATE INDEX idx_position_weights_timestamp ON position_weights(timestamp)",
    "CREATE INDEX idx_holdings_asset ON holdings(asset_id)",
    "CREATE INDEX idx_holdings_timestamp ON holdings(timestamp)",
    "CREATE INDEX idx_equity_curves_timestamp ON equity_curves(timestamp)",
    "CREATE INDEX idx_rebalance_targets_timestamp ON rebalance_targets(timestamp)",
    "CREATE INDEX idx_fills_timestamp ON fills(timestamp)",
    "CREATE INDEX idx_fills_asset ON fills(asset_id)",
)


def _create_schema(conn: sqlite3.Connection) -> None:
    for statement in _SCHEMA_STATEMENTS:
        conn.execute(statement)
    for statement in _INDEX_STATEMENTS:
        conn.execute(statement)


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = DELETE")
    conn.execute("PRAGMA synchronous = FULL")
    return conn


def _iter_table(conn: sqlite3.Connection, table: str) -> Iterator[sqlite3.Row]:
    cursor = conn.execute(f"SELECT * FROM {_quote_ident(table)} ORDER BY rowid")
    yield from cursor


# ---------------------------------------------------------------------------
# Canonical loaders
# ---------------------------------------------------------------------------


def _load_assets(conn: sqlite3.Connection, symbols: Sequence[str], currency: str) -> None:
    for symbol in symbols:
        conn.execute(
            "INSERT INTO assets (asset_id, symbol, currency, source, calendar, price_basis) VALUES (?, ?, ?, ?, ?, ?)",
            (
                symbol,
                symbol,
                currency,
                DEFAULT_PRICE_SOURCE,
                VALUATION_CALENDAR,
                DEFAULT_PRICE_BASIS,
            ),
        )


def _load_cases(
    conn: sqlite3.Connection,
    *,
    strategy_id: str,
    revision: str,
    currency: str,
) -> tuple[dict[str, dict[str, Any]], int, int, dict[str, int], int]:
    catalog_rows = list(_iter_table(conn, "source_case_catalog"))
    summary: dict[str, sqlite3.Row] = {}
    for row in _iter_table(conn, "source_performance_summary"):
        summary[str(row["case_id"])] = row

    cases: dict[str, dict[str, Any]] = {}
    kinds: dict[str, int] = {}
    base_cases = 0
    calibrated = 0
    for row in catalog_rows:
        case_id = str(row["case_id"])
        if not case_id:
            raise ArchiveBuildError("case_catalog contains an empty case_id")
        if case_id in cases:
            raise ArchiveBuildError(f"duplicate case_id in source catalog: {case_id}")
        summary_row = summary.get(case_id)
        parameters = {
            "asset": _text_or_none(row["asset"]),
            "asset_label": _text_or_none(row["asset_label"]),
            "symbol": _text_or_none(row["symbol"]),
            "kind": _text_or_none(row["kind"]),
            "case_label": _text_or_none(row["case_label"]),
            "fixed_target": _parse_number(row["fixed_target"]),
            "base_case_id": _text_or_none(row["base_case_id"]),
            "match_for": _text_or_none(row["match_for"]),
            "is_calibrated_match": _parse_bool01(row["is_calibrated_match"]),
            "ex_post_full_sample_match": _parse_bool01(row["ex_post_full_sample_match"]),
            "desired_exposure": _parse_number(row["desired_exposure"]),
            "calibration_target": _parse_number(row["calibration_target"]),
            "calibration_achieved": _parse_number(row["calibration_achieved"]),
            "calibration_difference": _parse_number(row["calibration_difference"]),
            "calibration_achieved_run": _parse_number(row["calibration_achieved_run"]),
            "achieved_exposure_gap_vs_desired": _parse_number(
                row["achieved_exposure_gap_vs_desired"]
            ),
        }
        symbol = _text_or_none(row["symbol"]) or _text_or_none(row["asset"])
        base_case_id = _text_or_none(row["base_case_id"])
        is_calibrated = int(parameters["is_calibrated_match"] or 0)
        if is_calibrated:
            calibrated += 1
        else:
            base_cases += 1
        kinds[str(row["kind"])] = kinds.get(str(row["kind"]), 0) + 1
        conn.execute(
            "INSERT INTO case_catalog "
            "(case_id, strategy_id, revision, label, parameters_json, start_date, end_date, "
            " currency, asset_id, benchmark_case_id, case_kind, case_index) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                case_id,
                strategy_id,
                revision,
                _text_or_none(row["case_label"]),
                _json_text(parameters),
                _text_or_none(summary_row["start_date"]) if summary_row is not None else None,
                _text_or_none(summary_row["end_date"]) if summary_row is not None else None,
                currency,
                symbol,
                base_case_id,
                _text_or_none(row["kind"]),
                _parse_int(row["case_index"]),
            ),
        )
        cases[case_id] = {
            "case_id": case_id,
            "kind": str(row["kind"]),
            "asset_id": symbol,
            "base_case_id": base_case_id,
            "is_calibrated_match": is_calibrated,
        }
    return cases, base_cases, calibrated, kinds, len(summary)


def _load_performance(conn: sqlite3.Connection) -> int:
    columns = [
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
        "sortino",
        "avg_target_exposure",
        "annualized_turnover",
        "annualized_turnover_ex_initial",
        "avg_monthly_turnover",
        "gross_traded_notional",
        "buy_notional",
        "sell_notional",
        "fee_total",
        "slippage_total",
        "initial_trade_notional",
        "annualized_cost_drag",
        "cost_bps_of_traded_notional",
        "days_at_lower_bound",
        "trade_count",
        "buy_count",
        "sell_count",
        "turnover_includes_initial_trade",
    ]
    placeholders = ", ".join("?" for _ in columns)
    sql = f"INSERT INTO performance_metrics ({', '.join(columns)}) VALUES ({placeholders})"
    count = 0
    buffer: list[tuple[Any, ...]] = []
    for row in _iter_table(conn, "source_performance_summary"):
        values: list[Any] = [str(row["case_id"])]
        for name in _PERFORMANCE_CORE:
            source_name = "annualized_turnover" if name == "turnover" else name
            values.append(_parse_number(row[source_name]))
        for name in _PERFORMANCE_EXTRA_FLOAT:
            values.append(_parse_number(row[name]))
        for name in _PERFORMANCE_EXTRA_INT:
            values.append(
                _parse_bool01(row[name])
                if name == "turnover_includes_initial_trade"
                else _parse_int(row[name])
            )
        buffer.append(tuple(values))
        count += 1
        if len(buffer) >= CHUNK_SIZE:
            conn.executemany(sql, buffer)
            buffer.clear()
    if buffer:
        conn.executemany(sql, buffer)
    return count


def _load_positions_and_equity(
    conn: sqlite3.Connection,
    *,
    initial_nav: float,
    external_flow: float | None,
) -> dict[str, int]:
    position_sql = (
        "INSERT INTO position_weights "
        "(case_id, timestamp, equity, cash, target_weight, actual_weight, price, quantity) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
    )
    holdings_sql = (
        "INSERT INTO holdings "
        "(case_id, timestamp, asset_id, quantity, market_value, actual_weight, target_weight, price) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
    )
    equity_sql = (
        "INSERT INTO equity_curves (case_id, timestamp, equity, performance_index, external_flow) "
        "VALUES (?, ?, ?, ?, ?)"
    )
    position_buffer: list[tuple[Any, ...]] = []
    holdings_buffer: list[tuple[Any, ...]] = []
    equity_buffer: list[tuple[Any, ...]] = []
    positions = 0
    for row in _iter_table(conn, "source_position_weights"):
        case_id = str(row["case_id"])
        timestamp = str(row["timestamp"])
        equity = _parse_number(row["equity"])
        if equity is None:
            raise ArchiveBuildError(f"position row {case_id}@{timestamp} has no equity")
        cash = _parse_number(row["cash"])
        target_weight = _parse_number(row["target_weight"])
        actual_weight = _parse_number(row["actual_weight"])
        price = _parse_number(row["price"])
        quantity = _parse_number(row["quantity"])
        symbol = _text_or_none(row["symbol"]) or _text_or_none(row["asset"])
        if symbol is None:
            raise ArchiveBuildError(f"position row {case_id}@{timestamp} has no symbol")
        market_value = None
        if quantity is not None and price is not None:
            market_value = quantity * price
        position_buffer.append(
            (case_id, timestamp, equity, cash, target_weight, actual_weight, price, quantity)
        )
        holdings_buffer.append(
            (case_id, timestamp, symbol, quantity, market_value, actual_weight, target_weight, price)
        )
        equity_buffer.append(
            (case_id, timestamp, equity, equity * 100.0 / initial_nav, external_flow)
        )
        positions += 1
        if len(position_buffer) >= CHUNK_SIZE:
            conn.executemany(position_sql, position_buffer)
            conn.executemany(holdings_sql, holdings_buffer)
            conn.executemany(equity_sql, equity_buffer)
            position_buffer.clear()
            holdings_buffer.clear()
            equity_buffer.clear()
    if position_buffer:
        conn.executemany(position_sql, position_buffer)
        conn.executemany(holdings_sql, holdings_buffer)
        conn.executemany(equity_sql, equity_buffer)
    return {
        "position_weights": positions,
        "holdings": positions,
        "equity_daily": positions,
    }


def _load_rebalance_targets(conn: sqlite3.Connection) -> int:
    sql = (
        "INSERT INTO rebalance_targets "
        "(case_id, decision_id, timestamp, prior_ref_close, close, sampled_return, "
        " previous_target, new_target, pretrade_weight, trigger_type, target_change) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
    )
    buffers: dict[str, list[tuple[Any, ...]]] = {}
    counters: dict[str, int] = {}
    total = 0
    for row in _iter_table(conn, "source_rebalance_targets"):
        case_id = str(row["case_id"])
        index = counters.get(case_id, 0) + 1
        counters[case_id] = index
        decision_id = f"{case_id}:D{index:05d}"
        values = (
            case_id,
            decision_id,
            str(row["timestamp"]),
            _parse_number(row["prior_ref_close"]),
            _parse_number(row["close"]),
            _parse_number(row["sampled_return"]),
            _parse_number(row["previous_target"]),
            _parse_number(row["new_target"]),
            _parse_number(row["pretrade_weight"]),
            _text_or_none(row["trigger_type"]),
            _parse_number(row["target_change"]),
        )
        buffers.setdefault(case_id, []).append(values)
        total += 1
        if len(buffers[case_id]) >= CHUNK_SIZE:
            conn.executemany(sql, buffers[case_id])
            buffers[case_id].clear()
    for values in buffers.values():
        if values:
            conn.executemany(sql, values)
    return total


def _load_fills(conn: sqlite3.Connection) -> int:
    sql = (
        "INSERT INTO fills "
        "(case_id, fill_id, timestamp, asset_id, side, quantity, reference_price, "
        " fill_price, notional, fee, slippage, cost) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
    )
    buffers: dict[str, list[tuple[Any, ...]]] = {}
    counters: dict[str, int] = {}
    total = 0
    for row in _iter_table(conn, "source_fills"):
        case_id = str(row["case_id"])
        index = counters.get(case_id, 0) + 1
        counters[case_id] = index
        symbol = _text_or_none(row["symbol"]) or _text_or_none(row["asset"])
        if symbol is None:
            raise ArchiveBuildError(f"fill for {case_id} has no symbol")
        values = (
            case_id,
            f"{case_id}:F{index:06d}",
            str(row["timestamp"]),
            symbol,
            _text_or_none(row["side"]),
            _parse_number(row["quantity"]),
            _parse_number(row["reference_price"]),
            _parse_number(row["fill_price"]),
            _parse_number(row["notional"]),
            _parse_number(row["fee"]),
            _parse_number(row["slippage"]),
            _parse_number(row["cost"]),
        )
        buffers.setdefault(case_id, []).append(values)
        total += 1
        if len(buffers[case_id]) >= CHUNK_SIZE:
            conn.executemany(sql, buffers[case_id])
            buffers[case_id].clear()
    for values in buffers.values():
        if values:
            conn.executemany(sql, values)
    return total


def _insert_prestart_rows(
    conn: sqlite3.Connection,
    *,
    initial_nav: float,
    external_flow: float | None,
) -> tuple[int, dict[str, Any]]:
    cursor = conn.execute(
        """
        WITH ranked AS (
            SELECT case_id, timestamp,
                   ROW_NUMBER() OVER (PARTITION BY case_id ORDER BY timestamp) AS rank
            FROM equity_curves
        )
        SELECT case_id,
               MAX(CASE WHEN rank = 1 THEN timestamp END) AS first_ts,
               MAX(CASE WHEN rank = 2 THEN timestamp END) AS second_ts
        FROM ranked
        GROUP BY case_id
        ORDER BY case_id
        """
    )
    rows = list(cursor)
    if not rows:
        raise ArchiveBuildError("no equity observations found; cannot anchor a pre-start reference")
    insert_sql = (
        "INSERT INTO equity_curves (case_id, timestamp, equity, performance_index, external_flow) "
        "VALUES (?, ?, ?, ?, ?)"
    )
    payload: list[tuple[Any, ...]] = []
    prestart_by_case: dict[str, str] = {}
    for row in rows:
        case_id = str(row["case_id"])
        first_ts = str(row["first_ts"])
        second_ts = str(row["second_ts"]) if row["second_ts"] is not None else None
        prestart = _prestart_timestamp(first_ts, second_ts)
        if prestart >= first_ts:
            raise ArchiveBuildError(f"pre-start timestamp is not before the first observation for {case_id}")
        payload.append((case_id, prestart, initial_nav, 100.0, external_flow))
        prestart_by_case[case_id] = prestart
    conn.executemany(insert_sql, payload)
    return len(payload), prestart_by_case


# ---------------------------------------------------------------------------
# Verification checks
# ---------------------------------------------------------------------------


def _check(check_id: str, ok: bool, expected: Any, actual: Any, evidence: str) -> dict[str, Any]:
    return {
        "check_id": check_id,
        "status": "pass" if ok else "fail",
        "expected": expected,
        "actual": actual,
        "evidence": evidence,
    }


def _not_applicable(check_id: str, reason: str) -> dict[str, Any]:
    return {
        "check_id": check_id,
        "status": "not_applicable",
        "expected": None,
        "actual": None,
        "evidence": reason,
    }


def _scalar(conn: sqlite3.Connection, sql: str, params: Sequence[Any] = ()) -> Any:
    row = conn.execute(sql, params).fetchone()
    return None if row is None else row[0]


def _build_wide_reference(conn: sqlite3.Connection) -> int:
    conn.execute(
        "CREATE TEMP TABLE wide_equity_ref (case_id TEXT NOT NULL, timestamp TEXT NOT NULL, equity REAL, PRIMARY KEY (case_id, timestamp))"
    )
    sql = "INSERT INTO wide_equity_ref (case_id, timestamp, equity) VALUES (?, ?, ?)"
    buffer: list[tuple[Any, ...]] = []
    total = 0
    header_row = conn.execute("SELECT * FROM source_equity_curves LIMIT 1").fetchone()
    if header_row is None:
        return 0
    case_columns = [name for name in header_row.keys() if name != "timestamp"]
    for row in _iter_table(conn, "source_equity_curves"):
        timestamp = str(row["timestamp"])
        for case_id in case_columns:
            buffer.append((case_id, timestamp, _parse_number(row[case_id])))
            total += 1
        if len(buffer) >= CHUNK_SIZE:
            conn.executemany(sql, buffer)
            buffer.clear()
    if buffer:
        conn.executemany(sql, buffer)
    return total


def _canonical_checks(
    conn: sqlite3.Connection,
    *,
    initial_nav: float,
    expected: Mapping[str, int],
    source_tables: Mapping[str, SourceTableInfo],
    case_count: int,
    prestart_count: int,
    prestart_by_case: Mapping[str, str],
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []

    user_version = conn.execute("PRAGMA user_version").fetchone()[0]
    checks.append(
        _check(
            "migration:schema_version",
            user_version == SCHEMA_VERSION,
            {"user_version": SCHEMA_VERSION},
            {"user_version": user_version},
            "SQLite user_version pins the physical schema version.",
        )
    )

    actual_source_rows = {
        info.table: _scalar(conn, f"SELECT COUNT(*) FROM {_quote_ident(info.table)}")
        for info in source_tables.values()
    }
    expected_source_rows = {info.table: info.rows for info in source_tables.values()}
    checks.append(
        _check(
            "migration:source_table_rows",
            actual_source_rows == expected_source_rows,
            expected_source_rows,
            actual_source_rows,
            "Every source table row count equals the number of CSV data rows read.",
        )
    )

    canonical_actual = {
        "case_catalog": _scalar(conn, "SELECT COUNT(*) FROM case_catalog"),
        "position_weights": _scalar(conn, "SELECT COUNT(*) FROM position_weights"),
        "holdings": _scalar(conn, "SELECT COUNT(*) FROM holdings"),
        "equity_curves": _scalar(conn, "SELECT COUNT(*) FROM equity_curves"),
        "rebalance_targets": _scalar(conn, "SELECT COUNT(*) FROM rebalance_targets"),
        "fills": _scalar(conn, "SELECT COUNT(*) FROM fills"),
        "performance_metrics": _scalar(conn, "SELECT COUNT(*) FROM performance_metrics"),
        "input_prices": _scalar(conn, "SELECT COUNT(*) FROM input_prices"),
        "assets": _scalar(conn, "SELECT COUNT(*) FROM assets"),
    }
    expected_canonical = dict(expected)
    expected_canonical["equity_curves"] = (
        expected_canonical.get("equity_curves", 0) + prestart_count
    )
    checks.append(
        _check(
            "migration:canonical_counts",
            canonical_actual == expected_canonical,
            expected_canonical,
            canonical_actual,
            "Canonical row counts match source-derived expectations; equity_curves includes one pre-start row per case.",
        )
    )

    unique_cases = _scalar(conn, "SELECT COUNT(DISTINCT case_id) FROM case_catalog")
    checks.append(
        _check(
            "migration:case_identity",
            unique_cases == case_count and case_count == expected_canonical["case_catalog"],
            {"unique_cases": case_count, "catalog_rows": expected_canonical["case_catalog"]},
            {"unique_cases": unique_cases, "catalog_rows": canonical_actual["case_catalog"]},
            "All source cases are preserved with a unique stable case_id.",
        )
    )

    fk_violations = [tuple(row) for row in conn.execute("PRAGMA foreign_key_check")]
    checks.append(
        _check(
            "migration:foreign_key_check",
            not fk_violations,
            [],
            fk_violations[:20],
            "PRAGMA foreign_key_check returned no rows (bounded sample if any).",
        )
    )
    integrity = _scalar(conn, "PRAGMA integrity_check")
    checks.append(
        _check(
            "migration:integrity_check",
            integrity == "ok",
            "ok",
            integrity,
            "PRAGMA integrity_check on the transactional database before commit.",
        )
    )

    conn.execute(
        "CREATE TEMP TABLE prestart_ref (case_id TEXT NOT NULL PRIMARY KEY, timestamp TEXT NOT NULL)"
    )
    conn.executemany(
        "INSERT INTO prestart_ref (case_id, timestamp) VALUES (?, ?)",
        sorted(prestart_by_case.items()),
    )
    prestart_rows = conn.execute(
        "SELECT e.case_id, e.timestamp, e.equity, e.performance_index, e.external_flow "
        "FROM equity_curves e JOIN prestart_ref r USING (case_id) "
        "WHERE e.timestamp = r.timestamp ORDER BY e.case_id"
    ).fetchall()
    prestart_ok = (
        len(prestart_rows) == prestart_count
        and all(str(row["timestamp"]) == prestart_by_case.get(str(row["case_id"])) for row in prestart_rows)
        and all(row["equity"] == initial_nav for row in prestart_rows)
        and all(row["performance_index"] == 100.0 for row in prestart_rows)
        and all(row["external_flow"] is None for row in prestart_rows)
    )
    checks.append(
        _check(
            "migration:prestart_reference",
            prestart_ok,
            {
                "rows": prestart_count,
                "equity": initial_nav,
                "performance_index": 100.0,
                "timestamp_rule": "first - (second - first)",
            },
            {
                "rows": len(prestart_rows),
                "sample": [
                    {"case_id": str(row["case_id"]), "timestamp": str(row["timestamp"])}
                    for row in prestart_rows[:3]
                ],
            },
            "Initial NAV/performance anchor mirrors Runtime's pre-start reference.",
        )
    )

    max_perf_error = _scalar(
        conn,
        "SELECT MAX(ABS(performance_index - equity * 100.0 / ?)) FROM equity_curves",
        (initial_nav,),
    )
    checks.append(
        _check(
            "migration:performance_index_basis",
            max_perf_error is not None and max_perf_error <= 1e-9,
            {"formula": "equity / initial_nav * 100", "tolerance": 1e-9},
            {"max_abs_error": max_perf_error},
            "performance_index is derived from NAV with the source initial NAV; no rounding applied.",
        )
    )

    wide_rows = _build_wide_reference(conn)
    join_row = conn.execute(
        "SELECT COUNT(*), MAX(ABS(e.equity - w.equity)) "
        "FROM equity_curves e JOIN wide_equity_ref w USING (case_id, timestamp) "
        "WHERE NOT EXISTS ("
        "  SELECT 1 FROM prestart_ref r "
        "  WHERE r.case_id = e.case_id AND r.timestamp = e.timestamp"
        ")"
    ).fetchone()
    matched = int(join_row[0]) if join_row is not None else 0
    max_diff = join_row[1] if join_row is not None else None
    daily_expected = expected_canonical["equity_curves"] - prestart_count
    checks.append(
        _check(
            "migration:equity_matches_source_wide",
            matched == daily_expected and (max_diff is None or max_diff <= 1e-6),
            {"matched_rows": daily_expected, "tolerance": 1e-6},
            {"matched_rows": matched, "wide_long_rows": wide_rows, "max_abs_diff": max_diff},
            "Every canonical daily equity row matches the wide source equity reference.",
        )
    )

    cost_row = conn.execute(
        "SELECT COUNT(*), MAX(ABS(f.cost_sum - p.cost_total)) FROM "
        "(SELECT case_id, SUM(cost) AS cost_sum FROM fills GROUP BY case_id) f "
        "JOIN performance_metrics p USING (case_id)"
    ).fetchone()
    cost_ok = cost_row is not None and (
        cost_row[1] is None or cost_row[1] <= 1e-6
    ) and int(cost_row[0]) == case_count
    checks.append(
        _check(
            "migration:cost_reconciliation",
            cost_ok,
            {"cases": case_count, "tolerance": 1e-6},
            {"cases": int(cost_row[0]) if cost_row is not None else 0, "max_abs_diff": cost_row[1] if cost_row is not None else None},
            "fees plus slippage from fills reconcile to performance_metrics.cost_total.",
        )
    )

    nav_row = conn.execute(
        "SELECT COUNT(*), MAX(ABS(p.cash + h.market_value - p.equity)) "
        "FROM position_weights p JOIN holdings h USING (case_id, timestamp)"
    ).fetchone()
    checks.append(
        _check(
            "migration:nav_reconciliation",
            nav_row is not None and (nav_row[1] is None or nav_row[1] <= 1e-6 * max(1.0, initial_nav)),
            {"tolerance_abs": 1e-6 * max(1.0, initial_nav)},
            {"rows": int(nav_row[0]) if nav_row is not None else 0, "max_abs_diff": nav_row[1] if nav_row is not None else None},
            "cash plus holdings market value reconciles to NAV within the declared absolute tolerance.",
        )
    )

    calendar_rows = conn.execute(
        "SELECT asset_id, COUNT(*) AS n, MIN(timestamp) AS first_ts, MAX(timestamp) AS last_ts "
        "FROM input_prices GROUP BY asset_id ORDER BY asset_id"
    ).fetchall()
    calendars = [
        {"asset_id": str(row["asset_id"]), "sessions": int(row["n"]), "first": str(row["first_ts"]), "last": str(row["last_ts"])}
        for row in calendar_rows
    ]
    signatures = {(row["sessions"], row["first"], row["last"]) for row in calendars}
    checks.append(
        _check(
            "migration:input_calendar",
            len(signatures) == 1,
            {"asset_count": len(calendars), "identical_calendar": True},
            {"asset_count": len(calendars), "calendars": calendars},
            "All input assets share one execution/valuation calendar.",
        )
    )

    # Index presence is part of the query contract.
    index_names = {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'idx_%'"
        )
    }
    expected_indexes = {
        "idx_input_prices_timestamp",
        "idx_case_catalog_asset",
        "idx_case_catalog_benchmark",
        "idx_position_weights_timestamp",
        "idx_holdings_asset",
        "idx_holdings_timestamp",
        "idx_equity_curves_timestamp",
        "idx_rebalance_targets_timestamp",
        "idx_fills_timestamp",
        "idx_fills_asset",
    }
    checks.append(
        _check(
            "migration:indexes",
            expected_indexes.issubset(index_names),
            sorted(expected_indexes),
            sorted(index_names),
            "Case/date and asset lookup indexes required by the contract exist.",
        )
    )

    return checks


# ---------------------------------------------------------------------------
# Staging marker / atomicity
# ---------------------------------------------------------------------------


def _read_marker(staging_dir: Path) -> dict[str, Any] | None:
    marker = staging_dir / "staging.json"
    if not marker.is_file():
        return None
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ArchiveConflictError(f"staging marker is unreadable: {marker}") from exc
    if not isinstance(data, dict):
        raise ArchiveConflictError(f"staging marker is not a JSON object: {marker}")
    return data


def _write_marker(staging_dir: Path, payload: Mapping[str, Any]) -> None:
    _atomic_write_json(staging_dir / "staging.json", payload)


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"
    temporary = path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex}")
    try:
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink(missing_ok=True)


def _verify_closed_database(path: Path, expected_counts: Mapping[str, int]) -> list[dict[str, Any]]:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        checks: list[dict[str, Any]] = []
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        checks.append(
            _check(
                "migration:closed_integrity_check",
                integrity == "ok",
                "ok",
                integrity,
                "integrity_check ran after the writer closed the final file.",
            )
        )
        violations = [tuple(row) for row in conn.execute("PRAGMA foreign_key_check")]
        checks.append(
            _check(
                "migration:closed_foreign_key_check",
                not violations,
                [],
                violations[:20],
                "foreign_key_check ran after the writer closed the final file.",
            )
        )
        actual = {
            name: conn.execute(f"SELECT COUNT(*) FROM {_quote_ident(name)}").fetchone()[0]
            for name in expected_counts
        }
        checks.append(
            _check(
                "migration:closed_counts",
                dict(actual) == dict(expected_counts),
                dict(expected_counts),
                actual,
                "Canonical row counts re-read from the closed database file.",
            )
        )
        return checks
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Manifest / verification documents
# ---------------------------------------------------------------------------


def _source_config(manifest: Mapping[str, Any]) -> dict[str, Any]:
    config = manifest.get("config")
    if not isinstance(config, Mapping):
        raise ArchiveBuildError("source manifest has no config object")
    return dict(config)


def _initial_nav(manifest: Mapping[str, Any]) -> tuple[float, str]:
    config = _source_config(manifest)
    value = _parse_number(config.get("initial_cash_usd"))
    if value is None or value <= 0:
        raise ArchiveBuildError("source manifest config.initial_cash_usd must be positive")
    currency = str(config.get("currency") or "USD")
    return value, currency


def _explicit_external_flow(manifest: Mapping[str, Any]) -> tuple[float | None, str]:
    config = _source_config(manifest)
    flows = config.get("external_cash_flows")
    if isinstance(flows, (int, float)) and not isinstance(flows, bool) and float(flows) == 0.0:
        return 0.0, "explicit_zero"
    if flows in (None, "", []):
        return None, "null_not_applicable"
    return None, f"unrecognised_external_cash_flows:{_json_text(flows)[:200]}"


def _execution_block(manifest: Mapping[str, Any], initial_nav: float, currency: str) -> dict[str, Any]:
    config = _source_config(manifest)
    conventions = manifest.get("conventions") if isinstance(manifest.get("conventions"), Mapping) else {}
    flow_value, flow_kind = _explicit_external_flow(manifest)
    return {
        "requested_start": config.get("start_date"),
        "requested_end": config.get("end_date"),
        "dates_inclusive": config.get("dates_inclusive"),
        "active_sessions": config.get("active_dates"),
        "warmup": {
            "sessions": 0,
            "note": "The frozen inputs start at the first active session; no earlier warmup rows exist in the source.",
        },
        "timezone": EXCHANGE_TIMEZONE,
        "valuation_calendar": VALUATION_CALENDAR,
        "initial_nav": initial_nav,
        "currency": currency,
        "signal_timing": "same active Close",
        "fill_timing": "same active Close",
        "next_open_execution": bool(config.get("next_open_execution")) if config.get("next_open_execution") is not None else None,
        "costs": config.get("declared_costs"),
        "cash_yield": config.get("cash_yield"),
        "leverage": config.get("leverage"),
        "external_cash_flows": flow_value,
        "external_cash_flows_semantics": flow_kind,
        "metric_basis": conventions.get("ffn"),
        "equity_basis": conventions.get("equity"),
        "exposure_basis": conventions.get("exposure"),
        "cost_basis": conventions.get("cost_total"),
        "environment": manifest.get("environment"),
        "migration_environment": {
            "python": sys.version.split()[0],
            "sqlite": sqlite3.sqlite_version,
            "platform": sys.platform,
            "migration_builder": f"{BUILDER}@{BUILDER_VERSION}",
            "contract_version": CONTRACT_VERSION,
            "schema_version": SCHEMA_VERSION,
        },
        "prestart_reference": {
            "method": (
                "Runtime._pre_start_timestamp: first active timestamp minus the delta "
                "between the first and second active timestamps"
            ),
            "performance_index": "equity / initial_nav * 100 (initial 100 at the pre-start reference)",
            "equity": "initial_nav at the pre-start reference",
            "external_flow": flow_value,
        },
    }


def _source_inputs(
    source_manifest: Mapping[str, Any],
    source_files: Mapping[str, Mapping[str, Any]],
    source_tables: Mapping[str, SourceTableInfo],
) -> dict[str, Any]:
    manifest_inputs = source_manifest.get("inputs")
    files: list[dict[str, Any]] = []
    symbols: list[str] = []
    total_rows = 0
    for item in manifest_inputs or []:
        if not isinstance(item, Mapping):
            continue
        symbol = str(item.get("symbol") or "")
        snapshot_path = f"source_snapshot/{symbol}.csv"
        meta = source_files.get(snapshot_path)
        if not symbol or meta is None:
            continue
        table_info = source_tables.get(snapshot_path)
        symbols.append(symbol)
        total_rows += int(item.get("rows") or 0)
        files.append(
            {
                "symbol": symbol,
                "asset": item.get("asset"),
                "label": item.get("label"),
                "path": snapshot_path,
                "sha256": meta["sha256"],
                "bytes": meta["bytes"],
                "rows": table_info.rows if table_info is not None else item.get("rows"),
                "columns": len(table_info.header) if table_info is not None else item.get("columns"),
                "coverage_start": item.get("coverage_start"),
                "coverage_end": item.get("coverage_end"),
            }
        )
    snapshot = source_manifest.get("source_snapshot")
    return {
        "source": "Yahoo Finance via yfinance.download; frozen CSV snapshot copied byte-for-byte",
        "snapshot_directory": snapshot.get("snapshot_directory") if isinstance(snapshot, Mapping) else None,
        "profile_of_source": "LITE CSV archive",
        "symbols": symbols,
        "coverage": {
            "start": (source_manifest.get("config") or {}).get("start_date"),
            "end": (source_manifest.get("config") or {}).get("end_date"),
            "sessions": (source_manifest.get("config") or {}).get("active_dates"),
        },
        "rows": total_rows,
        "files": files,
        "actions_preserved": True,
        "byte_for_byte_snapshot": True,
    }


def _lineage_block(state: BuildState) -> dict[str, Any]:
    git = state.source_manifest.get("git") if isinstance(state.source_manifest.get("git"), Mapping) else {}
    return {
        "kind": "migration",
        "strategy_reexecuted": False,
        "source_run_id": str(state.source_manifest.get("run_id")),
        "source_run_directory": str(state.source_manifest.get("run_directory")),
        "source_profile": "LITE CSV archive",
        "source_manifest_sha256": state.source_files["manifest.json"]["sha256"],
        "source_verification_sha256": state.source_files["verification.json"]["sha256"],
        "source_provenance_sha256": state.source_files["source_snapshot/provenance.json"]["sha256"],
        "source_file_hashes": {
            path: meta["sha256"] for path, meta in sorted(state.source_files.items())
        },
        "source_files": {
            path: dict(meta) for path, meta in sorted(state.source_files.items())
        },
        "dirty_code_sha256": git.get("dirty_code_sha256"),
        "git_sha": git.get("git_sha"),
        "git_branch": git.get("git_branch"),
        "git_dirty": git.get("git_dirty"),
        "migration_builder": {"module": BUILDER, "version": BUILDER_VERSION},
        "contract_version": CONTRACT_VERSION,
        "schema_version": SCHEMA_VERSION,
    }


def _cases_block(state: BuildState) -> dict[str, Any]:
    return {
        "count": state.case_count,
        "strategy_id": state.strategy_id,
        "revision": state.revision,
        "asset_count": state.asset_count,
        "case_kinds": dict(sorted(state.case_kinds.items())),
        "base_cases": state.base_cases,
        "calibrated_matches": state.calibrated_matches,
        "comparison_pairs": state.comparison_pairs,
        "ex_post_pairs": state.calibrated_matches,
        "ex_post_note": (
            "Full-sample exposure-matched FIX cases are EX-POST comparators calibrated "
            "from realised whole-sample exposure; they are not implementable ex-ante rules."
        ),
        "catalog_location": "research.sqlite:case_catalog",
        "catalog_in_manifest": False,
        "reason_catalog_not_inlined": "72 cases are queryable from SQLite; the manifest stores counts and locators only.",
    }


def _analysis_rules_block(export_result: Mapping[str, Any] | None, comparison_pairs: int) -> dict[str, Any]:
    exporter_version = None
    conditional: dict[str, Any] = {}
    if export_result:
        exporter_version = export_result.get("exporter_version") or export_result.get("version")
        reported_rules = export_result.get("analysis_rules")
        if isinstance(reported_rules, Mapping):
            conditional = {
                key: dict(value) if isinstance(value, Mapping) else value
                for key, value in reported_rules.items()
            }
    return {
        "exporter_version": exporter_version,
        "summary": {
            "rule": "one row per case; Runtime/FFN metrics from source_performance_summary",
            "header": (
                "case_id,asset_id,strategy_label,case_kind,start_date,end_date,total_return,cagr,"
                "max_drawdown,sharpe,volatility,calmar,avg_actual_exposure,turnover,cost_total"
            ),
        },
        "comparison": {
            "rule": "source_comparative pairs; differences are left minus right; MDD difference positive is improvement",
            "pair_count": comparison_pairs,
        },
        "annual": {
            "rule": "calendar-year aggregation along each continuous case path; first-year reference is the pre-start NAV/performance anchor",
            "reference": "equity_curves pre-start row (initial NAV, performance_index=100)",
        },
        "regime": dict(BLOCKED_RULES["regime"]),
        "weakness": dict(BLOCKED_RULES["weakness"]),
        "conditional_output_reports": conditional,
        "required_outputs": {
            "manifest.json": "present",
            "verification.json": "present",
            "summary.csv": "required",
            "comparison.csv": "required",
            "annual.csv": "required",
            "regime.csv": "blocked: pending rule approval",
            "weakness_events.csv": "blocked: pending rule approval",
        },
    }


def _limitations(
    state: BuildState,
    export_result: Mapping[str, Any] | None,
    validation_result: Mapping[str, Any] | None = None,
) -> list[str]:
    result = [
        "This is a blocked staging migration (identity 20261129-0006), not an official Run; no official promotion occurred.",
        "Market regime and weakness-event analyses are blocked: no user-approved rules exist. No candidate thresholds were computed or approved.",
        "Full-sample exposure-matched fixed cases are ex-post comparators, not implementable ex-ante rules.",
        "Signals and fills share the same active Close; no next-open execution was modelled.",
        "Storage is local/durable on the host only; no independent backup or restore verification exists yet.",
        "Source Run 20261129-0005 was not re-executed; all values are read from its immutable CSV archive.",
    ]
    caveats = state.source_manifest.get("caveats")
    if isinstance(caveats, list):
        for caveat in caveats:
            text = str(caveat)
            if text and text not in result:
                result.append(text)
    if export_result and isinstance(export_result.get("limitations"), list):
        for item in export_result["limitations"]:
            text = str(item)
            if text and text not in result:
                result.append(text)
    if validation_result and isinstance(validation_result.get("limitations"), list):
        for item in validation_result["limitations"]:
            text = str(item)
            if text and text not in result:
                result.append(text)
    return result


def _artifact_entry(
    path: Path,
    *,
    relative_path: str,
    role: str,
    rows: int | None = None,
    status: str = "present",
    locator: str | None = None,
) -> dict[str, Any]:
    entry = {
        "path": relative_path,
        "bytes": path.stat().st_size,
        "sha256": _sha256_file(path),
        "rows": rows,
        "status": status,
        "role": role,
    }
    if locator:
        entry["locator"] = locator
    return entry


def _research_artifacts(
    research_dir: Path,
    *,
    export_result: Mapping[str, Any] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    reported: dict[str, Mapping[str, Any]] = {}
    artifacts_payload = export_result.get("artifacts") if export_result else None
    if isinstance(artifacts_payload, Mapping):
        for key, item in artifacts_payload.items():
            if isinstance(item, Mapping):
                reported[str(key)] = item
                if item.get("path"):
                    reported[str(item["path"])] = item
    elif isinstance(artifacts_payload, list):
        for item in artifacts_payload:
            if isinstance(item, Mapping):
                key = str(item.get("path") or "")
                if key:
                    reported[key] = item

    artifacts: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []
    if research_dir.is_dir():
        for path in sorted(p for p in research_dir.rglob("*") if p.is_file()):
            if path.name == "manifest.json" and path.parent == research_dir:
                continue
            relative = path.relative_to(research_dir).as_posix()
            info = reported.get(relative) or reported.get(str(path)) or {}
            rows = info.get("rows")
            if rows is None and path.suffix.lower() == ".csv":
                rows = _count_csv_rows(path)
            artifacts.append(
                _artifact_entry(
                    path,
                    relative_path=f"research/{relative}",
                    role="research_output",
                    rows=int(rows) if rows is not None else None,
                    status=str(info.get("status") or "present"),
                    locator=str(path),
                )
            )
    present = {entry["path"] for entry in artifacts}
    for required in ("research/summary.csv", "research/comparison.csv", "research/annual.csv"):
        checks.append(
            _check(
                f"orchestration:required_output:{required}",
                required in present,
                "present",
                "present" if required in present else "missing",
                "Contract-required FULL research output is present for this run.",
            )
        )
    return artifacts, checks


def _count_csv_rows(path: Path) -> int:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        try:
            next(reader)
        except StopIteration:
            return 0
        return sum(1 for _ in reader)


def _normalise_result(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if hasattr(value, "as_dict") and callable(value.as_dict):
        result = value.as_dict()
        return dict(result) if isinstance(result, Mapping) else {"result": result}
    if hasattr(value, "__dict__"):
        data = {key: item for key, item in vars(value).items() if not key.startswith("_")}
        if data:
            return data
    return {"result": value}


def _normalise_checks(value: Any, prefix: str) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    if isinstance(value, Mapping):
        items = value.get("checks") or []
    else:
        items = value or []
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        return checks
    for index, item in enumerate(items):
        if isinstance(item, Mapping):
            check = dict(item)
        else:
            check = {
                key: getattr(item, key)
                for key in ("check_id", "status", "expected", "actual", "evidence")
                if hasattr(item, key)
            }
        check_id = str(check.get("check_id") or f"{prefix}:{index + 1}")
        if not check_id.startswith(prefix):
            check_id = f"{prefix}:{check_id}"
        raw_status = str(check.get("status") or "unknown").lower()
        status = {
            "passed": "pass",
            "ok": "pass",
            "failed": "fail",
            "not-applicable": "not_applicable",
            "n/a": "not_applicable",
            "skipped": "not_applicable",
        }.get(raw_status, raw_status)
        checks.append(
            {
                "check_id": check_id,
                "status": status,
                "expected": check.get("expected"),
                "actual": check.get("actual"),
                "evidence": str(check.get("evidence") or ""),
            }
        )
    return checks


def _verify_rule_approvals() -> list[dict[str, Any]]:
    return [
        {
            "check_id": "orchestration:regime_rule_approval",
            "status": "not_applicable",
            "expected": "approved regime rule",
            "actual": "unapproved",
            "evidence": BLOCKED_RULES["regime"]["reason"] + " Candidate 126 sessions +/-10% was not calculated.",
        },
        {
            "check_id": "orchestration:weakness_rule_approval",
            "status": "not_applicable",
            "expected": "approved weakness-event taxonomy and thresholds",
            "actual": "unapproved",
            "evidence": BLOCKED_RULES["weakness"]["reason"],
        },
    ]


def _verification_document(
    *,
    run_id: str,
    status: str,
    checks: Sequence[Mapping[str, Any]],
    limitations: Sequence[str],
) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "contract_version": CONTRACT_VERSION,
        "status": status,
        "checks": [dict(check) for check in checks],
        "limitations": list(limitations),
    }


def _manifest_document(
    state: BuildState,
    *,
    status: str,
    artifacts: Sequence[Mapping[str, Any]],
    analysis_rules: Mapping[str, Any],
    limitations: Sequence[str],
    checks: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    failed = [check["check_id"] for check in checks if check.get("status") == "fail"]
    return {
        "contract_version": CONTRACT_VERSION,
        "profile": PROFILE,
        "schema_version": SCHEMA_VERSION,
        "run_id": state.run_id,
        "strategy_id": state.strategy_id,
        "revision": state.revision,
        "mode": "migration",
        "status": status,
        "lineage": _lineage_block(state),
        "execution": _execution_block(
            state.source_manifest, state.initial_nav, state.currency
        ),
        "inputs": _source_inputs(
            state.source_manifest, state.source_files, state.source_tables
        ),
        "cases": _cases_block(state),
        "analysis_rules": dict(analysis_rules),
        "artifacts": [dict(item) for item in artifacts],
        "limitations": list(limitations),
        "backup": {
            "status": "local_only",
            "independent_backup": False,
            "restore_verified": False,
            "locator": str(state.staging_dir),
            "note": "SQLite and source archive are retained on the local durable host only; no NAS/cloud backup exists.",
        },
        "promotion": {
            "official": False,
            "status": status,
            "reason": "Market regime and weakness-event rules are not approved; this staging migration is not an official Run.",
        },
        "failed_checks": failed,
        "verification_summary": {
            "checks": len(checks),
            "passed": sum(1 for c in checks if c.get("status") == "pass"),
            "failed": len(failed),
            "not_applicable": sum(1 for c in checks if c.get("status") == "not_applicable"),
        },
    }


# ---------------------------------------------------------------------------
# Orchestration adapters
# ---------------------------------------------------------------------------


def _load_validate() -> Any:
    from . import validate as module

    return module


def _load_export() -> Any:
    from . import export as module

    return module


def _call_validate(module: Any, source_dir: Path, db_path: Path) -> Any:
    for name in ("validate_archive", "validate", "run_validation"):
        function = getattr(module, name, None)
        if callable(function):
            return function(source_dir, db_path)
    raise ArchiveBuildError("validate module exposes no validate_archive(source_dir, db_path)")


def _call_export(module: Any, db_path: Path, output_dir: Path) -> Any:
    for name in ("export_research", "export", "run_export"):
        function = getattr(module, name, None)
        if callable(function):
            return function(db_path, output_dir)
    raise ArchiveBuildError("export module exposes no export_research(db_path, output_dir)")


def _orchestrate(
    state: BuildState,
    *,
    marker: dict[str, Any],
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], dict[str, Any] | None, list[str]]:
    """Run validation + export, then write verification/manifest.

    Returns ``(status, checks, artifacts, export_result, limitations)``.
    """

    checks: list[dict[str, Any]] = list(state.checks)
    validation_result: dict[str, Any] | None = None
    export_result: dict[str, Any] | None = None

    try:
        validate_module = _load_validate()
        validation_result = _normalise_result(
            _call_validate(validate_module, state.source_dir, state.db_path)
        )
        checks.extend(_normalise_checks(validation_result, "validation"))
        validation_status = str(validation_result.get("status") or "").lower()
        checks.append(
            _check(
                "orchestration:validation_status",
                validation_status in {"pass", "passed", "ok"},
                "pass",
                validation_status or "missing",
                "External validator result for the migrated SQLite archive.",
            )
        )
    except Exception as exc:  # noqa: BLE001 - recorded, never hidden
        checks.append(
            _check(
                "orchestration:validation_status",
                False,
                "pass",
                f"{type(exc).__name__}: {str(exc)[:2000]}",
                "Validation module failed or was unavailable.",
            )
        )
        validation_result = {"status": "fail", "error": f"{type(exc).__name__}: {str(exc)[:2000]}"}

    validation_failed = any(check.get("status") == "fail" for check in checks)

    if not validation_failed:
        try:
            export_module = _load_export()
            if state.research_dir.exists() and any(state.research_dir.iterdir()):
                raise ArchiveConflictError(
                    f"research output directory is not empty and cannot be overwritten: {state.research_dir}"
                )
            export_result = _normalise_result(
                _call_export(export_module, state.db_path, state.research_dir)
            )
            checks.extend(_normalise_checks(export_result, "export"))
            export_status = str(export_result.get("status") or "").lower()
            if export_status in {"pass", "passed", "ok", "completed"}:
                checks.append(
                    _check(
                        "orchestration:export_status",
                        True,
                        "completed",
                        export_status,
                        "External exporter completed the contract-required research outputs.",
                    )
                )
            elif export_status in {"blocked", "pending"}:
                checks.append(
                    _not_applicable(
                        "orchestration:export_status",
                        f"Exporter status {export_status}: only conditionally approved outputs are withheld; "
                        "required core outputs are checked separately.",
                    )
                )
            else:
                checks.append(
                    _check(
                        "orchestration:export_status",
                        False,
                        "completed",
                        export_status or "missing",
                        "Exporter returned an unrecognised status.",
                    )
                )
        except Exception as exc:  # noqa: BLE001
            checks.append(
                _check(
                    "orchestration:export_status",
                    False,
                    "pass",
                    f"{type(exc).__name__}: {str(exc)[:2000]}",
                    "Exporter failed or was unavailable.",
                )
            )
            export_result = {"status": "fail", "error": f"{type(exc).__name__}: {str(exc)[:2000]}"}
    else:
        checks.append(
            _not_applicable(
                "orchestration:export_status",
                "Export skipped because validation did not pass; no research output was declared.",
            )
        )

    checks.extend(_verify_rule_approvals())

    failed = any(check.get("status") == "fail" for check in checks)
    status = "failed" if failed else "blocked"
    if status == "blocked":
        checks.append(
            _check(
                "orchestration:official_promotion",
                True,
                "blocked staging only",
                "blocked staging only",
                "Blocked staging directory retained; no official Run directory or promotion was created.",
            )
        )
    else:
        checks.append(
            _not_applicable(
                "orchestration:official_promotion",
                "No promotion attempted because a check failed.",
            )
        )

    limitations = _limitations(state, export_result, validation_result)
    analysis_rules = _analysis_rules_block(export_result, state.comparison_pairs)

    state.research_dir.mkdir(parents=True, exist_ok=True)
    _, artifact_checks = _research_artifacts(
        state.research_dir, export_result=export_result
    )
    checks.extend(artifact_checks)
    if any(check.get("status") == "fail" for check in artifact_checks):
        status = "failed"

    verification_document = _verification_document(
        run_id=state.run_id, status=status, checks=checks, limitations=limitations
    )
    verification_path = state.research_dir / "verification.json"
    _atomic_write_json(verification_path, verification_document)

    # Re-hash after the final verification write so the manifest covers it.
    artifacts, _ = _research_artifacts(
        state.research_dir, export_result=export_result
    )
    database_artifact = _artifact_entry(
        state.db_path,
        relative_path="research.sqlite",
        role="raw_sqlite",
        status="present",
        locator=str(state.db_path),
    )
    database_artifact["counts"] = dict(state.canonical_counts)
    artifacts = [database_artifact, *artifacts]

    manifest = _manifest_document(
        state,
        status=status,
        artifacts=artifacts,
        analysis_rules=analysis_rules,
        limitations=limitations,
        checks=checks,
    )
    _atomic_write_json(state.research_dir / "manifest.json", manifest)

    marker = dict(marker)
    marker["status"] = status
    marker["research"] = {
        "manifest": str(state.research_dir / "manifest.json"),
        "verification": str(verification_path),
        "artifacts": len(artifacts),
    }
    marker["updated_at_utc"] = _utc_now()
    _write_marker(state.staging_dir, marker)

    return status, checks, artifacts, export_result, limitations


# ---------------------------------------------------------------------------
# Public build entry point
# ---------------------------------------------------------------------------


def _read_json_document(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ArchiveBuildError(f"cannot parse JSON document {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ArchiveBuildError(f"JSON document is not an object: {path}")
    return value


def _validate_source_identity(source_dir: Path, manifest: Mapping[str, Any]) -> tuple[str, str]:
    manifest_run_id = str(manifest.get("run_id") or "")
    if manifest_run_id and re.fullmatch(r"\d{8}-\d{4}", source_dir.name):
        if manifest_run_id != source_dir.name:
            raise ArchiveBuildError(
                f"source manifest run_id {manifest_run_id} does not match directory {source_dir.name}"
            )
    strategy_id = str(manifest.get("strategy_id") or "")
    revision = str(manifest.get("revision") or "")
    if not strategy_id or not revision:
        raise ArchiveBuildError("source manifest must declare strategy_id and revision")
    return strategy_id, revision


def _source_snapshot_check(
    manifest: Mapping[str, Any], source_files: Mapping[str, Mapping[str, Any]]
) -> dict[str, Any]:
    snapshot = manifest.get("source_snapshot")
    if not isinstance(snapshot, Mapping):
        return _not_applicable("migration:source_snapshot_manifest", "Source manifest has no source_snapshot block.")
    entries = snapshot.get("files")
    if not isinstance(entries, list) or not entries:
        return _not_applicable("migration:source_snapshot_manifest", "Source manifest lists no snapshot files.")
    mismatches: list[dict[str, Any]] = []
    checked = 0
    for item in entries:
        if not isinstance(item, Mapping):
            continue
        relative = str(item.get("archived_path") or "")
        if not relative:
            path = str(item.get("path") or "")
            relative = f"source_snapshot/{path}" if path else ""
        relative = relative.replace("\\", "/")
        marker = "/source_snapshot/"
        if marker in relative:
            relative = "source_snapshot/" + relative.split(marker, 1)[1]
        meta = source_files.get(relative)
        if meta is None:
            mismatches.append({"path": relative, "reason": "not_hashed"})
            continue
        checked += 1
        if item.get("sha256") and item["sha256"] != meta["sha256"]:
            mismatches.append(
                {"path": relative, "expected": item["sha256"], "actual": meta["sha256"]}
            )
    return _check(
        "migration:source_snapshot_manifest",
        not mismatches and checked > 0,
        {"files": checked, "mismatches": []},
        {"files": checked, "mismatches": mismatches},
        "Archived snapshot CSV hashes match the hashes declared by the source manifest.",
    )


def build_archive(
    source_dir: str | Path,
    staging_dir: str | Path | None = None,
    *,
    run_id: str = MIGRATED_RUN_ID,
    orchestrate: bool = True,
) -> ArchiveResult:
    """Build (or deterministically reuse) the blocked staging FULL archive.

    ``orchestrate=False`` builds/reuses only the SQLite database and marker; it
    is intended for mechanical tests and low-level tooling.  The default path
    validates the database, exports research outputs, and writes
    ``research/manifest.json`` plus ``research/verification.json``.
    """

    source_path = Path(source_dir).resolve()
    source_files = _discover_source_files(source_path)
    hashes = _hash_source_files(source_files)

    manifest_path = source_path / "manifest.json"
    source_manifest = _read_json_document(manifest_path)
    source_verification = _read_json_document(source_path / "verification.json")
    source_provenance = _read_json_document(source_path / "source_snapshot" / "provenance.json")
    strategy_id, revision = _validate_source_identity(source_path, source_manifest)
    initial_nav, currency = _initial_nav(source_manifest)

    if staging_dir is None:
        staging_path = source_path.parent / f".{run_id}.staging"
    else:
        staging_path = Path(staging_dir).resolve()

    fingerprint = _fingerprint(run_id, strategy_id, revision, hashes)

    if staging_path.exists():
        marker = _read_marker(staging_path)
        if marker is None:
            if any(staging_path.iterdir()):
                raise ArchiveConflictError(
                    f"staging directory exists without a marker and will not be overwritten: {staging_path}"
                )
        else:
            same = (
                marker.get("fingerprint") == fingerprint
                and marker.get("run_id") == run_id
                and marker.get("strategy_id") == strategy_id
                and marker.get("revision") == revision
            )
            if not same:
                raise ArchiveConflictError(
                    f"staging directory belongs to a different build fingerprint: {staging_path}"
                )
            db_path = staging_path / "research.sqlite"
            if not db_path.is_file():
                raise ArchiveConflictError(f"staging marker exists but research.sqlite is missing: {db_path}")
            actual_hash = _sha256_file(db_path)
            expected_hash = (marker.get("database") or {}).get("sha256")
            if expected_hash and actual_hash != expected_hash:
                raise ArchiveConflictError(
                    f"staging research.sqlite hash does not match its marker: {db_path}"
                )
            research_dir = staging_path / "research"
            if orchestrate:
                manifest_file = research_dir / "manifest.json"
                verification_file = research_dir / "verification.json"
                if manifest_file.is_file() and verification_file.is_file():
                    return _reused_result(staging_path, db_path, research_dir, marker, fingerprint)
                raise ArchiveConflictError(
                    "staging directory has a matching database but no completed research documents; "
                    f"refusing to overwrite: {staging_path}"
                )
            return _reused_db_result(staging_path, db_path, research_dir, marker, fingerprint)

    staging_path.mkdir(parents=True, exist_ok=True)
    database_path = staging_path / "research.sqlite"
    if database_path.exists():
        raise ArchiveConflictError(
            f"final database already exists in staging and will not be overwritten: {database_path}"
        )
    research_dir = staging_path / "research"

    temporary_database = staging_path / f".research.sqlite.tmp-{uuid.uuid4().hex}"
    source_tables: dict[str, SourceTableInfo] = {}
    canonical_counts: dict[str, int] = {}
    checks: list[dict[str, Any]] = []
    prestart_by_case: dict[str, str] = {}
    prestart_count = 0
    case_count = 0
    case_kinds: dict[str, int] = {}
    base_cases = 0
    calibrated_matches = 0
    comparison_pairs = 0
    asset_count = 0

    try:
        conn = _connect(temporary_database)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("PRAGMA defer_foreign_keys = ON")
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            _create_schema(conn)

            # Raw source tables are loaded first; canonical rows are derived
            # from those exact strings rather than from a second CSV parse.
            for item in source_files:
                if item.role == "raw_csv":
                    source_tables[item.relative_path] = _load_source_table(
                        conn, item, hashes
                    )

            symbols = sorted(
                item.path.stem for item in source_files if item.role == "snapshot_price"
            )
            asset_count = len(symbols)
            _load_assets(conn, symbols, currency)
            for item in source_files:
                if item.role != "snapshot_price":
                    continue
                source_tables[item.relative_path] = _load_snapshot_table(
                    conn,
                    item,
                    hashes,
                    asset_id=item.path.stem,
                )

            (
                cases,
                base_cases,
                calibrated_matches,
                case_kinds,
                _summary_count,
            ) = _load_cases(
                conn,
                strategy_id=strategy_id,
                revision=revision,
                currency=currency,
            )
            case_count = len(cases)
            comparison_pairs = _scalar(conn, "SELECT COUNT(*) FROM source_comparative") or 0
            performance_count = _load_performance(conn)
            flow_value, _flow_kind = _explicit_external_flow(source_manifest)
            position_counts = _load_positions_and_equity(
                conn,
                initial_nav=initial_nav,
                external_flow=flow_value,
            )
            rebalance_count = _load_rebalance_targets(conn)
            fill_count = _load_fills(conn)
            prestart_count, prestart_by_case = _insert_prestart_rows(
                conn,
                initial_nav=initial_nav,
                external_flow=flow_value,
            )

            expected_counts = {
                "case_catalog": case_count,
                "position_weights": position_counts["position_weights"],
                "holdings": position_counts["holdings"],
                "equity_curves": position_counts["equity_daily"] + prestart_count,
                "rebalance_targets": rebalance_count,
                "fills": fill_count,
                "performance_metrics": performance_count,
                "input_prices": sum(
                    info.rows
                    for info in source_tables.values()
                    if info.role == "snapshot_price"
                ),
                "assets": asset_count,
            }
            canonical_counts = dict(expected_counts)

            # Source document metadata is inserted before checks so that the
            # verification table can record the migration identity.
            metadata = _build_metadata(
                run_id=run_id,
                strategy_id=strategy_id,
                revision=revision,
                source_manifest=source_manifest,
                source_verification=source_verification,
                source_provenance=source_provenance,
                source_files=hashes,
                source_tables=source_tables,
                counts=expected_counts,
                initial_nav=initial_nav,
                currency=currency,
                fingerprint=fingerprint,
                comparison_pairs=comparison_pairs,
                base_cases=base_cases,
                calibrated_matches=calibrated_matches,
            )
            for key, value in metadata.items():
                conn.execute(
                    "INSERT INTO run_metadata (key, value_json) VALUES (?, ?)", (key, value)
                )

            checks = _canonical_checks(
                conn,
                initial_nav=initial_nav,
                expected={
                    "case_catalog": case_count,
                    "position_weights": position_counts["position_weights"],
                    "holdings": position_counts["holdings"],
                    "equity_curves": position_counts["equity_daily"],
                    "rebalance_targets": rebalance_count,
                    "fills": fill_count,
                    "performance_metrics": performance_count,
                    "input_prices": expected_counts["input_prices"],
                    "assets": asset_count,
                },
                source_tables=source_tables,
                case_count=case_count,
                prestart_count=prestart_count,
                prestart_by_case=prestart_by_case,
            )
            checks.append(_source_snapshot_check(source_manifest, hashes))

            # Re-hash the source while the transaction is still open; any
            # mutation is a hard failure.
            rehashed = _hash_source_files(source_files)
            stable = all(
                rehashed[path]["sha256"] == hashes[path]["sha256"]
                for path in hashes
            )
            checks.append(
                _check(
                    "migration:source_bytes_immutable",
                    stable,
                    {path: meta["sha256"] for path, meta in hashes.items()},
                    {path: meta["sha256"] for path, meta in rehashed.items()},
                    "Source files were re-hashed during the build; original bytes are unchanged.",
                )
            )

            failed = [check for check in checks if check["status"] == "fail"]
            _insert_verification_rows(conn, checks)
            if failed:
                raise ArchiveBuildError(
                    "pre-commit verification failed: "
                    + ", ".join(str(check["check_id"]) for check in failed[:10])
                )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

        closed_checks = _verify_closed_database(
            temporary_database,
            {
                "case_catalog": case_count,
                "position_weights": position_counts["position_weights"],
                "holdings": position_counts["holdings"],
                "equity_curves": position_counts["equity_daily"] + prestart_count,
                "rebalance_targets": rebalance_count,
                "fills": fill_count,
                "performance_metrics": performance_count,
                "input_prices": expected_counts["input_prices"],
                "assets": asset_count,
            },
        )
        checks.extend(closed_checks)
        if any(check["status"] == "fail" for check in closed_checks):
            raise ArchiveBuildError(
                "closed-file verification failed: "
                + ", ".join(
                    str(check["check_id"])
                    for check in closed_checks
                    if check["status"] == "fail"
                )
            )

        if database_path.exists():
            raise ArchiveConflictError(
                f"refusing to overwrite an existing database: {database_path}"
            )
        os.replace(temporary_database, database_path)
        db_sha256 = _sha256_file(database_path)
        db_bytes = database_path.stat().st_size
    except Exception:
        temporary_database.unlink(missing_ok=True)
        raise

    state = BuildState(
        source_dir=source_path,
        staging_dir=staging_path,
        db_path=database_path,
        research_dir=research_dir,
        run_id=run_id,
        strategy_id=strategy_id,
        revision=revision,
        source_manifest=source_manifest,
        source_verification=source_verification,
        source_provenance=source_provenance,
        source_files=hashes,
        source_tables=source_tables,
        canonical_counts=canonical_counts,
        case_count=case_count,
        case_kinds=case_kinds,
        asset_count=asset_count,
        base_cases=base_cases,
        calibrated_matches=calibrated_matches,
        comparison_pairs=comparison_pairs,
        initial_nav=initial_nav,
        currency=currency,
        fingerprint=fingerprint,
        db_sha256=db_sha256,
        db_bytes=db_bytes,
        checks=checks,
    )

    marker: dict[str, Any] = {
        "builder": BUILDER,
        "builder_version": BUILDER_VERSION,
        "contract_version": CONTRACT_VERSION,
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "strategy_id": strategy_id,
        "revision": revision,
        "source_run_id": str(source_manifest.get("run_id")),
        "source_run_directory": str(source_manifest.get("run_directory")),
        "fingerprint": fingerprint,
        "source_files": hashes,
        "database": {"sha256": db_sha256, "bytes": db_bytes},
        "status": "db_built",
        "created_at_utc": _utc_now(),
    }
    _write_marker(staging_path, marker)

    if not orchestrate:
        return ArchiveResult(
            status="db_built",
            run_id=run_id,
            strategy_id=strategy_id,
            revision=revision,
            source_dir=source_path,
            staging_dir=staging_path,
            db_path=database_path,
            research_dir=research_dir,
            reused=False,
            fingerprint=fingerprint,
            db_sha256=db_sha256,
            counts=canonical_counts,
            checks=checks,
            artifacts=[],
            manifest_path=None,
            verification_path=None,
            limitations=["SQLite built without orchestration (orchestrate=False)."],
        )

    status, all_checks, artifacts, export_result, limitations = _orchestrate(
        state, marker=marker
    )
    return ArchiveResult(
        status=status,
        run_id=run_id,
        strategy_id=strategy_id,
        revision=revision,
        source_dir=source_path,
        staging_dir=staging_path,
        db_path=database_path,
        research_dir=research_dir,
        reused=False,
        fingerprint=fingerprint,
        db_sha256=db_sha256,
        counts=canonical_counts,
        checks=all_checks,
        artifacts=artifacts,
        manifest_path=research_dir / "manifest.json",
        verification_path=research_dir / "verification.json",
        limitations=limitations,
    )


def _build_metadata(
    *,
    run_id: str,
    strategy_id: str,
    revision: str,
    source_manifest: Mapping[str, Any],
    source_verification: Mapping[str, Any],
    source_provenance: Mapping[str, Any],
    source_files: Mapping[str, Mapping[str, Any]],
    source_tables: Mapping[str, SourceTableInfo],
    counts: Mapping[str, int],
    initial_nav: float,
    currency: str,
    fingerprint: str,
    comparison_pairs: int,
    base_cases: int,
    calibrated_matches: int,
) -> dict[str, str]:
    git = source_manifest.get("git") if isinstance(source_manifest.get("git"), Mapping) else {}
    files_payload = {
        path: {
            "sha256": meta["sha256"],
            "bytes": meta["bytes"],
            "format": meta["format"],
            "role": meta["role"],
            "table": meta["table"],
        }
        for path, meta in sorted(source_files.items())
    }
    table_payload = {
        path: info.as_dict() for path, info in sorted(source_tables.items())
    }
    for path, info in files_payload.items():
        if path in table_payload:
            files_payload[path].update(
                {
                    "rows": table_payload[path]["rows"],
                    "columns": table_payload[path]["columns"],
                    "header": table_payload[path]["header"],
                }
            )
    scratch = BuildState(
        source_dir=Path("."),
        staging_dir=Path("."),
        db_path=Path("."),
        research_dir=Path("."),
        run_id=run_id,
        strategy_id=strategy_id,
        revision=revision,
        source_manifest=dict(source_manifest),
        source_verification=dict(source_verification),
        source_provenance=dict(source_provenance),
        source_files=dict(source_files),
        source_tables=dict(source_tables),
        canonical_counts=dict(counts),
        case_count=int(counts.get("case_catalog", 0)),
        case_kinds={},
        asset_count=int(counts.get("assets", 0)),
        base_cases=base_cases,
        calibrated_matches=calibrated_matches,
        comparison_pairs=comparison_pairs,
        initial_nav=initial_nav,
        currency=currency,
        fingerprint=fingerprint,
        db_sha256="",
        db_bytes=0,
    )
    execution = _execution_block(source_manifest, initial_nav, currency)
    flow_value = execution.get("external_cash_flows")
    metadata: dict[str, str] = {
        "run_id": _json_text(run_id),
        "strategy_id": _json_text(strategy_id),
        "revision": _json_text(revision),
        "profile": _json_text(PROFILE),
        "contract_version": _json_text(CONTRACT_VERSION),
        "schema_version": _json_text(SCHEMA_VERSION),
        "mode": _json_text("migration"),
        "status": _json_text("blocked"),
        "official": _json_text(False),
        "builder": _json_text(BUILDER),
        "builder_version": _json_text(BUILDER_VERSION),
        "source_run_id": _json_text(str(source_manifest.get("run_id"))),
        "source_run_directory": _json_text(str(source_manifest.get("run_directory"))),
        "fingerprint": _json_text(fingerprint),
        "initial_nav": _json_text(initial_nav),
        "currency": _json_text(currency),
        "exchange_timezone": _json_text(EXCHANGE_TIMEZONE),
        "valuation_calendar": _json_text(VALUATION_CALENDAR),
        "external_flow_semantics": _json_text(execution.get("external_cash_flows_semantics")),
        "external_flow_value": _json_text(flow_value),
        "counts_json": _json_text(dict(counts)),
        "source_files_json": _json_text(files_payload),
        "source_tables_json": _json_text(table_payload),
        "lineage_json": _json_text(_lineage_block(scratch)),
        "execution_json": _json_text(execution),
        "cases_json": _json_text(
            {
                "count": int(counts.get("case_catalog", 0)),
                "base_cases": base_cases,
                "calibrated_matches": calibrated_matches,
                "comparison_pairs": comparison_pairs,
            }
        ),
        "blocked_rules_json": _json_text(BLOCKED_RULES),
        "prestart_reference_json": _json_text(
            {
                "method": "first - (second - first)",
                "equity": initial_nav,
                "performance_index": 100.0,
                "external_flow": flow_value,
            }
        ),
        "dirty_code_sha256_json": _json_text(git.get("dirty_code_sha256")),
        "source_manifest_json": json.dumps(source_manifest, ensure_ascii=False, sort_keys=True),
        "source_verification_json": json.dumps(
            source_verification, ensure_ascii=False, sort_keys=True
        ),
        "source_provenance_json": json.dumps(
            source_provenance, ensure_ascii=False, sort_keys=True
        ),
    }
    return metadata


def _insert_verification_rows(conn: sqlite3.Connection, checks: Sequence[Mapping[str, Any]]) -> None:
    sql = (
        "INSERT INTO verification (check_id, status, expected_json, actual_json, evidence) "
        "VALUES (?, ?, ?, ?, ?)"
    )
    rows = []
    for check in checks:
        rows.append(
            (
                str(check["check_id"]),
                str(check["status"]),
                _json_text(check.get("expected")),
                _json_text(check.get("actual")),
                str(check.get("evidence") or ""),
            )
        )
    if rows:
        conn.executemany(sql, rows)


def _reused_db_result(
    staging_dir: Path,
    db_path: Path,
    research_dir: Path,
    marker: Mapping[str, Any],
    fingerprint: str,
) -> ArchiveResult:
    db_sha = str((marker.get("database") or {}).get("sha256") or _sha256_file(db_path))
    counts = {
        "case_catalog": _closed_scalar(db_path, "case_catalog"),
        "position_weights": _closed_scalar(db_path, "position_weights"),
        "holdings": _closed_scalar(db_path, "holdings"),
        "equity_curves": _closed_scalar(db_path, "equity_curves"),
        "rebalance_targets": _closed_scalar(db_path, "rebalance_targets"),
        "fills": _closed_scalar(db_path, "fills"),
        "performance_metrics": _closed_scalar(db_path, "performance_metrics"),
        "input_prices": _closed_scalar(db_path, "input_prices"),
        "assets": _closed_scalar(db_path, "assets"),
    }
    return ArchiveResult(
        status=str(marker.get("status") or "db_built"),
        run_id=str(marker.get("run_id")),
        strategy_id=str(marker.get("strategy_id")),
        revision=str(marker.get("revision")),
        source_dir=Path(str(marker.get("source_run_directory") or ".")),
        staging_dir=staging_dir,
        db_path=db_path,
        research_dir=research_dir,
        reused=True,
        fingerprint=fingerprint,
        db_sha256=db_sha,
        counts=counts,
        checks=[],
        artifacts=[],
        manifest_path=None,
        verification_path=None,
        limitations=["Reused an identical validated staging database; no rebuild occurred."],
    )


def _reused_result(
    staging_dir: Path,
    db_path: Path,
    research_dir: Path,
    marker: Mapping[str, Any],
    fingerprint: str,
) -> ArchiveResult:
    research = marker.get("research") if isinstance(marker.get("research"), Mapping) else {}
    verification_path = Path(str(research.get("verification") or research_dir / "verification.json"))
    manifest_path = Path(str(research.get("manifest") or research_dir / "manifest.json"))
    checks: list[dict[str, Any]] = []
    try:
        document = json.loads(verification_path.read_text(encoding="utf-8"))
        checks = [dict(item) for item in document.get("checks", []) if isinstance(item, dict)]
    except (OSError, ValueError):
        checks = []
    artifacts: list[dict[str, Any]] = []
    if research_dir.is_dir():
        for path in sorted(p for p in research_dir.rglob("*") if p.is_file()):
            if path.name == "manifest.json" and path.parent == research_dir:
                continue
            artifacts.append(
                _artifact_entry(
                    path,
                    relative_path=f"research/{path.relative_to(research_dir).as_posix()}",
                    role="research_output",
                    rows=_count_csv_rows(path) if path.suffix.lower() == ".csv" else None,
                    locator=str(path),
                )
            )
    db_sha = str((marker.get("database") or {}).get("sha256") or _sha256_file(db_path))
    return ArchiveResult(
        status=str(marker.get("status") or "blocked"),
        run_id=str(marker.get("run_id")),
        strategy_id=str(marker.get("strategy_id")),
        revision=str(marker.get("revision")),
        source_dir=Path(str(marker.get("source_run_directory") or ".")),
        staging_dir=staging_dir,
        db_path=db_path,
        research_dir=research_dir,
        reused=True,
        fingerprint=fingerprint,
        db_sha256=db_sha,
        counts={
            "case_catalog": _closed_scalar(db_path, "case_catalog"),
            "position_weights": _closed_scalar(db_path, "position_weights"),
            "holdings": _closed_scalar(db_path, "holdings"),
            "equity_curves": _closed_scalar(db_path, "equity_curves"),
            "rebalance_targets": _closed_scalar(db_path, "rebalance_targets"),
            "fills": _closed_scalar(db_path, "fills"),
            "performance_metrics": _closed_scalar(db_path, "performance_metrics"),
            "input_prices": _closed_scalar(db_path, "input_prices"),
            "assets": _closed_scalar(db_path, "assets"),
        },
        checks=checks,
        artifacts=artifacts,
        manifest_path=manifest_path if manifest_path.is_file() else None,
        verification_path=verification_path if verification_path.is_file() else None,
        limitations=["Reused an identical validated staging archive; no rebuild or re-export occurred."],
    )


def _closed_scalar(db_path: Path, table: str) -> int:
    uri = db_path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {_quote_ident(table)}").fetchone()[0])
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _project_root() -> Path:
    return Path(__file__).resolve().parents[3]


def default_source_dir() -> Path:
    return _project_root() / "runs" / "gold_trend_research" / "r01" / SOURCE_RUN_ID


def default_staging_dir(source_dir: Path) -> Path:
    return source_dir.resolve().parent / f".{MIGRATED_RUN_ID}.staging"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Migrate an immutable CSV Run archive into FULL SQLite schema v1. "
            "The default target is the blocked 20261129-0006 staging archive."
        )
    )
    parser.add_argument("--source", default=str(default_source_dir()), help="source Run directory")
    parser.add_argument(
        "--staging",
        default=None,
        help="staging directory (default: sibling .<run-id>.staging, never overwritten)",
    )
    parser.add_argument("--run-id", default=MIGRATED_RUN_ID, help="migrated Run identity")
    parser.add_argument(
        "--database-only",
        action="store_true",
        help="build/reuse SQLite only; skip validation, export and manifest/verification documents",
    )
    parser.add_argument("--json", action="store_true", help="print the bounded build summary as JSON")
    args = parser.parse_args(argv)

    source_dir = Path(args.source)
    staging = Path(args.staging) if args.staging else default_staging_dir(source_dir)
    try:
        result = build_archive(
            source_dir,
            staging,
            run_id=args.run_id,
            orchestrate=not args.database_only,
        )
    except ArchiveError as exc:
        print(f"migration error: {exc}", file=sys.stderr)
        return 2
    summary = result.summary()
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(f"status: {summary['status']}")
        print(f"official: {summary['official']}")
        print(f"reused: {summary['reused']}")
        print(f"staging: {summary['staging_dir']}")
        print(f"db: {summary['db_path']}")
        print(f"db_sha256: {summary['db_sha256']}")
        print(f"research: {summary['research_dir']}")
        print(f"checks: {summary['checks']}")
        print(f"counts: {json.dumps(summary['counts'], sort_keys=True)}")
    return 0 if result.status in {"blocked", "pass", "db_built"} else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
