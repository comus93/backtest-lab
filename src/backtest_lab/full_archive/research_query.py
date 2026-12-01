"""Bounded, read-only access to FULL research CSV outputs and LITE raw CSVs.

AI-facing raw-data analysis is SQLite-only (section 8 of
``doc/database/specifications.md``).  This module therefore has two distinct
paths:

* **Research outputs** (the small generated ``research/*.csv`` artifacts) stay
  readable through the bounded CSV query path: at most 100 rows *and* 10,000
  UTF-8 bytes including metadata, an explicit truncation/total indicator and a
  30-second timeout.  Any CSV outside a direct ``research`` directory is
  treated as raw input and rejected here; raw data must not be exposed as CSV
  rows.
* **LITE raw CSV analysis** is converted programmatically into a temporary
  SQLite database and then queried through
  :class:`backtest_lab.full_archive.query.QueryEngine` under the identical
  row/byte/timeout limits.  The CSV parser never returns result rows directly;
  callers submit parameterised ``SELECT``/``WITH`` SQL against the converted
  table, and the temporary database is removed on close.  No ``.csv`` result
  path is exposed.

The research CSV path canonicalises lexically, rejects symlinked components
and requires the resolved file to live below an allowlisted run root.  Only
regular ``.csv`` files are opened in read-only text mode; projection is
restricted to actual header names and filters to header names plus scalar
values.  Files are read until ``max_rows + 1`` matching rows or EOF, so
truncation is known without scanning a huge file; a scan cap reports an
unknown total.  There is deliberately no offset/page parameter and
``max_rows`` is always clamped to the contract maximum of 100 (default 5).

No function here prints raw files; callers receive the bounded JSON text plus
typed rows, and the CLI writes that same bounded text.
"""

from __future__ import annotations

import argparse
import csv
import math
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .query import (
    DEFAULT_MAX_BYTES,
    DEFAULT_TIMEOUT_SECONDS,
    HARD_MAX_BYTES,
    HARD_MAX_ROWS,
    MAX_CELL_CHARS,
    MIN_MAX_BYTES,
    QueryEngine,
    QueryError,
    QueryLimitError,
    QueryLimits,
    QueryResult,
    QuerySecurityError,
    QueryTimeout,
    _absolute_lexical,
    _bounded_text,
    _clamp_int,
    _clamp_timeout,
    _emit,
    _fit_and_render,
    _is_link,
    _is_within,
    _safe_text,
    _truncate_string,
    default_allowed_roots,
    format_error,
)

__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_ROWS",
    "DEFAULT_TIMEOUT_SECONDS",
    "HARD_MAX_BYTES",
    "HARD_MAX_ROWS",
    "MAX_SCAN_ROWS",
    "QueryError",
    "QueryLimitError",
    "QueryLimits",
    "QueryResult",
    "QuerySecurityError",
    "QueryTimeout",
    "ResearchQueryEngine",
    "CSV_TABLE",
    "CsvConversion",
    "LiteQueryEngine",
    "convert_csv_to_sqlite",
    "format_error",
    "main",
    "query_lite_csv",
    "query_research_csv",
]

DEFAULT_MAX_ROWS = 5
"""Routine CSV replies default to five rows; the contract maximum is 100."""

MAX_HEADER_COLUMNS = 256
MAX_SELECTED_COLUMNS = 256
MAX_FILTERS = 16
MAX_FILTER_VALUES = 64
MAX_SCAN_ROWS = 50_000
MAX_LINE_BYTES = 2 * 1024 * 1024
_READ_CHUNK = 64 * 1024

CSV_TABLE = "data"
_TABLE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_INT_CELL_RE = re.compile(r"^[+-]?(?:0|[1-9]\d*)$")
_FLOAT_CELL_RE = re.compile(
    r"^[+-]?(?:(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?|\d+[eE][+-]?\d+)$"
)
_INSERT_BATCH = 1_000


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


def _reject_linked_components(path: Path) -> None:
    anchor = Path(path.anchor) if path.anchor else Path()
    parts = path.parts[1:] if path.anchor else path.parts
    current = anchor
    for part in parts:
        current = current / part
        if _is_link(current):
            raise QuerySecurityError(
                "symlinked CSV or root paths are not permitted"
            )


def _canonical_root(root: Path) -> Path:
    lexical = _absolute_lexical(root)
    _reject_linked_components(lexical)
    try:
        resolved = lexical.resolve(strict=True)
    except OSError as exc:
        raise QuerySecurityError(
            f"allowed run root is unavailable: {_bounded_text(exc)}"
        ) from exc
    if not resolved.is_dir():
        raise QuerySecurityError("allowed run root must be a directory")
    return resolved


