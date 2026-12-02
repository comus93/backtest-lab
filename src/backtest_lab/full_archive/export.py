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
import json
import math
import os
import sqlite3
from dataclasses import dataclass
from datetime import date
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
    "STANDARD_EXPORTER_VERSION",
    "build_standard_research",
    "export_standard_research",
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


# ---------------------------------------------------------------------------
# Standard summary/annual exporter (FW-03)
# ---------------------------------------------------------------------------

STANDARD_EXPORTER_VERSION = "1.0.0"

# The v1 contract core columns are kept first; extension columns are appended
# deterministically after them.
STANDARD_SUMMARY_CORE = SUMMARY_HEADER

_PERIOD_ARTIFACTS = ("regime.csv", "underperformance_periods.csv")
_COMPLETED = "completed"


def _standard_csv_header(path: Path) -> list[str]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        return next(csv.reader(handle), [])


def _as_flag(value: Any) -> int:
    if isinstance(value, str):
        return 1 if value.strip().lower() in {"1", "true", "yes"} else 0
    return 1 if bool(value) else 0


def _float_or_none(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _metric_columns(records: Sequence[Mapping[str, Any]]) -> list[str]:
    columns: list[str] = []
    for record in records:
        metrics = record.get("metrics_json") or {}
        if not isinstance(metrics, Mapping):
            continue
        for key in sorted(metrics):
            name = str(key)
            if name in STANDARD_SUMMARY_CORE or name == "asset_symbol":
                continue
            if name not in columns:
                columns.append(name)
    return columns


def _standard_case_records(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    tables = _table_names(connection)
    missing = {"cases", "assets", "case_assets"} - tables
    if missing:
        raise ExportError(
            "Run database is missing canonical tables: " + ", ".join(sorted(missing))
        )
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
    records: list[dict[str, Any]] = []
    for row in rows:
        metrics: dict[str, Any] = {}
        raw_metrics = row[15]
        if raw_metrics:
            try:
                decoded = json.loads(str(raw_metrics))
            except json.JSONDecodeError as exc:
                raise ExportError(
                    f"cases.metrics_json is not valid JSON for {row[1]!r}"
                ) from exc
            if not isinstance(decoded, Mapping):
                raise ExportError(f"cases.metrics_json must be an object for {row[1]!r}")
            metrics = {str(key): value for key, value in decoded.items()}
        records.append(
            {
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
        )
    return records


def _select_cases(
    records: Sequence[dict[str, Any]],
    case_ids: Sequence[str] | None,
) -> list[dict[str, Any]]:
    if case_ids is None:
        return list(records)
    requested = [str(case_id) for case_id in case_ids]
    if len(set(requested)) != len(requested):
        raise ExportError("case_ids contains duplicates")
    by_id = {record["case_id"]: record for record in records}
    unknown = [case_id for case_id in requested if case_id not in by_id]
    if unknown:
        raise ExportError("unknown case_ids: " + ", ".join(sorted(unknown)))
    return [by_id[case_id] for case_id in requested]


def _summary_output(
    records: Sequence[Mapping[str, Any]],
) -> tuple[tuple[str, ...], list[dict[str, Any]]]:
    metrics_columns = _metric_columns(records)
    header = (*STANDARD_SUMMARY_CORE, "asset_symbol", *metrics_columns)
    rows: list[dict[str, Any]] = []
    for record in records:
        metrics = record.get("metrics_json") or {}
        row = {name: record.get(name) for name in STANDARD_SUMMARY_CORE}
        row["asset_symbol"] = record.get("asset_symbol")
        for name in metrics_columns:
            row[name] = metrics.get(name) if isinstance(metrics, Mapping) else None
        rows.append(row)
    return header, rows


def _comparison_sources(
    connection: sqlite3.Connection,
    records: Sequence[Mapping[str, Any]],
    pairs: Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    by_pk = {int(record["case_pk"]): record for record in records}
    sources: list[dict[str, Any]] = []
    if pairs is not None:
        for entry in pairs:
            if not isinstance(entry, Mapping):
                raise ExportError("comparison_pairs entries must be mappings")
            try:
                left = str(entry["left_case_id"])
                right = str(entry["right_case_id"])
            except KeyError as exc:
                raise ExportError(
                    "comparison_pairs entries require left_case_id and right_case_id"
                ) from exc
            sources.append({**entry, "left_case_id": left, "right_case_id": right})
        return sources
    if "case_benchmarks" not in _table_names(connection):
        return sources
    rows = connection.execute(
        "SELECT case_pk, benchmark_case_pk, benchmark_type, is_ex_post "
        "FROM case_benchmarks ORDER BY case_pk, benchmark_case_pk, benchmark_type"
    ).fetchall()
    for row in rows:
        left_pk = int(row[0])
        right_pk = int(row[1])
        if left_pk not in by_pk or right_pk not in by_pk:
            continue
        sources.append(
            {
                "left_case_id": by_pk[left_pk]["case_id"],
                "right_case_id": by_pk[right_pk]["case_id"],
                "benchmark_type": str(row[2]),
                "is_ex_post": int(row[3]),
            }
        )
    return sources


def _comparison_output(
    connection: sqlite3.Connection,
    records: Sequence[Mapping[str, Any]],
    pairs: Sequence[Mapping[str, Any]] | None,
) -> tuple[tuple[str, ...], list[dict[str, Any]]]:
    by_id = {str(record["case_id"]): record for record in records}
    sources = _comparison_sources(connection, records, pairs)
    rows: list[dict[str, Any]] = []
    extra_columns: list[str] = [
        "asset_symbol",
        "comparison",
        "left_kind",
        "right_kind",
    ]
    for entry in sources:
        left_id = str(entry["left_case_id"])
        right_id = str(entry["right_case_id"])
        left = by_id.get(left_id)
        right = by_id.get(right_id)
        missing = [case_id for case_id, case in ((left_id, left), (right_id, right)) if case is None]
        if missing:
            raise ExportError("comparison pairs reference unknown case_ids: " + ", ".join(sorted(missing)))
        if left_id == right_id:
            raise ExportError("comparison pairs require two distinct case_ids")
        left_cagr = _float_or_none(left["cagr"])
        right_cagr = _float_or_none(right["cagr"])
        left_mdd = _float_or_none(left["max_drawdown"])
        right_mdd = _float_or_none(right["max_drawdown"])
        left_sharpe = _float_or_none(left["sharpe"])
        right_sharpe = _float_or_none(right["sharpe"])
        left_exposure = _float_or_none(left["avg_actual_exposure"])
        right_exposure = _float_or_none(right["avg_actual_exposure"])
        benchmark_type = entry.get("benchmark_type")
        if benchmark_type is None:
            benchmark_type = (
                "buy_and_hold"
                if str(right["case_kind"]).strip().upper() == "BH"
                else "strategy"
            )
        row: dict[str, Any] = {
            "comparison_id": entry.get("comparison_id") or f"{left_id}::{right_id}",
            "left_case_id": left_id,
            "right_case_id": right_id,
            "benchmark_type": str(benchmark_type),
            "is_ex_post": _as_flag(entry.get("is_ex_post")),
            "cagr_left": left_cagr,
            "cagr_right": right_cagr,
            "cagr_diff": (
                left_cagr - right_cagr
                if left_cagr is not None and right_cagr is not None
                else None
            ),
            "max_drawdown_left": left_mdd,
            "max_drawdown_right": right_mdd,
            "max_drawdown_diff": (
                left_mdd - right_mdd
                if left_mdd is not None and right_mdd is not None
                else None
            ),
            "sharpe_left": left_sharpe,
            "sharpe_right": right_sharpe,
            "sharpe_diff": (
                left_sharpe - right_sharpe
                if left_sharpe is not None and right_sharpe is not None
                else None
            ),
            "avg_exposure_left": left_exposure,
            "avg_exposure_right": right_exposure,
            "avg_exposure_diff": (
                left_exposure - right_exposure
                if left_exposure is not None and right_exposure is not None
                else None
            ),
        }
        # The r01/r02 standard comparison artifact appends these descriptive
        # extension columns.  They are metadata only and never recalculate the
        # canonical left/right metrics above.
        left_kind = str(left["case_kind"])
        right_kind = str(right["case_kind"])
        row["asset_symbol"] = (
            entry.get("asset_symbol")
            or left.get("asset_symbol")
            or right.get("asset_symbol")
            or ""
        )
        row["comparison"] = (
            entry.get("comparison") or f"{left_kind}_vs_{right_kind}"
        )
        row["left_kind"] = entry.get("left_kind") or left_kind
        row["right_kind"] = entry.get("right_kind") or right_kind
        for key, value in entry.items():
            name = str(key)
            if name in row or name in {
                "left_case_id",
                "right_case_id",
                "comparison_id",
                "benchmark_type",
                "is_ex_post",
            }:
                continue
            row[name] = value
            if name not in extra_columns:
                extra_columns.append(name)
        rows.append(row)
    rows.sort(
        key=lambda row: (
            str(row["left_case_id"]),
            str(row["right_case_id"]),
            str(row["comparison_id"]),
        )
    )
    return (*COMPARISON_HEADER, *extra_columns), rows


def _standard_annual_rows(
    connection: sqlite3.Connection,
    records: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for record in records:
        case_pk = int(record["case_pk"])
        start_date = str(record["start_date"])
        end_date = str(record["end_date"])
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
                if not prestart and start_date <= stamp <= end_date
            }
        )
        for year in years:
            year_start = f"{year:04d}-01-01"
            year_end = f"{year:04d}-12-31"
            window = [
                item
                for item in parsed
                if not item[4]
                and year_start <= item[0] <= year_end
                and start_date <= item[0] <= end_date
            ]
            if not window:
                continue
            prior = [item for item in parsed if item[0] < year_start]
            if year == years[0] and parsed and parsed[0][4]:
                anchor = parsed[0]
            elif prior:
                anchor = prior[-1]
            else:
                anchor = window[0]
            path = [anchor[2], *(item[2] for item in window)]
            running_max = path[0]
            drawdowns: list[float] = []
            for value in path:
                running_max = max(running_max, value)
                if running_max != 0:
                    drawdowns.append(value / running_max - 1.0)
            daily = [
                path[index] / path[index - 1] - 1.0
                for index in range(1, len(path))
                if path[index - 1] != 0 and math.isfinite(path[index])
            ]
            daily = [value for value in daily if math.isfinite(value)]
            sharpe = float("nan")
            if len(daily) >= 2:
                mean = sum(daily) / len(daily)
                variance = sum((value - mean) ** 2 for value in daily) / (len(daily) - 1)
                if variance > 0:
                    sharpe = mean / math.sqrt(variance) * math.sqrt(252.0)
            exposures = [item[3] for item in window]
            first = date.fromisoformat(window[0][0][:10])
            last = date.fromisoformat(window[-1][0][:10])
            is_partial = (
                (first - date(year, 1, 1)).days > 7
                or (date(year, 12, 31) - last).days > 7
            )
            rows.append(
                {
                    "case_id": str(record["case_id"]),
                    "year": int(year),
                    "start_date": window[0][0],
                    "end_date": window[-1][0],
                    "return": path[-1] / path[0] - 1.0 if path[0] else None,
                    "max_drawdown": min(drawdowns) if drawdowns else None,
                    "sharpe": sharpe,
                    "avg_exposure": (
                        sum(exposures) / len(exposures) if exposures else None
                    ),
                    "n_observations": len(window),
                    "is_partial": 1 if is_partial else 0,
                }
            )
    rows.sort(key=lambda row: (str(row["case_id"]), int(row["year"])))
    return rows


def _write_standard_csv(
    research_dir: Path,
    filename: str,
    header: Sequence[str],
    rows: Sequence[Mapping[str, Any]],
    *,
    kind: str = "research_csv",
    status: str = _COMPLETED,
    reason: str | None = None,
    columns: Sequence[str] | None = None,
) -> dict[str, Any]:
    path = research_dir / filename
    temp = path.with_name(path.name + ".tmp")
    try:
        with temp.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, lineterminator="\n")
            writer.writerow(header)
            for row in rows:
                writer.writerow([_cell(row.get(name)) for name in header])
        size = temp.stat().st_size
        digest = _sha256_file(temp)
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    entry: dict[str, Any] = {
        "path": filename,
        "kind": kind,
        "rows": len(rows),
        "bytes": size,
        "sha256": digest,
        "status": status,
        "columns": list(columns if columns is not None else header),
    }
    if reason:
        entry["reason"] = reason
    return entry


def _period_entries(
    result: Mapping[str, Any],
    research_dir: Path,
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    reported = result.get("artifacts") or {}
    for name in _PERIOD_ARTIFACTS:
        path = research_dir / name
        if not path.is_file():
            continue
        reported_entry = (
            dict(reported.get(name)) if isinstance(reported, Mapping) and isinstance(reported.get(name), Mapping) else {}
        )
        rows = None
        raw_rows = reported_entry.get("rows")
        if raw_rows is not None:
            rows = int(raw_rows)
        if rows is None:
            with path.open("r", encoding="utf-8", newline="") as handle:
                rows = max(0, sum(1 for _ in handle) - 1)
        entry: dict[str, Any] = {
            "path": name,
            "kind": "period_csv",
            "rows": rows,
            "bytes": path.stat().st_size,
            "sha256": _sha256_file(path),
            "status": str(reported_entry.get("status") or _COMPLETED),
            "columns": _standard_csv_header(path),
        }
        for key, value in reported_entry.items():
            name_key = str(key)
            if name_key in {"path", "kind", "rows", "bytes", "sha256", "columns"}:
                continue
            entry[name_key] = value
        entries.append(entry)
    return entries


def _normalize_extra_artifacts(
    extra_artifacts: Sequence[Any] | None,
    research_dir: Path,
) -> list[dict[str, Any]]:
    if not extra_artifacts:
        return []
    root = research_dir.resolve()
    entries: list[dict[str, Any]] = []
    for item in extra_artifacts:
        if isinstance(item, (str, os.PathLike)):
            item = {"path": str(item)}
        if not isinstance(item, Mapping):
            raise ExportError("extra_artifacts entries must be mappings or paths")
        name = item.get("path")
        if not name:
            raise ExportError("extra_artifacts entries require a path")
        given = Path(str(name))
        if given.is_absolute():
            path = given.resolve()
            try:
                relative = path.relative_to(root)
            except ValueError as exc:
                raise ExportError(
                    f"extra artifact is outside the research directory: {path}"
                ) from exc
        else:
            path = (root / given).resolve()
            try:
                relative = path.relative_to(root)
            except ValueError as exc:
                raise ExportError(
                    f"extra artifact is outside the research directory: {path}"
                ) from exc
        if not path.is_file():
            raise ExportError(f"extra artifact is missing: {path}")
        entry: dict[str, Any] = {
            "path": relative.as_posix(),
            "kind": str(item.get("kind") or ("document" if path.suffix == ".json" else "research_csv")),
            "rows": item.get("rows"),
            "bytes": int(item.get("bytes", path.stat().st_size)),
            "sha256": str(item.get("sha256") or _sha256_file(path)),
            "status": str(item.get("status") or _COMPLETED),
        }
        if entry["rows"] is not None:
            entry["rows"] = int(entry["rows"])
        if path.suffix == ".csv":
            entry["columns"] = _standard_csv_header(path)
        entries.append(entry)
    return entries


def build_standard_research(
    db_path: str | os.PathLike[str],
    research_dir: str | os.PathLike[str],
    *,
    case_ids: Sequence[str] | None = None,
    comparison: bool = True,
    periods: bool = True,
    comparison_pairs: Sequence[Mapping[str, Any]] | None = None,
    extra_artifacts: Sequence[Any] | None = None,
    run_id: str | None = None,
    expected_cases: int | None = None,
) -> dict[str, Any]:
    """Write the common FULL Research Output CSVs from a schema-v3 Run DB.

    ``summary.csv`` and ``annual.csv`` are always produced.  ``comparison.csv``
    is produced from the supplied ``comparison_pairs`` or, when none are
    supplied, from the canonical ``case_benchmarks`` edges.  Period artifacts
    (``regime.csv``, ``underperformance_periods.csv``) are delegated to the
    shared :func:`periods.build_analysis` and are opt-in via ``periods``.

    The database is opened read-only and is never modified.  ``research_dir``
    must be an existing Run ``research/`` directory; this function never writes
    ``manifest.json`` or ``verification.json``.  ``run_id`` and
    ``expected_cases`` are optional consistency context: the former is echoed
    in the result, the latter fails the export when the count differs.
    """

    database = Path(db_path)
    destination = Path(research_dir)
    destination.mkdir(parents=True, exist_ok=True)
    connection = _connect_readonly(database)
    try:
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if version != 3:
            raise ExportError(f"Run user_version is {version}, expected 3")
        all_records = _standard_case_records(connection)
        records = _select_cases(all_records, case_ids)
        if not records:
            raise ExportError("Run archive contains no selected cases")
        if expected_cases is not None and len(records) != int(expected_cases):
            raise ExportError(
                f"selected case count {len(records)} != expected {int(expected_cases)}"
            )
        summary_header, summary_rows = _summary_output(records)
        annual_rows = _standard_annual_rows(connection, records)
        comparison_header: tuple[str, ...] | None = None
        comparison_rows: list[dict[str, Any]] = []
        if comparison or comparison_pairs is not None:
            comparison_header, comparison_rows = _comparison_output(
                connection, records, comparison_pairs
            )
    finally:
        connection.close()

    limitations: list[str] = []
    artifacts: list[dict[str, Any]] = [
        _write_standard_csv(
            destination, "summary.csv", summary_header, summary_rows
        )
    ]
    if comparison_header is not None:
        reason = None if comparison_rows else "no_comparison_pairs"
        if reason:
            limitations.append(
                "comparison.csv has no rows: no comparison pairs or case_benchmarks edges"
            )
        artifacts.append(
            _write_standard_csv(
                destination,
                "comparison.csv",
                comparison_header,
                comparison_rows,
                reason=reason,
            )
        )
    artifacts.append(
        _write_standard_csv(destination, "annual.csv", ANNUAL_HEADER, annual_rows)
    )

    status = _COMPLETED
    if periods:
        if comparison is False and comparison_pairs is None:
            pass
        from .periods import build_analysis as _build_period_analysis

        period_result = _build_period_analysis(
            database, destination, write_relative_paths=False
        )
        artifacts.extend(_period_entries(period_result, destination))
        period_status = str(period_result.get("status") or _COMPLETED)
        if period_status != _COMPLETED:
            status = "partial"
        limitations.extend(
            str(item) for item in (period_result.get("limitations") or ())
        )

    artifacts.extend(_normalize_extra_artifacts(extra_artifacts, destination))
    names = [entry["path"] for entry in artifacts]
    if len(set(names)) != len(names):
        raise ExportError("duplicate research artifact paths")

    return {
        "db_path": str(database),
        "research_dir": str(destination),
        "run_id": run_id,
        "exporter_version": STANDARD_EXPORTER_VERSION,
        "status": status,
        "artifacts": artifacts,
        "cases": len(records),
        "limitations": limitations,
    }


# Historical name used in the initial framework API proposal.
export_standard_research = build_standard_research
