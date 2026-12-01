"""Bounded, read-only SQLite access for FULL run archives.

Section 5 of ``doc/run-output-contract.md`` limits every AI-facing result to
100 rows *and* 10,000 UTF-8 bytes, including metadata, and requires a query
timeout plus an explicit truncation/total indicator.  This module is the
shared host-local utility for that contract:

* the database path is canonicalised and must live below an allowlisted run
  root (no symlinked components, no ``..`` escape);
* connections use SQLite's ``mode=ro`` URI and ``PRAGMA query_only``;
* active v3 databases must be completed, non-stale Runs and must not store
  computed SMA values; explicit legacy schema-v1/v2 archives stay readable;
* an authorizer accepts only a single ``SELECT``/``WITH`` statement and denies
  ``ATTACH``/``DETACH``, writes, DDL, transactions, ``PRAGMA`` and dangerous
  functions such as ``load_extension``/``readfile``/``writefile``;
* a 30 second (configurable down to 0.01 second) progress-handler timeout also
  interrupts unbounded recursive CTEs;
* rows and rendered bytes are capped, with ``truncated`` reasons and
  ``total`` (``null`` when unknown) reported explicitly.

No function in this module ever prints raw rows or files; callers receive the
bounded JSON text plus typed rows.  The CLI writes that same bounded text.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_ROWS",
    "DEFAULT_TIMEOUT_SECONDS",
    "HARD_MAX_BYTES",
    "HARD_MAX_ROWS",
    "QueryEngine",
    "QueryError",
    "QueryLimitError",
    "QueryLimits",
    "QueryResult",
    "QuerySecurityError",
    "QueryTimeout",
    "default_allowed_roots",
    "format_error",
    "main",
    "query_run_db",
]

DEFAULT_MAX_ROWS = 5
DEFAULT_MAX_BYTES = 10_000
DEFAULT_TIMEOUT_SECONDS = 30.0
HARD_MAX_ROWS = 100
HARD_MAX_BYTES = 10_000
HARD_MAX_TIMEOUT_SECONDS = 30.0
MIN_MAX_BYTES = 256

MAX_CELL_CHARS = 1_000
MAX_COLUMN_CHARS = 200
MAX_ERROR_CHARS = 500
SQL_MAX_LENGTH = 100_000
DB_VALUE_MAX_BYTES = 512 * 1024
_PROGRESS_INTERVAL = 1_000
_FETCH_BATCH = 16
_BYTE_RESERVE = 24

# Active v3 Run admission.  Legacy schema-v1/v2 archives remain explicitly
# readable; only a v3 database is held to the completed-Run contract.
_ACTIVE_RUN_STATUS = "completed"
_STAGING_MARKER_STATUSES = frozenset(
    {"staged", "verified_for_promotion", "completed"}
)
_SANITIZED_MARKER_STATUS = "verified"

# Every JSON-bearing storage column that can carry a strategy-supplied value.
_SMA_SCAN_COLUMNS = (
    ("decisions", "details_json"),
    ("cases", "metrics_json"),
    ("cases", "parameters_json"),
    ("run_metadata", "value_json"),
    ("indicator_series", "parameters_json"),
    ("source_files", "details_json"),
    ("input_prices", "extras_json"),
    ("verification", "expected_json"),
    ("verification", "actual_json"),
)

_LIST_TABLES_SQL = (
    "SELECT name, type FROM sqlite_master "
    "WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%' "
    "ORDER BY type, name"
)

_INT_RE = re.compile(r"^[+-]?(?:0|[1-9]\d*)$")
_FLOAT_RE = re.compile(
    r"^[+-]?(?:(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?|\d+[eE][+-]?\d+)$"
)

_BLOCKED_FUNCTIONS = frozenset(
    {
        "load_extension",
        "readfile",
        "writefile",
        "edit",
        "eval",
        "zipfile",
        "fts3_tokenizer",
        "fts3_tokenizer1",
    }
)
_BLOCKED_FUNCTION_PREFIXES = (
    "load_extension",
    "readfile",
    "writefile",
    "fts3_tokenizer",
    "zipfile",
    "pragma_",
)

_ALLOWED_ACTIONS = frozenset(
    {
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_RECURSIVE,
    }
)

_ACTION_NAMES = {
    getattr(sqlite3, name): label
    for name, label in (
        ("SQLITE_ATTACH", "ATTACH"),
        ("SQLITE_DETACH", "DETACH"),
        ("SQLITE_INSERT", "INSERT"),
        ("SQLITE_UPDATE", "UPDATE"),
        ("SQLITE_DELETE", "DELETE"),
        ("SQLITE_CREATE_TABLE", "CREATE TABLE"),
        ("SQLITE_CREATE_TEMP_TABLE", "CREATE TEMP TABLE"),
        ("SQLITE_CREATE_INDEX", "CREATE INDEX"),
        ("SQLITE_CREATE_TEMP_INDEX", "CREATE TEMP INDEX"),
        ("SQLITE_CREATE_VIEW", "CREATE VIEW"),
        ("SQLITE_CREATE_TEMP_VIEW", "CREATE TEMP VIEW"),
        ("SQLITE_CREATE_TRIGGER", "CREATE TRIGGER"),
        ("SQLITE_CREATE_TEMP_TRIGGER", "CREATE TEMP TRIGGER"),
        ("SQLITE_CREATE_VTABLE", "CREATE VIRTUAL TABLE"),
        ("SQLITE_DROP_TABLE", "DROP TABLE"),
        ("SQLITE_DROP_TEMP_TABLE", "DROP TEMP TABLE"),
        ("SQLITE_DROP_INDEX", "DROP INDEX"),
        ("SQLITE_DROP_TEMP_INDEX", "DROP TEMP INDEX"),
        ("SQLITE_DROP_VIEW", "DROP VIEW"),
        ("SQLITE_DROP_TEMP_VIEW", "DROP TEMP VIEW"),
        ("SQLITE_DROP_TRIGGER", "DROP TRIGGER"),
        ("SQLITE_DROP_TEMP_TRIGGER", "DROP TEMP TRIGGER"),
        ("SQLITE_DROP_VTABLE", "DROP VIRTUAL TABLE"),
        ("SQLITE_ALTER_TABLE", "ALTER TABLE"),
        ("SQLITE_REINDEX", "REINDEX"),
        ("SQLITE_ANALYZE", "ANALYZE"),
        ("SQLITE_SAVEPOINT", "SAVEPOINT"),
        ("SQLITE_TRANSACTION", "TRANSACTION"),
        ("SQLITE_PRAGMA", "PRAGMA"),
        ("SQLITE_FUNCTION", "FUNCTION"),
    )
    if hasattr(sqlite3, name)
}


class QueryError(Exception):
    """Base class for bounded query failures."""

    kind = "error"


class QuerySecurityError(QueryError):
    """The query or database path violates the read-only allowlist."""

    kind = "security"


class QueryTimeout(QueryError):
    """The query exceeded its progress-handler deadline."""

    kind = "timeout"


class QueryLimitError(QueryError):
    """The query exceeds a configured resource limit."""

    kind = "limit"


@dataclass(frozen=True)
class QueryLimits:
    max_rows: int = DEFAULT_MAX_ROWS
    max_bytes: int = DEFAULT_MAX_BYTES
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_rows": self.max_rows,
            "max_bytes": self.max_bytes,
            "timeout_seconds": self.timeout_seconds,
        }


def _clamp_int(value: Any, hard: int, *, minimum: int = 1, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    return min(value, hard)


def _clamp_timeout(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("timeout_seconds must be a number")
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("timeout_seconds must be a positive finite number")
    return min(max(seconds, 0.01), HARD_MAX_TIMEOUT_SECONDS)


def _make_limits(
    max_rows: Any, max_bytes: Any, timeout_seconds: Any
) -> QueryLimits:
    return QueryLimits(
        max_rows=_clamp_int(max_rows, HARD_MAX_ROWS, name="max_rows"),
        max_bytes=_clamp_int(
            max_bytes, HARD_MAX_BYTES, minimum=MIN_MAX_BYTES, name="max_bytes"
        ),
        timeout_seconds=_clamp_timeout(timeout_seconds),
    )


@dataclass(frozen=True)
class QueryResult:
    """A bounded query response.

    ``text`` is the exact UTF-8 JSON sent to an AI context; ``byte_size`` is
    always ``len(text.encode("utf-8"))``.  ``total`` is ``None`` when the
    result was truncated and the total was not computed (or could not be).
    """

    columns: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]
    returned_rows: int
    truncated: bool
    truncation_reasons: tuple[str, ...]
    total: int | None
    elapsed_ms: int
    limits: QueryLimits
    text: str
    byte_size: int

    def to_dict(self) -> dict[str, Any]:
        """Return the parsed bounded JSON payload."""
        return json.loads(self.text)


def _safe_text(value: Any) -> str:
    text = str(value).replace("\x00", "")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        text = text.encode("utf-8", "replace").decode("utf-8")
    return text


def _truncate_string(value: str, keep: int) -> str:
    keep = max(0, keep)
    if len(value) <= keep:
        return value
    return value[:keep].rstrip() + "\u2026"


def _bounded_text(value: Any, limit: int = MAX_ERROR_CHARS) -> str:
    text = _safe_text(value)
    if len(text) > limit:
        text = _truncate_string(text, limit)
    return text


def _dump(payload: Mapping[str, Any]) -> str:
    return json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def _coerce_column(name: Any) -> tuple[str, bool]:
    text = _safe_text("column" if name is None else name)
    if len(text) > MAX_COLUMN_CHARS:
        return _truncate_string(text, MAX_COLUMN_CHARS), True
    return text, False


def _coerce_cell(value: Any) -> tuple[Any, bool]:
    if value is None or isinstance(value, bool):
        return value, False
    if isinstance(value, int):
        return value, False
    if isinstance(value, float):
        if math.isfinite(value):
            return value, False
        if math.isnan(value):
            return "NaN", False
        return ("Infinity" if value > 0 else "-Infinity"), False
    if isinstance(value, str):
        text = _safe_text(value)
        if len(text) > MAX_CELL_CHARS:
            return _truncate_string(text, MAX_CELL_CHARS), True
        return text, False
    if isinstance(value, (bytes, bytearray, memoryview)):
        # Blobs may be raw file content; never render their bytes.
        size = getattr(value, "nbytes", len(value))
        return f"<blob:{size} bytes>", False
    return _truncate_string(_safe_text(repr(value)), 200), False


def _adaptive_blob_bytes(value: Any) -> int:
    if value is None:
        return 5
    if isinstance(value, str):
        return min(len(value), MAX_CELL_CHARS) * 2 + 2
    if isinstance(value, (bytes, bytearray, memoryview)):
        return 32
    return 12


def _estimate_row_bytes(row: Sequence[Any]) -> int:
    return sum(_adaptive_blob_bytes(value) for value in row)


def _leading_keyword(sql: str) -> str:
    index = 0
    length = len(sql)
    while index < length:
        char = sql[index]
        if char.isspace():
            index += 1
        elif sql.startswith("--", index):
            newline = sql.find("\n", index)
            index = length if newline < 0 else newline + 1
        elif sql.startswith("/*", index):
            end = sql.find("*/", index + 2)
            index = length if end < 0 else end + 2
        else:
            break
    match = re.match(r"[A-Za-z]+", sql[index:])
    return match.group(0).lower() if match else ""


def _validate_sql(sql: Any) -> str:
    if not isinstance(sql, str):
        raise QueryError("SQL must be a string")
    if sql.startswith("\ufeff"):
        sql = sql[1:]
    if "\x00" in sql:
        raise QuerySecurityError("NUL characters are not permitted in SQL")
    if len(sql) > SQL_MAX_LENGTH:
        raise QueryLimitError(
            f"SQL exceeds the {SQL_MAX_LENGTH}-character limit"
        )
    keyword = _leading_keyword(sql)
    if keyword not in {"select", "with"}:
        raise QuerySecurityError(
            "only a single SELECT or WITH statement is permitted"
        )
    return sql


def _validate_params(params: Any) -> Any:
    if params is None:
        return ()
    if isinstance(params, Mapping):
        return params
    if isinstance(params, (str, bytes, bytearray)):
        raise QueryError("parameters must be a mapping or a sequence")
    if isinstance(params, Sequence):
        return params
    raise QueryError("parameters must be a mapping or a sequence")


def _count_sql(sql: str) -> str | None:
    body = sql.rstrip()
    while body.endswith(";"):
        body = body[:-1].rstrip()
    if not body:
        return None
    return f"SELECT COUNT(*) FROM ({body})"


def _is_within(path: Path, root: Path) -> bool:
    if path == root:
        return False
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _is_link(path: Path) -> bool:
    try:
        if os.path.islink(path):
            return True
        is_junction = getattr(os.path, "isjunction", None)
        if is_junction is not None:
            return bool(is_junction(path))
    except OSError:
        return False
    return False


def _reject_symlinked_components(path: Path) -> None:
    anchor = Path(path.anchor) if path.anchor else Path()
    parts = path.parts[1:] if path.anchor else path.parts
    current = anchor
    for part in parts:
        current = current / part
        if _is_link(current):
            raise QuerySecurityError(
                "symlinked database or root paths are not permitted"
            )


def _absolute_lexical(path: Path) -> Path:
    expanded = path.expanduser()
    return Path(os.path.abspath(os.fspath(expanded)))


def _canonical_root(root: Path) -> Path:
    lexical = _absolute_lexical(root)
    _reject_symlinked_components(lexical)
    try:
        resolved = lexical.resolve(strict=True)
    except OSError as exc:
        raise QuerySecurityError(f"allowed run root is unavailable: {exc}") from exc
    if not resolved.is_dir():
        raise QuerySecurityError("allowed run root must be a directory")
    return resolved


def default_allowed_roots() -> tuple[Path, ...]:
    """Return the default run roots (``BACKTEST_LAB_RUNS_ROOT`` and repo ``runs``)."""
    candidates: list[Path] = []
    configured = os.environ.get("BACKTEST_LAB_RUNS_ROOT")
    if configured:
        candidates.append(Path(configured))
    repo_root = Path(__file__).resolve().parents[3]
    candidates.append(repo_root / "runs")
    candidates.append(Path.cwd() / "runs")
    roots: list[Path] = []
    for candidate in candidates:
        try:
            if candidate.is_dir():
                roots.append(candidate)
        except OSError:
            continue
    return tuple(roots)


def _denied_message(action: int, name: str | None) -> str:
    if action == sqlite3.SQLITE_FUNCTION and name:
        return f"function {name} is not permitted"
    if action == sqlite3.SQLITE_PRAGMA:
        return "PRAGMA statements are not permitted"
    if action == sqlite3.SQLITE_READ and name:
        return f"table {name} is not permitted"
    label = _ACTION_NAMES.get(action, f"SQLite operation {action}")
    return f"{label} is not permitted in read-only queries"


def _is_blocked_identifier(name: str) -> bool:
    base = name.strip().lower().rsplit(".", 1)[-1]
    return base in _BLOCKED_FUNCTIONS or base.startswith(
        _BLOCKED_FUNCTION_PREFIXES
    )


def _make_authorizer(denied: list[tuple[int, str | None]]):
    def authorizer(action, arg1, arg2, dbname, source):
        if action == sqlite3.SQLITE_FUNCTION:
            name = _safe_text(arg2 or "").strip().lower()
            if _is_blocked_identifier(name):
                denied.append((action, name.rsplit(".", 1)[-1]))
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ:
            table = _safe_text(arg1 or "").strip().lower()
            if (
                table.startswith("sqlite_db")
                or table.startswith("pragma_")
                or table in {"sqlite_stmt", "sqlite_btreeinfo"}
            ):
                denied.append((action, table))
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        if action in _ALLOWED_ACTIONS:
            return sqlite3.SQLITE_OK
        label = arg1 if action == sqlite3.SQLITE_PRAGMA and isinstance(arg1, str) else None
        denied.append((action, label))
        return sqlite3.SQLITE_DENY

    return authorizer


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _table_names(connection: sqlite3.Connection) -> frozenset[str]:
    try:
        rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    except sqlite3.Error as exc:
        raise QueryError(f"cannot inspect Run database tables: {exc}") from exc
    return frozenset(str(row[0]) for row in rows)


def _decoded_metadata(connection: sqlite3.Connection, key: str) -> Any:
    if "run_metadata" not in _table_names(connection):
        return None
    try:
        row = connection.execute(
            "SELECT value_json FROM run_metadata WHERE key = ?", (key,)
        ).fetchone()
    except sqlite3.Error as exc:
        raise QueryError(f"Run metadata is unreadable: {exc}") from exc
    if row is None:
        return None
    raw = row[0]
    try:
        return json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return raw


def _is_staging_path(database: Path) -> bool:
    name = database.parent.name.lower()
    return name.startswith(".") and "staging" in name


def _read_staging_marker(directory: Path) -> dict[str, Any] | None:
    path = directory / "staging.json"
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise QueryError(f"staging marker is unreadable: {path}") from exc
    if not isinstance(value, Mapping):
        raise QueryError(f"staging marker is not an object: {path}")
    return dict(value)


def _contains_computed_sma(value: Any, path: str) -> bool:
    from backtest_lab.full_archive.sanitize_sma import iter_computed_sma_members

    try:
        return next(iter_computed_sma_members(value, path=path), None) is not None
    except Exception as exc:  # fail closed on an unclassifiable candidate
        raise QueryError(
            f"cannot classify JSON SMA content at {path}: {exc}"
        ) from exc


def _find_computed_sma_residue(connection: sqlite3.Connection) -> str | None:
    """Return the first JSON column still storing a computed SMA value."""

    tables = _table_names(connection)
    for table, column in _SMA_SCAN_COLUMNS:
        if table not in tables:
            continue
        try:
            cursor = connection.execute(
                f'SELECT "{column}" FROM {table} '
                f'WHERE "{column}" IS NOT NULL AND "{column}" LIKE \'%sma%\''
            )
            while True:
                batch = cursor.fetchmany(_FETCH_BATCH)
                if not batch:
                    break
                for (raw,) in batch:
                    text = raw
                    if isinstance(text, (bytes, bytearray)):
                        try:
                            text = bytes(text).decode("utf-8")
                        except UnicodeDecodeError as exc:
                            raise QueryError(
                                f"{table}.{column} contains non-UTF-8 JSON"
                            ) from exc
                    if not isinstance(text, str):
                        continue
                    try:
                        decoded = json.loads(text)
                    except (TypeError, ValueError) as exc:
                        raise QueryError(
                            f"{table}.{column} contains unparseable JSON near "
                            "an SMA alias; refusing to query"
                        ) from exc
                    if _contains_computed_sma(decoded, f"{table}.{column}"):
                        return f"{table}.{column}"
        except QueryError:
            raise
        except sqlite3.Error as exc:
            raise QueryError(
                f"cannot scan {table}.{column} for stored SMA values: {exc}"
            ) from exc
    return None


def _validate_active_run(connection: sqlite3.Connection, database: Path) -> None:
    """Reject unfinished, stale or SMA-contaminated active v3 Run databases.

    Legacy schema-v1/v2 archives are explicitly read-only compatible and are
    left untouched.  For v3, a recorded non-completed status or any stored
    computed SMA value is a hard stop.  A staging directory is additionally
    admitted only when its marker identifies the approved sanitized candidate
    and that evidence still matches the database bytes; an unsanctioned or
    stale staging directory never becomes an active AI query target.
    """

    try:
        version = int(connection.execute("PRAGMA user_version").fetchone()[0] or 0)
    except (sqlite3.Error, TypeError, ValueError):
        return
    tables = _table_names(connection)
    if version != 3 and "case_state" not in tables:
        return

    status = _decoded_metadata(connection, "execution_status")
    if isinstance(status, str) and status.strip().lower() != _ACTIVE_RUN_STATUS:
        raise QueryError(
            "active v3 Run is not queryable "
            f"(execution_status={status!r}); only completed Runs are admitted"
        )

    residue = _find_computed_sma_residue(connection)
    if residue is not None:
        raise QueryError(
            "active v3 Run still stores computed SMA values in "
            f"{residue}; query the verified sanitized staging or replay the "
            "registered indicator method instead"
        )

    if _is_staging_path(database):
        completed = isinstance(status, str) and (
            status.strip().lower() == _ACTIVE_RUN_STATUS
        )
        if not completed:
            raise QueryError(
                "active staging is not a completed Run; stale/failed staging "
                "is not queryable"
            )
        marker = _read_staging_marker(database.parent)
        if marker is None:
            raise QueryError(
                "active staging has no staging.json; unapproved staging is "
                "not queryable"
            )
        marker_status = str(marker.get("status") or "").strip().lower()
        if marker_status not in _STAGING_MARKER_STATUSES:
            raise QueryError(
                "active staging is not verified "
                f"(status={marker_status or 'missing'}); stale/failed staging "
                "is not queryable"
            )
        database_info = marker.get("database")
        expected_hash = (
            str(database_info.get("sha256") or "").strip().lower()
            if isinstance(database_info, Mapping)
            else ""
        )
        actual_hash = _file_sha256(database)
        if not expected_hash or actual_hash != expected_hash:
            raise QueryError(
                "active staging database hash is stale or unrecorded; "
                "refusing to query"
            )
        sanitization = marker.get("sanitization")
        sanctioned = marker.get("sanitized") is True and isinstance(
            sanitization, Mapping
        )
        if not sanctioned:
            raise QueryError(
                "active staging is not an approved sanitized candidate; "
                "unapproved staging is not queryable"
            )
        sanitized_status = str(sanitization.get("status") or "").strip().lower()
        clean_hash = str(
            sanitization.get("clean_database_sha256") or ""
        ).strip().lower()
        source_hash = str(
            sanitization.get("source_database_sha256") or ""
        ).strip().lower()
        source_staging = str(sanitization.get("source_staging") or "")
        if (
            sanitized_status != _SANITIZED_MARKER_STATUS
            or sanitization.get("strategy_executed") is not False
            or clean_hash != actual_hash
            or not source_hash
            or not source_staging
        ):
            raise QueryError(
                "sanitized staging evidence is incomplete or stale; "
                "refusing to query"
            )


class QueryEngine:
    """Run bounded read-only queries below allowlisted run roots."""

    def __init__(
        self,
        allowed_roots: Iterable[str | os.PathLike[str]] | None = None,
        *,
        max_rows: int = DEFAULT_MAX_ROWS,
        max_bytes: int = DEFAULT_MAX_BYTES,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        if allowed_roots is None:
            roots: Iterable[str | os.PathLike[str]] = default_allowed_roots()
        elif isinstance(allowed_roots, (str, os.PathLike)):
            roots = (allowed_roots,)
        else:
            roots = allowed_roots
        canonical: list[Path] = []
        for root in roots:
            resolved = _canonical_root(Path(root))
            if resolved not in canonical:
                canonical.append(resolved)
        if not canonical:
            raise QuerySecurityError("no allowed run root is configured")
        self._roots = tuple(canonical)
        self.limits = _make_limits(max_rows, max_bytes, timeout_seconds)
        self._admitted: set[tuple[str, int, int]] = set()

    @property
    def allowed_roots(self) -> tuple[Path, ...]:
        return self._roots

    def _resolve_db_path(self, db_path: str | os.PathLike[str]) -> Path:
        lexical = _absolute_lexical(Path(db_path))
        _reject_symlinked_components(lexical)
        try:
            resolved = lexical.resolve(strict=True)
        except OSError as exc:
            raise QueryError(f"database file is unavailable: {_bounded_text(exc)}") from exc
        if not resolved.is_file():
            raise QueryError("database path must be a regular file")
        if not any(_is_within(resolved, root) for root in self._roots):
            raise QuerySecurityError(
                "database path is outside the allowed run root"
            )
        return resolved

    def run(
        self,
        db_path: str | os.PathLike[str],
        sql: str,
        *,
        params: Mapping[str, Any] | Sequence[Any] | None = None,
        compute_total: bool = False,
    ) -> QueryResult:
        """Execute one read-only statement and return a bounded response."""
        started = time.monotonic()
        statement = _validate_sql(sql)
        bound_params = _validate_params(params)
        resolved = self._resolve_db_path(db_path)
        limits = self.limits
        deadline = started + limits.timeout_seconds
        timed_out = [False]
        denied: list[tuple[int, str | None]] = []

        def progress_handler() -> int:
            if time.monotonic() >= deadline:
                timed_out[0] = True
                return 1
            return 0

        def check_deadline() -> None:
            if time.monotonic() >= deadline:
                timed_out[0] = True
                raise QueryTimeout(
                    f"query exceeded the {limits.timeout_seconds:g}s timeout"
                )

        connection: sqlite3.Connection | None = None
        try:
            connection = self._open_connection(resolved, limits, denied)
            connection.set_progress_handler(progress_handler, _PROGRESS_INTERVAL)
            check_deadline()
            cursor = connection.execute(statement, bound_params)
            try:
                columns: list[str] = []
                column_names_truncated = False
                if cursor.description is not None:
                    for item in cursor.description:
                        name, truncated = _coerce_column(item[0])
                        columns.append(name)
                        column_names_truncated = (
                            column_names_truncated or truncated
                        )
                raw_rows: list[Sequence[Any]] = []
                rows_truncated = False
                cells_truncated = 0
                estimated_bytes = 0
                while len(raw_rows) <= limits.max_rows:
                    check_deadline()
                    wanted = min(
                        _FETCH_BATCH, limits.max_rows + 1 - len(raw_rows)
                    )
                    batch = cursor.fetchmany(wanted)
                    if not batch:
                        break
                    raw_rows.extend(batch)
                    estimated_bytes += sum(
                        _estimate_row_bytes(row) for row in batch
                    )
                    if (
                        estimated_bytes > limits.max_bytes * 4
                        and len(raw_rows) <= limits.max_rows
                    ):
                        # Keep memory bounded; the rendered result certainly
                        # cannot include all remaining rows within the cap.
                        rows_truncated = True
                        break
                if len(raw_rows) > limits.max_rows:
                    raw_rows = raw_rows[: limits.max_rows]
                    rows_truncated = True
            finally:
                cursor.close()

            check_deadline()
            rows: list[list[Any]] = []
            for raw_row in raw_rows:
                coerced: list[Any] = []
                for value in raw_row:
                    cell, truncated = _coerce_cell(value)
                    coerced.append(cell)
                    if truncated:
                        cells_truncated += 1
                rows.append(coerced)

            computed_total: int | None = None
            if compute_total:
                computed_total = self._compute_total(
                    connection,
                    statement,
                    bound_params,
                    progress_handler,
                    timed_out,
                    check_deadline,
                )

            elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
            reasons: list[str] = []
            if rows_truncated:
                reasons.append("rows")
            if cells_truncated:
                reasons.append("cells")
            if column_names_truncated:
                reasons.append("column_names")
            payload: dict[str, Any] = {
                "columns": columns,
                "rows": rows,
                "returned_rows": len(rows),
                "truncated": False,
                "truncation_reasons": reasons,
                "total": None,
                "limits": limits.to_dict(),
                "elapsed_ms": elapsed_ms,
                "bytes": 0,
            }
            text = _fit_and_render(payload, limits.max_bytes, computed_total)
        except QueryTimeout:
            raise
        except sqlite3.ProgrammingError as exc:
            message = _safe_text(exc)
            if "one statement" in message.lower():
                raise QuerySecurityError(
                    "only one SQL statement is permitted"
                ) from exc
            raise QueryError(_bounded_text(message)) from exc
        except sqlite3.DatabaseError as exc:
            message = _safe_text(exc)
            lowered = message.lower()
            if denied and (
                "not authorized" in lowered or "prohibited" in lowered
            ):
                action, name = denied[-1]
                raise QuerySecurityError(_denied_message(action, name)) from exc
            blocked = [
                name
                for name in _BLOCKED_FUNCTIONS
                if name in lowered
            ]
            if blocked and (
                "no such function" in lowered or "not authorized" in lowered
            ):
                raise QuerySecurityError(
                    f"function {blocked[0]} is not permitted"
                ) from exc
            if timed_out[0]:
                raise QueryTimeout(
                    f"query exceeded the {limits.timeout_seconds:g}s timeout"
                ) from exc
            raise QueryError(_bounded_text(message)) from exc
        except sqlite3.Error as exc:
            if timed_out[0]:
                raise QueryTimeout(
                    f"query exceeded the {limits.timeout_seconds:g}s timeout"
                ) from exc
            raise QueryError(_bounded_text(exc)) from exc
        finally:
            if connection is not None:
                connection.close()

        payload["returned_rows"] = len(payload["rows"])
        return QueryResult(
            columns=tuple(payload["columns"]),
            rows=tuple(tuple(row) for row in payload["rows"]),
            returned_rows=payload["returned_rows"],
            truncated=bool(payload["truncated"]),
            truncation_reasons=tuple(payload["truncation_reasons"]),
            total=payload["total"],
            elapsed_ms=payload["elapsed_ms"],
            limits=limits,
            text=text,
            byte_size=len(text.encode("utf-8")),
        )

    def _open_connection(
        self,
        resolved: Path,
        limits: QueryLimits,
        denied: list[tuple[int, str | None]],
    ) -> sqlite3.Connection:
        uri = f"{resolved.as_uri()}?mode=ro"
        try:
            connection = sqlite3.connect(
                uri,
                uri=True,
                timeout=min(5.0, max(0.1, limits.timeout_seconds)),
                isolation_level=None,
            )
        except sqlite3.Error as exc:
            raise QueryError(
                f"cannot open database read-only: {_bounded_text(exc)}"
            ) from exc
        try:
            connection.execute("PRAGMA query_only=ON").close()
            try:
                stat = resolved.stat()
            except OSError as exc:
                raise QueryError(
                    f"database file is unavailable: {_bounded_text(exc)}"
                ) from exc
            fingerprint = (str(resolved), stat.st_mtime_ns, stat.st_size)
            if fingerprint not in self._admitted:
                _validate_active_run(connection, resolved)
                self._admitted.add(fingerprint)
            for constant_name, value in (
                ("SQLITE_LIMIT_LENGTH", DB_VALUE_MAX_BYTES),
                ("SQLITE_LIMIT_SQL_LENGTH", SQL_MAX_LENGTH),
                ("SQLITE_LIMIT_ATTACHED", 0),
            ):
                constant = getattr(sqlite3, constant_name, None)
                if constant is None:
                    continue
                try:
                    connection.setlimit(constant, value)
                except (sqlite3.Error, OverflowError, ValueError):
                    pass
            connection.set_authorizer(_make_authorizer(denied))
        except QueryError:
            connection.close()
            raise
        except sqlite3.Error as exc:
            connection.close()
            raise QueryError(
                f"cannot configure read-only database: {_bounded_text(exc)}"
            ) from exc
        return connection

    def _compute_total(
        self,
        connection: sqlite3.Connection,
        statement: str,
        params: Any,
        progress_handler,
        timed_out: list[bool],
        check_deadline,
    ) -> int | None:
        count_statement = _count_sql(statement)
        if count_statement is None:
            return None
        connection.set_progress_handler(progress_handler, _PROGRESS_INTERVAL)
        check_deadline()
        cursor = None
        try:
            cursor = connection.execute(count_statement, params)
            check_deadline()
            row = cursor.fetchone()
            if row is None or not isinstance(row[0], int):
                return None
            return int(row[0])
        except QueryTimeout:
            raise
        except sqlite3.Error as exc:
            if timed_out[0]:
                raise QueryTimeout("query total computation timed out") from exc
            return None
        finally:
            if cursor is not None:
                cursor.close()


def _mark(payload: dict[str, Any], reason: str) -> None:
    reasons = payload["truncation_reasons"]
    if reason not in reasons:
        reasons.append(reason)


def _shrink_longest_string(payload: dict[str, Any]) -> bool:
    columns: list[str] = payload["columns"]
    rows: list[list[Any]] = payload["rows"]
    best: tuple[str, int, int] | None = None
    best_len = 8
    for index, name in enumerate(columns):
        if isinstance(name, str):
            size = len(name.encode("utf-8"))
            if size > best_len:
                best = ("column", index, 0)
                best_len = size
    for row_index, row in enumerate(rows):
        for column_index, value in enumerate(row):
            if isinstance(value, str):
                size = len(value.encode("utf-8"))
                if size > best_len:
                    best = ("cell", row_index, column_index)
                    best_len = size
    if best is None:
        return False
    kind, first, second = best
    if kind == "column":
        columns[first] = _truncate_string(columns[first], len(columns[first]) // 2)
        _mark(payload, "column_names")
    else:
        row = rows[first]
        row[second] = _truncate_string(row[second], len(row[second]) // 2)
        _mark(payload, "cells")
    return True


def _fit_and_render(
    payload: dict[str, Any], cap: int, computed_total: int | None
) -> str:
    effective = max(64, cap - _BYTE_RESERVE)

    def sync() -> None:
        payload["returned_rows"] = len(payload["rows"])
        reasons = payload["truncation_reasons"]
        payload["truncated"] = bool(reasons)
        if computed_total is not None:
            payload["total"] = int(computed_total)
        elif "rows" in reasons or "columns" in reasons:
            payload["total"] = None
        else:
            payload["total"] = len(payload["rows"])

    guard = 0
    while True:
        guard += 1
        if guard > 50_000:
            raise QueryLimitError("result metadata cannot be bounded")
        sync()
        text = _dump(payload)
        if len(text.encode("utf-8")) <= effective:
            break
        rows = payload["rows"]
        columns = payload["columns"]
        if len(rows) > 1:
            rows.pop()
            _mark(payload, "rows")
            continue
        if _shrink_longest_string(payload):
            continue
        if rows:
            rows.pop()
            _mark(payload, "rows")
            continue
        if len(columns) > 1:
            columns.pop()
            _mark(payload, "columns")
            continue
        if columns:
            columns.pop()
            _mark(payload, "columns")
            continue
        raise QueryLimitError("result metadata exceeds the byte cap")

    for _ in range(6):
        text = _dump(payload)
        size = len(text.encode("utf-8"))
        if payload["bytes"] == size:
            break
        payload["bytes"] = size

    text = _dump(payload)
    guard = 0
    while len(text.encode("utf-8")) > cap and payload["rows"]:
        guard += 1
        if guard > 1_000:
            break
        payload["rows"].pop()
        _mark(payload, "rows")
        sync()
        text = _dump(payload)
    if len(text.encode("utf-8")) > cap:
        raise QueryLimitError("result exceeds the byte cap")
    return text


def format_error(error: BaseException, limits: QueryLimits) -> str:
    """Render a bounded JSON error response (never raw rows or files)."""
    kind = getattr(error, "kind", "error")
    message = _bounded_text(error)
    payload: dict[str, Any] = {
        "error": {"type": kind, "message": message},
        "limits": limits.to_dict(),
    }
    cap = max(limits.max_bytes, MIN_MAX_BYTES)
    text = _dump(payload)
    guard = 0
    while len(text.encode("utf-8")) > cap and guard < 64:
        guard += 1
        current = payload["error"]["message"]
        if len(current) > 8:
            payload["error"]["message"] = _truncate_string(
                current, max(1, len(current) // 2)
            )
        elif payload.get("limits"):
            payload["limits"] = {}
        else:
            break
        text = _dump(payload)
    if len(text.encode("utf-8")) > cap:
        text = _dump({"error": {"type": kind, "message": "error"}})
    return text


def query_run_db(
    db_path: str | os.PathLike[str],
    sql: str,
    *,
    params: Mapping[str, Any] | Sequence[Any] | None = None,
    allowed_roots: Iterable[str | os.PathLike[str]] | None = None,
    max_rows: int = DEFAULT_MAX_ROWS,
    max_bytes: int = DEFAULT_MAX_BYTES,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    compute_total: bool = False,
) -> QueryResult:
    """Convenience wrapper around :class:`QueryEngine` for a single query."""
    engine = QueryEngine(
        allowed_roots,
        max_rows=max_rows,
        max_bytes=max_bytes,
        timeout_seconds=timeout_seconds,
    )
    return engine.run(
        db_path, sql, params=params, compute_total=compute_total
    )


def _parse_scalar(raw: str) -> Any:
    lowered = raw.strip().lower()
    if lowered in {"null", "none"}:
        return None
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if _INT_RE.match(raw):
        try:
            return int(raw)
        except ValueError:
            return raw
    if _FLOAT_RE.match(raw):
        try:
            return float(raw)
        except ValueError:
            return raw
    return raw


def _parse_params(args: argparse.Namespace, parser: argparse.ArgumentParser) -> Any:
    if args.params_json is not None and args.param:
        parser.error("--params-json cannot be combined with --param")
    if args.params_json is not None:
        if len(args.params_json) > SQL_MAX_LENGTH:
            parser.error("--params-json is too large")
        try:
            parsed = json.loads(args.params_json)
        except json.JSONDecodeError as exc:
            parser.error(f"--params-json is not valid JSON: {exc.msg}")
        if not isinstance(parsed, (dict, list)):
            parser.error("--params-json must be a JSON object or array")
        return parsed
    params: dict[str, Any] = {}
    for item in args.param or ():
        name, separator, value = item.partition("=")
        if not separator or not name.strip():
            parser.error("--param must use NAME=VALUE")
        params[name.strip()] = _parse_scalar(value)
    return params


def _read_sql_file(path_text: str) -> str:
    path = Path(path_text).expanduser()
    try:
        if not path.is_file():
            raise QueryError("SQL file does not exist")
        if path.stat().st_size > SQL_MAX_LENGTH:
            raise QueryLimitError("SQL file exceeds the SQL length limit")
        return path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise QueryError(f"cannot read SQL file: {_bounded_text(exc)}") from exc
    except UnicodeDecodeError as exc:
        raise QueryError("SQL file is not valid UTF-8") from exc


def _emit(stream, text: str, cap: int) -> None:
    try:
        stream.reconfigure(encoding="utf-8")
    except (AttributeError, OSError, ValueError):
        pass
    stream.write(text)
    if len(text.encode("utf-8")) + 1 <= cap:
        stream.write("\n")
    stream.flush()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backtest_lab.full_archive.query",
        description=(
            "Run one bounded read-only SELECT/WITH query against a FULL run "
            "SQLite archive below an allowlisted run root."
        ),
    )
    parser.add_argument("--db", required=True, help="research.sqlite path")
    parser.add_argument(
        "--root",
        action="append",
        default=None,
        metavar="DIR",
        help=(
            "allowlisted run root (repeatable); defaults to BACKTEST_LAB_RUNS_ROOT "
            "or <repo>/runs"
        ),
    )
    parser.add_argument("--sql", help="single SELECT/WITH statement")
    parser.add_argument("--sql-file", help="UTF-8 file containing the statement")
    parser.add_argument(
        "--tables",
        action="store_true",
        help="list user tables and views instead of running --sql",
    )
    parser.add_argument(
        "--param",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="named parameter; numbers/null/true/false are parsed, else text",
    )
    parser.add_argument(
        "--params-json",
        help="JSON object or array of bind parameters",
    )
    parser.add_argument(
        "--max-rows",
        type=int,
        default=DEFAULT_MAX_ROWS,
        help="row cap, at most 100 (default 5)",
    )
    parser.add_argument(
        "--max-bytes",
        type=int,
        default=DEFAULT_MAX_BYTES,
        help="UTF-8 byte cap, at most 10000 (default 10000)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help="progress timeout in seconds, at most 30 (default 30)",
    )
    parser.add_argument(
        "--compute-total",
        action="store_true",
        help="compute the full result count even when rows are truncated",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point; returns 0 on success and 1 on a query failure."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.tables:
        if args.sql is not None or args.sql_file is not None:
            parser.error("--tables cannot be combined with --sql/--sql-file")
        statement = _LIST_TABLES_SQL
    else:
        if (args.sql is None) == (args.sql_file is None):
            parser.error("provide exactly one of --sql or --sql-file")
        statement = args.sql if args.sql is not None else args.sql_file or ""
    try:
        limits = _make_limits(args.max_rows, args.max_bytes, args.timeout)
    except (TypeError, ValueError) as exc:
        parser.error(str(exc))
    params = _parse_params(args, parser)

    try:
        if args.sql_file is not None:
            statement = _read_sql_file(args.sql_file)
        engine = QueryEngine(
            args.root,
            max_rows=limits.max_rows,
            max_bytes=limits.max_bytes,
            timeout_seconds=limits.timeout_seconds,
        )
        result = engine.run(
            args.db,
            statement,
            params=params,
            compute_total=args.compute_total,
        )
    except QueryError as exc:
        _emit(sys.stderr, format_error(exc, limits), limits.max_bytes)
        return 1
    except Exception as exc:  # pragma: no cover - defensive CLI boundary
        _emit(sys.stderr, format_error(exc, limits), limits.max_bytes)
        return 1
    _emit(sys.stdout, result.text, limits.max_bytes)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