def _canonical_roots(
    allowed_roots: Iterable[str | os.PathLike[str]] | None,
) -> tuple[Path, ...]:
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
    return tuple(canonical)


def _resolve_csv_file(
    csv_path: str | os.PathLike[str], roots: Sequence[Path]
) -> Path:
    lexical = _absolute_lexical(Path(csv_path))
    _reject_linked_components(lexical)
    try:
        resolved = lexical.resolve(strict=True)
    except OSError as exc:
        raise QueryError(
            f"CSV file is unavailable: {_bounded_text(exc)}"
        ) from exc
    if not resolved.is_file():
        raise QueryError("CSV path must be a regular file")
    if resolved.suffix.lower() != ".csv":
        raise QueryError("only .csv files are queryable")
    if not any(_is_within(resolved, root) for root in roots):
        raise QuerySecurityError("CSV path is outside the allowed run root")
    return resolved


def _is_research_csv(resolved: Path) -> bool:
    """Return whether a CSV is a generated research output, not raw input."""

    return resolved.parent.name == "research"


def _check_deadline(deadline: float, timeout_seconds: float) -> None:
    if time.monotonic() >= deadline:
        raise QueryTimeout(f"query exceeded the {timeout_seconds:g}s timeout")


def _iter_lines(handle, deadline: float, timeout_seconds: float):
    """Yield physical lines while checking the deadline and line size."""
    buffer = ""
    while True:
        _check_deadline(deadline, timeout_seconds)
        chunk = handle.read(_READ_CHUNK)
        if not chunk:
            if buffer:
                yield buffer
            return
        buffer += chunk
        while True:
            index = buffer.find("\n")
            if index < 0:
                break
            line = buffer[: index + 1]
            buffer = buffer[index + 1 :]
            _check_deadline(deadline, timeout_seconds)
            yield line
        if len(buffer) > MAX_LINE_BYTES:
            raise QueryLimitError(
                f"CSV row exceeds the {MAX_LINE_BYTES}-byte line limit"
            )


def _read_header(reader) -> tuple[str, ...]:
    try:
        header = next(reader)
    except StopIteration as exc:
        raise QueryError("CSV file is empty") from exc
    if not header:
        raise QueryError("CSV header is empty")
    if len(header) > MAX_HEADER_COLUMNS:
        raise QueryLimitError(
            f"CSV header has more than {MAX_HEADER_COLUMNS} columns"
        )
    names: list[str] = []
    for index, raw in enumerate(header):
        text = raw if isinstance(raw, str) else _safe_text(raw)
        if "\x00" in text:
            raise QuerySecurityError("NUL characters are not permitted in headers")
        name = _safe_text(text)
        if not name:
            raise QueryError(f"CSV header column {index + 1} is empty")
        names.append(name)
    if len(set(names)) != len(names):
        raise QueryError("CSV header contains duplicate column names")
    return tuple(names)


def _resolve_selection(
    columns: Any, header: Sequence[str]
) -> tuple[tuple[int, ...], tuple[str, ...]]:
    if columns is None:
        return tuple(range(len(header))), tuple(header)
    if isinstance(columns, (str, bytes, bytearray)):
        raise QueryError("columns must be a sequence of column names")
    if isinstance(columns, Mapping):
        raise QueryError("columns must be a sequence of column names")
    try:
        iterator = iter(columns)
    except TypeError as exc:
        raise QueryError("columns must be a sequence of column names") from exc
    requested: list[str] = []
    for item in iterator:
        if len(requested) >= MAX_SELECTED_COLUMNS:
            raise QueryLimitError(
                f"at most {MAX_SELECTED_COLUMNS} columns may be selected"
            )
        requested.append(item)
    if not requested:
        raise QueryError("columns must not be empty")
    positions = {name: index for index, name in enumerate(header)}
    selected: list[int] = []
    seen: set[str] = set()
    for item in requested:
        if not isinstance(item, str):
            raise QueryError("column names must be strings")
        if "\x00" in item:
            raise QuerySecurityError("NUL characters are not permitted in columns")
        if item not in positions:
            raise QueryError(f"unknown column: {_bounded_text(item, 80)}")
        if item in seen:
            raise QueryError(f"duplicate column: {_bounded_text(item, 80)}")
        seen.add(item)
        selected.append(positions[item])
    return tuple(selected), tuple(header[index] for index in selected)


