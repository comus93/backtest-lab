"""Deterministic research-output exporter for FULL run SQLite archives.

The exporter is deliberately read-only: it opens ``db_path`` through SQLite's
``mode=ro`` URI, reads only the ``source_*`` mirror tables (which retain the
original CSV headers and values), and writes the contract CSVs into
``research_dir``.  It never writes ``manifest.json`` or ``verification.json``;
the orchestrator owns those files and the run-level status decisions.

Canonical outputs (core columns first, in contract order, source columns that
are not consumed by the canonical projection appended afterwards):

* ``summary.csv`` -- one row per case
* ``comparison.csv`` -- one row per left/right case pair
* ``annual.csv`` -- one row per case/year

Source-faithful exports (original source headers, stable sort keys):

* ``segments.csv`` -- chronological segments
* ``exposure_capture.csv``
* ``exposure_return_covariance.csv``
* ``fills_by_return_sign.csv``
* ``yearly_performance.csv``

Conditional exports:

* ``regime.csv`` and ``weakness_events.csv`` are always written.  With no
  caller-approved rule description they contain only the contract header and
  are reported as ``blocked``/``pending``; they are never reported as a
  completed analysis with zero events.  The caller may pass approved rules
  plus already-computed rows.  This module does not define thresholds, detect
  events, or approve rules.
"""

from __future__ import annotations

import csv
import hashlib
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

__all__ = [
    "ExportError",
    "EXPORTER_VERSION",
    "SUMMARY_HEADER",
    "COMPARISON_HEADER",
    "ANNUAL_HEADER",
    "REGIME_HEADER",
    "WEAKNESS_HEADER",
    "export_research",
]

EXPORTER_VERSION = "1.0.0"

STATUS_COMPLETED = "completed"
STATUS_BLOCKED = "blocked"
STATUS_PENDING = "pending"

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
)

WEAKNESS_HEADER = (
    "event_id",
    "case_id",
    "benchmark_case_id",
    "event_type",
    "rule_id",
    "start_date",
    "trough_date",
    "end_date",
    "is_open",
    "asset_return",
    "strategy_return",
    "benchmark_return",
    "relative_return",
    "start_exposure",
    "end_exposure",
)


class ExportError(RuntimeError):
    """Raised when the source archive cannot satisfy the export contract."""


# Canonical column -> source column (or a derived-value callable).  The source
# tables mirror the original CSV headers, so these names are exactly the CSV
# headers captured by the ingestion step.
SourceValue = str | Callable[[Mapping[str, Any]], Any]