def _filter_text(value: Any, column: str) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    if isinstance(value, str):
        if "\x00" in value:
            raise QuerySecurityError("NUL characters are not permitted in filters")
        if len(value) > MAX_CELL_CHARS:
            raise QueryError(
                f"filter value for {_bounded_text(column, 80)} is too long"
            )
        return value
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise QueryError("filter numbers must be finite")
        return str(value)
    raise QueryError(
        "filter values must be strings, numbers, booleans, null or "
        "a sequence of those"
    )


def _filter_values(raw: Any, column: str) -> frozenset[str]:
    if (
        isinstance(raw, (str, bytes, bytearray, memoryview))
        or raw is None
        or isinstance(raw, (bool, int, float))
    ):
        items = [raw]
    else:
        if isinstance(raw, Mapping):
            raise QueryError("filter values cannot be mappings")
        try:
            iterator = iter(raw)
        except TypeError as exc:
            raise QueryError(
                "filter values must be scalars or sequences of scalars"
            ) from exc
        items = []
        for item in iterator:
            if len(items) >= MAX_FILTER_VALUES:
                raise QueryLimitError(
                    f"at most {MAX_FILTER_VALUES} values are allowed per filter"
                )
            items.append(item)
        if not items:
            raise QueryError("filter value sequences must not be empty")
    return frozenset(_filter_text(item, column) for item in items)


def _prepare_filters(
    filters: Any, header: Sequence[str]
) -> tuple[tuple[int, frozenset[str]], ...]:
    if filters is None:
        return ()
    if not isinstance(filters, Mapping):
        raise QueryError("filters must be a mapping of column to value(s)")
    if len(filters) > MAX_FILTERS:
        raise QueryLimitError(f"at most {MAX_FILTERS} filters are allowed")
    positions = {name: index for index, name in enumerate(header)}
    prepared: list[tuple[int, frozenset[str]]] = []
    for column, raw in filters.items():
        if len(prepared) >= MAX_FILTERS:
            raise QueryLimitError(f"at most {MAX_FILTERS} filters are allowed")
        if not isinstance(column, str):
            raise QueryError("filter column names must be strings")
        if "\x00" in column:
            raise QuerySecurityError("NUL characters are not permitted in filters")
        if column not in positions:
            raise QueryError(f"unknown filter column: {_bounded_text(column, 80)}")
        prepared.append((positions[column], _filter_values(raw, column)))
    return tuple(prepared)


class ResearchQueryEngine:
    """Run bounded read-only queries over research CSVs below run roots."""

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
        self._roots = _canonical_roots(roots)
        self.limits = _make_limits(max_rows, max_bytes, timeout_seconds)

    @property
    def allowed_roots(self) -> tuple[Path, ...]:
        return self._roots

    def _resolve_csv_path(self, csv_path: str | os.PathLike[str]) -> Path:
        resolved = _resolve_csv_file(csv_path, self._roots)
        if not _is_research_csv(resolved):
            raise QuerySecurityError(
                "raw CSV paths are not queryable here; convert the LITE CSV "
                "with query_lite_csv and query the temporary SQLite database"
            )
        return resolved

    def query(
        self,
        csv_path: str | os.PathLike[str],
        *,
        columns: Sequence[str] | None = None,
        filters: Mapping[str, Any] | None = None,
    ) -> QueryResult:
        """Read one research CSV and return a bounded response.

        ``columns`` selects header columns in request order.  ``filters`` maps
        a header column to a scalar or a sequence of scalars; a row matches when
        every filter has at least one equal value (equality is exact against the
        CSV cell text; ``None`` matches an empty cell and booleans render as
        ``true``/``false``).  There is no offset/page parameter by design.
        """
        started = time.monotonic()
        limits = self.limits
        deadline = started + limits.timeout_seconds
        resolved = self._resolve_csv_path(csv_path)

        rows: list[list[str]] = []
        rows_truncated = False
        cells_truncated = False
        scan_truncated = False
        columns_out: tuple[str, ...] = ()

        try:
            with resolved.open("r", encoding="utf-8-sig", newline="") as handle:
                lines = _iter_lines(handle, deadline, limits.timeout_seconds)
                reader = csv.reader(lines, strict=True)
                header = _read_header(reader)
                selected, columns_out = _resolve_selection(columns, header)
                prepared = _prepare_filters(filters, header)
                width = len(header)
                scanned = 0
                while True:
                    _check_deadline(deadline, limits.timeout_seconds)
                    try:
                        raw_row = next(reader)
                    except StopIteration:
                        break
                    if not raw_row:
                        continue
                    scanned += 1
                    if scanned > MAX_SCAN_ROWS:
                        scan_truncated = True
                        break
                    if len(raw_row) != width:
                        raise QueryError(
                            f"CSV row {scanned} has {len(raw_row)} fields; "
                            f"expected {width}"
                        )
                    if prepared and not all(
                        raw_row[index] in allowed
                        for index, allowed in prepared
                    ):
                        continue
                    projected: list[str] = []
                    for index in selected:
                        cell = raw_row[index]
                        if len(cell) > MAX_CELL_CHARS:
                            projected.append(
                                _truncate_string(cell, MAX_CELL_CHARS)
                            )
                            cells_truncated = True
                        else:
                            projected.append(_safe_text(cell))
                    rows.append(projected)
                    if len(rows) > limits.max_rows:
                        rows_truncated = True
                        break
        except QueryTimeout:
            raise
        except UnicodeDecodeError as exc:
            raise QueryError("CSV file is not valid UTF-8") from exc
        except csv.Error as exc:
            message = _bounded_text(exc)
            if "field limit" in message.lower():
                raise QueryLimitError(
                    "CSV field exceeds the parser limit"
                ) from exc
            raise QueryError(f"CSV parse error: {message}") from exc
        except OSError as exc:
            raise QueryError(
                f"cannot read CSV file: {_bounded_text(exc)}"
            ) from exc

        if len(rows) > limits.max_rows:
            rows = rows[: limits.max_rows]
            rows_truncated = True

        elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
        reasons: list[str] = []
        if rows_truncated:
            reasons.append("rows")
        if cells_truncated:
            reasons.append("cells")
        if scan_truncated:
            # Without a full scan the total is unknown, so report row
            # truncation as well as the scan limit itself.
            if "rows" not in reasons:
                reasons.append("rows")
            reasons.append("scan")

        payload: dict[str, Any] = {
            "columns": list(columns_out),
            "rows": rows,
            "returned_rows": len(rows),
            "truncated": False,
            "truncation_reasons": reasons,
            "total": None,
            "limits": limits.to_dict(),
            "elapsed_ms": elapsed_ms,
            "bytes": 0,
        }
        text = _fit_and_render(payload, limits.max_bytes, None)
        return QueryResult(
            columns=tuple(payload["columns"]),
            rows=tuple(tuple(row) for row in payload["rows"]),
            returned_rows=len(payload["rows"]),
            truncated=bool(payload["truncated"]),
            truncation_reasons=tuple(payload["truncation_reasons"]),
            total=payload["total"],
            elapsed_ms=payload["elapsed_ms"],
            limits=limits,
            text=text,
            byte_size=len(text.encode("utf-8")),
        )


@dataclass(frozen=True)
class CsvConversion:
    """Metadata for one programmatic CSV-to-SQLite conversion.

    Only the temporary database path and structural metadata are exposed; raw
    CSV rows are never returned to the caller.
    """

    db_path: Path
    table: str
    columns: tuple[str, ...]
    source_rows: int
    source_bytes: int


def _quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _cell_value(text: str) -> Any:
    if text == "":
        return None
    if _INT_CELL_RE.match(text):
        number = int(text)
        if -(2**63) <= number < 2**63:
            return number
        return text
    if _FLOAT_CELL_RE.match(text):
        number = float(text)
        if math.isfinite(number):
            return number
    return text