SUMMARY_SOURCE: Mapping[str, SourceValue] = {
    "case_id": "case_id",
    "asset_id": "asset",
    "strategy_label": "strategy",
    "case_kind": "kind",
    "start_date": "start_date",
    "end_date": "end_date",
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

COMPARISON_SOURCE: Mapping[str, SourceValue] = {
    "comparison_id": lambda row: f"{row['left_case_id']}::{row['right_case_id']}",
    "left_case_id": "left_case_id",
    "right_case_id": "right_case_id",
    "benchmark_type": "right_kind",
    "is_ex_post": "matched_is_ex_post",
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

ANNUAL_SOURCE: Mapping[str, SourceValue] = {
    "case_id": "case_id",
    "year": "year",
    "start_date": "start",
    "end_date": "end",
    "return": "return",
    "max_drawdown": "max_drawdown",
    "sharpe": "sharpe",
    "avg_exposure": "avg_exposure",
    "n_observations": "n_days",
    "is_partial": "is_partial",
}


@dataclass(frozen=True)
class _Projection:
    filename: str
    table: str
    header: tuple[str, ...]
    source: Mapping[str, SourceValue]
    sort_keys: tuple[str, ...]
    unique_keys: tuple[str, ...] = ()


_PROJECTIONS = (
    _Projection(
        "summary.csv",
        "source_performance_summary",
        SUMMARY_HEADER,
        SUMMARY_SOURCE,
        ("case_id",),
        ("case_id",),
    ),
    _Projection(
        "comparison.csv",
        "source_comparative",
        COMPARISON_HEADER,
        COMPARISON_SOURCE,
        ("left_case_id", "right_case_id"),
        ("comparison_id",),
    ),
    _Projection(
        "annual.csv",
        "source_annual",
        ANNUAL_HEADER,
        ANNUAL_SOURCE,
        ("case_id", "year"),
        ("case_id", "year"),
    ),
)

# filename, source table, preferred stable sort keys (filtered to columns that
# actually exist).  Headers are the exact source headers in source order.
_DIAGNOSTIC_EXPORTS = (
    ("segments.csv", "source_segments", ("case_id", "start", "end", "segment")),
    ("exposure_capture.csv", "source_exposure_capture", ("case_id",)),
    (
        "exposure_return_covariance.csv",
        "source_exposure_return_covariance",
        ("case_id",),
    ),
    (
        "fills_by_return_sign.csv",
        "source_fills_by_return_sign",
        ("case_id", "sampled_return_sign"),
    ),
    ("yearly_performance.csv", "source_yearly_performance", ("case_id", "year")),
)

_REQUIRED_TABLES = tuple(spec.table for spec in _PROJECTIONS) + tuple(
    table for _, table, _ in _DIAGNOSTIC_EXPORTS
)

_CONDITIONAL_SPECS = {
    "regime": ("regime.csv", REGIME_HEADER, ("case_id", "regime_id", "rule_id")),
    "weakness": ("weakness_events.csv", WEAKNESS_HEADER, ("event_id",)),
}


def _quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    if not db_path.is_file():
        raise ExportError(f"SQLite archive not found: {db_path}")
    uri = db_path.resolve().as_uri() + "?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True)
        connection.row_factory = sqlite3.Row
    except sqlite3.Error as exc:  # pragma: no cover - OS/URI failure path
        raise ExportError(f"cannot open SQLite archive read-only: {db_path}") from exc
    return connection


def _table_names(connection: sqlite3.Connection) -> set[str]:
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
    ).fetchall()
    return {str(row[0]) for row in rows}


def _table_columns(
    connection: sqlite3.Connection, table: str
) -> list[tuple[str, str]]:
    rows = connection.execute(
        "SELECT name FROM pragma_table_info(?)", (table,)
    ).fetchall()
    columns: list[tuple[str, str]] = []
    seen: set[str] = set()
    for row in rows:
        actual = str(row[0])
        normalized = actual.lstrip("\ufeff")
        if normalized in seen:
            raise ExportError(
                f"{table}: duplicate source column after BOM normalization: "
                f"{normalized!r}"
            )
        seen.add(normalized)
        columns.append((actual, normalized))
    if not columns:
        raise ExportError(f"{table}: no columns found")
    return columns


def _iter_source_rows(
    connection: sqlite3.Connection,
    table: str,
    columns: Sequence[tuple[str, str]],
    sort_keys: Sequence[str],
) -> Iterable[dict[str, Any]]:
    actual_by_normalized = {normalized: actual for actual, normalized in columns}
    select_list = ", ".join(_quote_identifier(actual) for actual, _ in columns)
    sql = f"SELECT {select_list} FROM {_quote_identifier(table)}"
    order_columns = [
        _quote_identifier(actual_by_normalized[key])
        for key in sort_keys
        if key in actual_by_normalized
    ]
    if order_columns:
        sql += " ORDER BY " + ", ".join(order_columns)
    for row in connection.execute(sql):
        yield {normalized: row[actual] for actual, normalized in columns}


def _sort_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


def _stable_sort(
    rows: Sequence[dict[str, Any]], keys: Sequence[str]
) -> list[dict[str, Any]]:
    if not keys:
        return list(rows)
    return sorted(
        rows, key=lambda row: tuple(_sort_text(row.get(key)) for key in keys)
    )


def _check_unique(
    rows: Sequence[dict[str, Any]], keys: Sequence[str], filename: str
) -> None:
    if not keys:
        return
    seen: set[tuple[str, ...]] = set()
    for row in rows:
        key = tuple(_sort_text(row.get(name)) for name in keys)
        if key in seen:
            raise ExportError(
                f"{filename}: duplicate stable key ({', '.join(keys)}): {key!r}"
            )
        seen.add(key)


def _projection_header(
    filename: str,
    columns: Sequence[tuple[str, str]],
    header: Sequence[str],
    source: Mapping[str, SourceValue],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    available = {normalized for _, normalized in columns}
    consumed = {
        value for value in source.values() if isinstance(value, str)
    }
    missing = sorted(consumed - available)
    if missing:
        raise ExportError(
            f"{filename}: missing required source columns: {', '.join(missing)}"
        )
    unmapped = set(header) - set(source)
    if unmapped:
        raise ExportError(
            f"{filename}: canonical columns without a source mapping: "
            f"{', '.join(sorted(unmapped))}"
        )
    extensions = tuple(
        normalized
        for _, normalized in columns
        if normalized not in consumed
    )
    collisions = sorted(set(extensions) & set(header))
    if collisions:
        raise ExportError(
            f"{filename}: source extension columns collide with canonical "
            f"headers: {', '.join(collisions)}"
        )
    return tuple(header) + extensions, extensions


def _project_table(
    connection: sqlite3.Connection, spec: _Projection
) -> tuple[tuple[str, ...], list[dict[str, Any]]]:
    columns = _table_columns(connection, spec.table)
    header, extensions = _projection_header(
        spec.filename, columns, spec.header, spec.source
    )
    rows: list[dict[str, Any]] = []
    for source_row in _iter_source_rows(
        connection, spec.table, columns, spec.sort_keys
    ):
        projected: dict[str, Any] = {}
        for name in spec.header:
            value = spec.source[name]
            projected[name] = (
                value(source_row) if callable(value) else source_row[value]
            )
        for name in extensions:
            projected[name] = source_row[name]
        rows.append(projected)
    rows = _stable_sort(rows, spec.sort_keys)
    _check_unique(rows, spec.unique_keys, spec.filename)
    return header, rows


def _read_source_table(
    connection: sqlite3.Connection,
    table: str,
    sort_keys: Sequence[str],
) -> tuple[tuple[str, ...], list[dict[str, Any]]]:
    columns = _table_columns(connection, table)
    header = tuple(normalized for _, normalized in columns)
    if "case_id" not in header:
        raise ExportError(f"{table}: source table must contain case_id")
    rows = list(_iter_source_rows(connection, table, columns, sort_keys))
    rows = _stable_sort(rows, sort_keys)
    return header, rows


def _cell(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return value


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_artifact(
    research_dir: Path,
    filename: str,
    header: Sequence[str],
    rows: Sequence[Mapping[str, Any]],
    status: str,
    reason: str | None,
) -> dict[str, Any]:
    path = research_dir / filename
    temp_path = path.with_name(path.name + ".tmp")
    try:
        with temp_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, lineterminator="\n")
            writer.writerow(header)
            for row in rows:
                writer.writerow([_cell(row.get(name)) for name in header])
        size = temp_path.stat().st_size
        digest = _sha256_file(temp_path)
        os.replace(temp_path, path)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    return {
        "path": str(path),
        "rows": len(rows),
        "bytes": size,
        "sha256": digest,
        "status": status,
        "reason": reason,
    }


def _normalize_rules(
    rules: Any, label: str
) -> dict[str, dict[str, Any]] | None:
    """Return approved rule_id -> opaque descriptor, or None when undefined.

    No interpretation of rule parameters (including thresholds) takes place
    here.  An empty sequence/mapping is an explicit statement that no rule has
    been approved.  Descriptors are passed through unchanged (apart from a
    normalized ``rule_id``) so the caller can record them in the manifest.
    """
    if rules is None:
        return None
    if isinstance(rules, str):
        items: list[Any] = [rules]
    elif isinstance(rules, Mapping):
        if "rule_id" in rules:
            items = [rules]
        else:
            items = [
                {"rule_id": str(rule_id), "parameters": parameters}
                for rule_id, parameters in rules.items()
            ]
    else:
        try:
            items = list(rules)
        except TypeError as exc:
            raise ExportError(
                f"{label}: rules must be a rule id, mapping, or iterable"
            ) from exc

    approved: dict[str, dict[str, Any]] = {}
    for item in items:
        if isinstance(item, str):
            rule_id = item.strip()
            descriptor: dict[str, Any] = {"rule_id": rule_id}
        elif isinstance(item, Mapping):
            descriptor = dict(item)
            raw_rule_id = descriptor.get("rule_id")
            if not isinstance(raw_rule_id, str) or not raw_rule_id.strip():
                raise ExportError(f"{label}: rule descriptor needs rule_id")
            rule_id = raw_rule_id.strip()
            descriptor["rule_id"] = rule_id
        else:
            raise ExportError(
                f"{label}: unsupported rule descriptor {type(item).__name__}"
            )
        if not rule_id:
            raise ExportError(f"{label}: rule_id must not be empty")
        if rule_id in approved and approved[rule_id] != descriptor:
            raise ExportError(
                f"{label}: conflicting descriptors for rule {rule_id!r}"
            )
        approved.setdefault(rule_id, descriptor)
    return approved


def _normalize_conditional_rows(
    label: str,
    header: Sequence[str],
    rows: Sequence[Any] | Iterable[Any],
    approved: Mapping[str, Any],
) -> tuple[tuple[str, ...], list[dict[str, Any]]]:
    core = set(header)
    normalized: list[dict[str, Any]] = []
    extension_order: list[str] = []
    for index, raw in enumerate(rows):
        if isinstance(raw, Mapping):
            if any(not isinstance(key, str) for key in raw):
                raise ExportError(f"{label}: row {index} has a non-string column")
            row = dict(raw)
            missing = core - set(row)
            if missing:
                raise ExportError(
                    f"{label}: row {index} missing columns: "
                    f"{', '.join(sorted(missing))}"
                )
            for key in row:
                if key not in core and key not in extension_order:
                    extension_order.append(key)
        elif isinstance(raw, (str, bytes)):
            raise ExportError(f"{label}: row {index} must be a mapping or sequence")
        else:
            try:
                values = list(raw)
            except TypeError as exc:
                raise ExportError(
                    f"{label}: row {index} must be a mapping or sequence"
                ) from exc
            if len(values) != len(header):
                raise ExportError(
                    f"{label}: row {index} has {len(values)} values; "
                    f"expected {len(header)}"
                )
            row = dict(zip(header, values))
        normalized.append(row)

    output_header = tuple(header) + tuple(extension_order)
    allowed = core | set(extension_order)
    for index, row in enumerate(normalized):
        if set(row) != allowed:
            missing = sorted(allowed - set(row))
            extra = sorted(set(row) - allowed)
            details: list[str] = []
            if missing:
                details.append("missing " + ", ".join(missing))
            if extra:
                details.append("unexpected " + ", ".join(extra))
            raise ExportError(
                f"{label}: row {index} columns inconsistent with "
                f"other rows ({'; '.join(details)})"
            )
        rule_id = row.get("rule_id")
        if rule_id is None or str(rule_id) not in approved:
            raise ExportError(
                f"{label}: row {index} uses unapproved rule_id {rule_id!r}"
            )

    return output_header, _stable_sort(
        normalized, _CONDITIONAL_SPECS[label][2]
    )


def _prepare_conditional(
    label: str,
    rules: Any,
    rows: Sequence[Any] | Iterable[Any] | None,
) -> tuple[
    tuple[str, ...],
    list[dict[str, Any]],
    str,
    str | None,
    list[dict[str, Any]],
]:
    _, header, _ = _CONDITIONAL_SPECS[label]
    if rows is not None:
        try:
            rows = list(rows)
        except TypeError as exc:
            raise ExportError(
                f"{label}: rows must be a sequence or iterable"
            ) from exc
    approved = _normalize_rules(rules, label)
    if approved is None:
        if rows:
            raise ExportError(
                f"{label}: rows supplied without approved rules"
            )
        return header, [], STATUS_BLOCKED, "rules_not_defined", []
    if not approved:
        if rows:
            raise ExportError(
                f"{label}: rows supplied but no rules are approved"
            )
        return header, [], STATUS_BLOCKED, "no_approved_rules", []
    descriptors = list(approved.values())
    if rows is None:
        return (
            header,
            [],
            STATUS_PENDING,
            "approved_rules_without_results",
            descriptors,
        )
    output_header, normalized_rows = _normalize_conditional_rows(
        label, header, rows, approved
    )
    reason = None if normalized_rows else "no_events"
    return (
        output_header,
        normalized_rows,
        STATUS_COMPLETED,
        reason,
        descriptors,
    )


def export_research(
    db_path: str | os.PathLike[str],
    research_dir: str | os.PathLike[str],
    *,
    regime_rules: Any = None,
    regime_rows: Sequence[Any] | Iterable[Any] | None = None,
    weakness_rules: Any = None,
    weakness_rows: Sequence[Any] | Iterable[Any] | None = None,
) -> dict[str, Any]:
    """Export the FULL research CSVs from a read-only run archive.

    ``*_rules`` are caller-approved rule descriptors: a rule id, a mapping of
    rule id to opaque parameters, or an iterable of ids/descriptors.  Passing
    ``None`` (undefined) or an empty collection (explicitly none approved)
    yields a header-only artifact with ``blocked`` status.  Passing approved
    rules but no rows yields ``pending``.  Passing rows requires approved
    rules and every row's ``rule_id`` must be among them.

    The return value contains overall ``status``, per-artifact
    path/rows/bytes/sha256/status/reason keyed by CSV filename, the
    ``analysis_rules`` used for regime/weakness (including opaque caller
    parameters), and ``limitations``.  No manifest or verification file is
    written.
    """
    database = Path(db_path)
    destination = Path(research_dir)

    connection = _connect_readonly(database)
    try:
        tables = _table_names(connection)
        missing_tables = [table for table in _REQUIRED_TABLES if table not in tables]
        if missing_tables:
            raise ExportError(
                "archive is missing source tables: " + ", ".join(missing_tables)
            )

        canonical: list[tuple[_Projection, tuple[str, ...], list[dict[str, Any]]]] = []
        for spec in _PROJECTIONS:
            header, rows = _project_table(connection, spec)
            canonical.append((spec, header, rows))

        diagnostics: list[
            tuple[str, tuple[str, ...], list[dict[str, Any]]]
        ] = []
        for filename, table, sort_keys in _DIAGNOSTIC_EXPORTS:
            header, rows = _read_source_table(connection, table, sort_keys)
            diagnostics.append((filename, header, rows))
    finally:
        connection.close()

    # Validate conditional inputs before creating/altering output files so an
    # unapproved or malformed analysis cannot leave a partial export.
    regime_header, regime_rows_out, regime_status, regime_reason, regime_rule_list = (
        _prepare_conditional("regime", regime_rules, regime_rows)
    )
    (
        weakness_header,
        weakness_rows_out,
        weakness_status,
        weakness_reason,
        weakness_rule_list,
    ) = _prepare_conditional("weakness", weakness_rules, weakness_rows)

    destination.mkdir(parents=True, exist_ok=True)

    artifacts: dict[str, dict[str, Any]] = {}
    for spec, header, rows in canonical:
        artifacts[spec.filename] = _write_artifact(
            destination,
            spec.filename,
            header,
            rows,
            STATUS_COMPLETED,
            None,
        )
    for filename, header, rows in diagnostics:
        artifacts[filename] = _write_artifact(
            destination,
            filename,
            header,
            rows,
            STATUS_COMPLETED,
            None,
        )
    artifacts["regime.csv"] = _write_artifact(
        destination,
        "regime.csv",
        regime_header,
        regime_rows_out,
        regime_status,
        regime_reason,
    )
    artifacts["weakness_events.csv"] = _write_artifact(
        destination,
        "weakness_events.csv",
        weakness_header,
        weakness_rows_out,
        weakness_status,
        weakness_reason,
    )

    statuses = {artifact["status"] for artifact in artifacts.values()}
    if STATUS_BLOCKED in statuses:
        overall_status = STATUS_BLOCKED
    elif STATUS_PENDING in statuses:
        overall_status = STATUS_PENDING
    else:
        overall_status = STATUS_COMPLETED

    analysis_rules = {
        "regime": {
            "artifact": "regime.csv",
            "status": regime_status,
            "reason": regime_reason,
            "rules": regime_rule_list,
            "rule_ids": [rule["rule_id"] for rule in regime_rule_list],
            "rows": len(regime_rows_out),
        },
        "weakness": {
            "artifact": "weakness_events.csv",
            "status": weakness_status,
            "reason": weakness_reason,
            "rules": weakness_rule_list,
            "rule_ids": [rule["rule_id"] for rule in weakness_rule_list],
            "rows": len(weakness_rows_out),
        },
    }

    limitations: list[str] = []
    for label, entry in analysis_rules.items():
        if entry["status"] != STATUS_COMPLETED:
            limitations.append(
                f"{label} analysis {entry['status']}: {entry['reason']}"
            )

    return {
        "db_path": str(database),
        "research_dir": str(destination),
        "exporter_version": EXPORTER_VERSION,
        "status": overall_status,
        "artifacts": artifacts,
        "analysis_rules": analysis_rules,
        "limitations": limitations,
    }