def convert_csv_to_sqlite(
    csv_path: str | os.PathLike[str],
    db_path: str | os.PathLike[str],
    *,
    table: str = CSV_TABLE,
    allowed_roots: Iterable[str | os.PathLike[str]] | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> CsvConversion:
    """Convert one raw LITE CSV into a temporary analysis SQLite database.

    The conversion is deterministic and programmatic: the header becomes the
    quoted column names, empty cells become ``NULL``, integer/float-shaped
    cells become SQLite numbers and every other cell stays text.  Result rows
    are never returned from this parser; callers query the database through
    :class:`LiteQueryEngine` under the bounded SQL contract.
    """

    if not _TABLE_NAME_RE.match(table):
        raise QueryError("table name must be a simple SQL identifier")
    seconds = _clamp_timeout(timeout_seconds)
    roots = _canonical_roots(allowed_roots)
    resolved = _resolve_csv_file(csv_path, roots)
    destination = Path(db_path)
    if destination.exists():
        raise QueryError("temporary analysis database already exists")
    destination.parent.mkdir(parents=True, exist_ok=True)

    started = time.monotonic()
    deadline = started + seconds
    source_bytes = resolved.stat().st_size
    connection = sqlite3.connect(destination)
    try:
        connection.execute("PRAGMA journal_mode = OFF")
        connection.execute("PRAGMA synchronous = OFF")
        with resolved.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.reader(handle, strict=True)
            header = _read_header(reader)
            width = len(header)
            quoted = ", ".join(_quote_identifier(name) for name in header)
            connection.execute(
                f"CREATE TABLE {_quote_identifier(table)} ({quoted})"
            )
            placeholders = ", ".join("?" for _ in range(width))
            insert_sql = (
                f"INSERT INTO {_quote_identifier(table)} VALUES ({placeholders})"
            )
            batch: list[tuple[Any, ...]] = []
            source_rows = 0
            for raw_row in reader:
                if not raw_row:
                    continue
                _check_deadline(deadline, seconds)
                if len(raw_row) != width:
                    raise QueryError(
                        f"CSV row {source_rows + 1} has {len(raw_row)} fields; "
                        f"expected {width}"
                    )
                values: list[Any] = []
                for cell in raw_row:
                    if "\x00" in cell:
                        raise QuerySecurityError(
                            "NUL characters are not permitted in CSV cells"
                        )
                    values.append(_cell_value(cell))
                batch.append(tuple(values))
                source_rows += 1
                if len(batch) >= _INSERT_BATCH:
                    connection.executemany(insert_sql, batch)
                    batch.clear()
            if batch:
                connection.executemany(insert_sql, batch)
        connection.commit()
    except UnicodeDecodeError as exc:
        connection.close()
        destination.unlink(missing_ok=True)
        raise QueryError("CSV file is not valid UTF-8") from exc
    except csv.Error as exc:
        connection.close()
        destination.unlink(missing_ok=True)
        message = _bounded_text(exc)
        if "field limit" in message.lower():
            raise QueryLimitError("CSV field exceeds the parser limit") from exc
        raise QueryError(f"CSV parse error: {message}") from exc
    except BaseException:
        connection.close()
        destination.unlink(missing_ok=True)
        raise
    connection.close()
    return CsvConversion(
        db_path=destination,
        table=table,
        columns=header,
        source_rows=source_rows,
        source_bytes=source_bytes,
    )


class LiteQueryEngine:
    """Convert one raw LITE CSV and run bounded SQLite queries over it.

    The CSV parser only prepares a temporary database; every AI-facing result
    comes from :class:`~backtest_lab.full_archive.query.QueryEngine`, which
    enforces the single-SELECT allowlist, read-only mode, row/byte caps and the
    30-second timeout.  The temporary database is deleted by :meth:`close`.
    """

    def __init__(
        self,
        csv_path: str | os.PathLike[str],
        *,
        allowed_roots: Iterable[str | os.PathLike[str]] | None = None,
        max_rows: int = DEFAULT_MAX_ROWS,
        max_bytes: int = DEFAULT_MAX_BYTES,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        limits = _make_limits(max_rows, max_bytes, timeout_seconds)
        self._tempdir = Path(tempfile.mkdtemp(prefix="backtest_lab_lite_"))
        try:
            self.conversion = convert_csv_to_sqlite(
                csv_path,
                self._tempdir / "analysis.sqlite",
                allowed_roots=allowed_roots,
                timeout_seconds=limits.timeout_seconds,
            )
            self._engine = QueryEngine(
                [self._tempdir],
                max_rows=limits.max_rows,
                max_bytes=limits.max_bytes,
                timeout_seconds=limits.timeout_seconds,
            )
        except BaseException:
            shutil.rmtree(self._tempdir, ignore_errors=True)
            raise
        self.limits = limits

    @property
    def columns(self) -> tuple[str, ...]:
        return self.conversion.columns

    @property
    def source_rows(self) -> int:
        return self.conversion.source_rows

    def query(
        self,
        sql: str,
        *,
        params: Mapping[str, Any] | Sequence[Any] | None = None,
        compute_total: bool = False,
    ) -> QueryResult:
        """Run one bounded read-only SELECT over the converted CSV table."""

        return self._engine.run(
            self.conversion.db_path,
            sql,
            params=params,
            compute_total=compute_total,
        )

    def close(self) -> None:
        if self._tempdir is not None:
            shutil.rmtree(self._tempdir, ignore_errors=True)
            self._tempdir = None  # type: ignore[assignment]

    def __enter__(self) -> "LiteQueryEngine":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()


def query_lite_csv(
    csv_path: str | os.PathLike[str],
    sql: str,
    *,
    params: Mapping[str, Any] | Sequence[Any] | None = None,
    allowed_roots: Iterable[str | os.PathLike[str]] | None = None,
    max_rows: int = DEFAULT_MAX_ROWS,
    max_bytes: int = DEFAULT_MAX_BYTES,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    compute_total: bool = False,
) -> QueryResult:
    """Convert one raw LITE CSV and return one bounded SQL query result."""

    engine = LiteQueryEngine(
        csv_path,
        allowed_roots=allowed_roots,
        max_rows=max_rows,
        max_bytes=max_bytes,
        timeout_seconds=timeout_seconds,
    )
    try:
        return engine.query(sql, params=params, compute_total=compute_total)
    finally:
        engine.close()


def query_research_csv(
    csv_path: str | os.PathLike[str],
    *,
    columns: Sequence[str] | None = None,
    filters: Mapping[str, Any] | None = None,
    allowed_roots: Iterable[str | os.PathLike[str]] | None = None,
    max_rows: int = DEFAULT_MAX_ROWS,
    max_bytes: int = DEFAULT_MAX_BYTES,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> QueryResult:
    """Convenience wrapper around :class:`ResearchQueryEngine`."""
    engine = ResearchQueryEngine(
        allowed_roots,
        max_rows=max_rows,
        max_bytes=max_bytes,
        timeout_seconds=timeout_seconds,
    )
    return engine.query(csv_path, columns=columns, filters=filters)


def _parse_filter_args(items: Sequence[str]) -> dict[str, list[str]] | None:
    if not items:
        return None
    filters: dict[str, list[str]] = {}
    for item in items:
        name, separator, value = item.partition("=")
        if not separator or not name:
            raise QueryError("--filter must use NAME=VALUE")
        filters.setdefault(name, []).append(value)
    return filters


def _parse_param_args(items: Sequence[str]) -> dict[str, str] | None:
    if not items:
        return None
    params: dict[str, str] = {}
    for item in items:
        name, separator, value = item.partition("=")
        if not separator or not name:
            raise QueryError("--param must use NAME=VALUE")
        params[name] = value
    return params


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backtest_lab.full_archive.research_query",
        description=(
            "Read one bounded research CSV below an allowlisted run root, or "
            "convert one raw LITE CSV to temporary SQLite and run bounded SQL. "
            "One call returns at most 100 rows and 10,000 UTF-8 bytes."
        ),
    )
    parser.add_argument("--file", required=True, help="CSV path")
    parser.add_argument(
        "--sql",
        default=None,
        help=(
            "SQL SELECT/WITH over the temporary table 'data' converted from a "
            "raw LITE CSV; when omitted only research/*.csv is readable"
        ),
    )
    parser.add_argument(
        "--param",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="SQL parameter for --sql (repeatable; values are text)",
    )
    parser.add_argument(
        "--root",
        action="append",
        default=None,
        metavar="DIR",
        help=(
            "allowlisted run root (repeatable); defaults to "
            "BACKTEST_LAB_RUNS_ROOT or <repo>/runs"
        ),
    )
    parser.add_argument(
        "--column",
        action="append",
        default=[],
        metavar="NAME",
        help="select a header column (repeatable; default: all columns)",
    )
    parser.add_argument(
        "--filter",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="exact-match filter; repeat the same NAME to OR values",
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
        help="read timeout in seconds, at most 30 (default 30)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point; returns 0 on success and 1 on a query failure."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        limits = _make_limits(args.max_rows, args.max_bytes, args.timeout)
    except (TypeError, ValueError) as exc:
        parser.error(str(exc))
    try:
        if args.sql is not None:
            if args.column or args.filter:
                raise QueryError("--column/--filter apply only to research CSV mode")
            result = query_lite_csv(
                args.file,
                args.sql,
                params=_parse_param_args(args.param),
                allowed_roots=args.root,
                max_rows=limits.max_rows,
                max_bytes=limits.max_bytes,
                timeout_seconds=limits.timeout_seconds,
            )
        else:
            result = ResearchQueryEngine(
                args.root,
                max_rows=limits.max_rows,
                max_bytes=limits.max_bytes,
                timeout_seconds=limits.timeout_seconds,
            ).query(
                args.file,
                columns=args.column or None,
                filters=_parse_filter_args(args.filter),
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
