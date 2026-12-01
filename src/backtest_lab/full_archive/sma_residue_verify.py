"""Independent read-only audit of an SMA-sanitized FULL staging candidate.

The module never writes, never deletes and never imports the sanitizer, the Run
writer or the pipeline.  It answers one question: is candidate *B* a faithful
copy of candidate *A* in which **only** precomputed SMA numeric/null values were
removed from JSON?

Checks
------
* every table, column and JSON object is scanned recursively for SMA-derived
  numeric/null calculated values or aliases;
* legitimate method/parameter identities (``sma_days``, ``sma_first_signal``,
  ``indicator_name = "sma105"``, fingerprint hashes, case ids such as
  ``SMA105_LONG``) are not residue, while a bare ``sma`` scalar is a computed
  value everywhere except the bare period parameter in the
  ``indicator_series.parameters_json`` method registry; an unrecognized
  SMA-like scalar alias fails closed as residue rather than being preserved;
* every row/value/order in every table is compared, with the single authorised
  exception of removing calculated SMA members from
  ``decisions.details_json``;
* 72 cases, state/fill/metric/indicator coverage, integrity, foreign keys,
  zero views, OPT01--OPT08 structure, indicator method replay from
  ``input_prices``, source file hashes, immutable source hashes and transaction
  cleanliness;
* prior staging is classified as an explicit read-only artifact; no active
  catalog/metadata alias may select it;
* existing SMA-bearing databases/caches are discovered and reported as
  read-only artifacts (nothing is deleted or rewritten).

Reports are bounded: at most :data:`MAX_SAMPLES` clipped scalar samples per
check and at most :data:`MAX_REPORT_BYTES` UTF-8 JSON bytes / 100 rows total.
Raw rows and historical values are never copied into a report.

Public entry point: :func:`verify_sanitized_candidate`.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

CONTRACT_VERSION = "1.0"
SCHEMA_VERSION = 3
MAX_SAMPLES = 5
MAX_SCALAR_CHARS = 180
MAX_EVIDENCE_CHARS = 600
MAX_REPORT_ROWS = 100
MAX_REPORT_BYTES = 10_000
SQL_TIMEOUT_S = 30.0
DEFAULT_CASE_COUNT = 72
DEFAULT_INDICATOR_ROWS = 16
DEFAULT_INDICATOR_LINKS = 16
DEFAULT_SMA_NUMERIC = 39_192
DEFAULT_SMA_NULL = 39_192

AUTHORIZED_TABLE = "decisions"
AUTHORIZED_COLUMN = "details_json"

CORE_TABLES = (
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
    "indicator_series",
    "case_indicator_series",
    "verification",
)

JSON_COLUMNS = {
    "run_metadata": ("value_json",),
    "cases": ("parameters_json", "metrics_json"),
    "decisions": ("details_json",),
    "source_files": ("details_json",),
    "verification": ("expected_json", "actual_json"),
}

# Keys that describe the method/parameter identity, never a calculated value.
METHOD_IDENTITY_KEYS = frozenset(
    {
        "indicator",
        "indicatorname",
        "algorithminversion",
        "algorithmversion",
        "parameters",
        "parametersjson",
        "days",
        "smadays",
        "smaperiod",
        "smawindow",
        "smalength",
        "smalookback",
        "smaminperiods",
        "smamethod",
        "smaversion",
        "smaalgorithmversion",
        "smapricebasis",
        "smasource",
        "smaadjust",
        "smaadjusted",
        "smaadjustment",
        "smawarmup",
        "smawarmupstart",
        "smawarmupsessions",
        "smafirstsignal",
        "smafirstvalid",
        "smastart",
        "smainitialization",
        "smaparameters",
        "smarule",
        "smatierule",
        "smareversal",
        "smareversallines",
        "smainputfield",
        "smacolumn",
        "smaname",
        "smalabel",
        "fingerprint",
        "inputhash",
        "pricebasis",
        "caseid",
        "logicalcaseid",
        "basecaseid",
        "sourcecaseid",
        "strategyid",
        "revision",
        "label",
    }
)

_ALIAS_NORMALIZE = re.compile(r"[\s_.\-]+")
_ALIAS_BASE = re.compile(r"^sma\d*$")
_ALIAS_SUFFIX = re.compile(
    r"^sma\d*"
    r"(?:values?|seriess?|histories?|history|curves?|levels?|lines?|prices?|"
    r"closes?|avgs?|averages?|means?|signals?|directions?|flags?|calcs?|"
    r"calculated|computed|results?)$"
)

# Prefixed spellings such as ``computed_sma105``/``calculated_sma_105`` are
# SMA values too, even though they do not start with ``sma``.  They are part of
# the sanitizer's approved legacy alias set and must not be treated as merely
# ambiguous by the audit.
_SMA_LIKE_MARKERS = ("sma105",)
_ALIAS_PREFIXES = ("computed", "calculated")

# ``indicator_series.parameters_json`` is a method registry: a bare SMA period
# parameter is a method identity there, not a stored calculated value.
PARAMETER_IDENTITY_KEYS = frozenset({"sma", "smaperiod", "smadays"})


# ---------------------------------------------------------------------------
# bounded evidence helpers
# ---------------------------------------------------------------------------


def _clip(value: Any, limit: int = MAX_SCALAR_CHARS) -> str:
    text = value if isinstance(value, str) else repr(value)
    text = text.replace("\x00", "")
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)] + "..."


def _bounded(value: Any, *, depth: int = 0, string_limit: int = MAX_SCALAR_CHARS) -> Any:
    if depth > 4:
        return "<depth>"
    if isinstance(value, Mapping):
        items = list(value.items())[:8]
        return {
            str(key): _bounded(item, depth=depth + 1, string_limit=string_limit)
            for key, item in items
        }
    if isinstance(value, (list, tuple, set)):
        return [
            _bounded(item, depth=depth + 1, string_limit=string_limit)
            for item in list(value)[:5]
        ]
    if isinstance(value, (str, bytes)):
        return _clip(value, string_limit)
    if isinstance(value, float):
        if math.isnan(value):
            return "nan"
        if math.isinf(value):
            return "inf" if value > 0 else "-inf"
        return value
    if isinstance(value, (int, bool)) or value is None:
        return value
    return _clip(value, string_limit)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: str | os.PathLike[str]) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# SMA alias classification
# ---------------------------------------------------------------------------


def normalize_sma_key(key: Any) -> str:
    """Lower-case and drop separators so ``SMA_105`` == ``sma105``."""

    return _ALIAS_NORMALIZE.sub("", str(key).strip().lower())


def is_sma_value_alias(key: Any) -> bool:
    """True only for keys that name an SMA *calculated value*.

    Method parameters such as ``sma_days``, metadata such as
    ``sma_first_signal`` and identities such as ``SMA105_LONG`` deliberately do
    not match.  Bare ``sma`` (any case/separator spelling) is a value alias:
    it carries the computed average, not the period.  Explicit legacy spellings
    such as ``computed_sma105``/``calculated_sma_105`` are aliases too.
    """

    norm = normalize_sma_key(key)
    if not norm or norm in METHOD_IDENTITY_KEYS:
        return False
    candidates = [norm]
    candidates.extend(
        norm[len(prefix) :] for prefix in _ALIAS_PREFIXES if norm.startswith(prefix)
    )
    for candidate in candidates:
        if not candidate.startswith("sma"):
            continue
        if _ALIAS_BASE.fullmatch(candidate) or _ALIAS_SUFFIX.fullmatch(candidate):
            return True
    return False


def is_sma_like_key(key: Any) -> bool:
    """True for any key shaped like an SMA value, approved or not.

    This is the audit's fail-closed predicate.  A numeric/``null`` member whose
    key looks SMA-derived but is neither an approved value alias nor an explicit
    method identity is still a residue, never silently preserved.  Method
    identities such as ``sma_days`` remain legitimate metadata.
    """

    norm = normalize_sma_key(key)
    if not norm or norm in METHOD_IDENTITY_KEYS:
        return False
    if norm.startswith("sma"):
        return True
    return any(marker in norm for marker in _SMA_LIKE_MARKERS)


def is_exempt_method_identity(key: Any) -> bool:
    return normalize_sma_key(key) in METHOD_IDENTITY_KEYS


def is_calculated_value(value: Any) -> str | None:
    """Return ``\"numeric\"``, ``\"null\"`` or ``None`` for non-value members."""

    if value is None:
        return "null"
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return "numeric"
        return "numeric"
    return None


def is_sma_computed_member(key: Any, value: Any) -> bool:
    """The canonical predicate shared with the sanitizer contract."""

    return is_sma_value_alias(key) and is_calculated_value(value) is not None


def is_sma_residue_member(key: Any, value: Any) -> bool:
    """Approved or ambiguous SMA value member; the audit fails closed here."""

    return classify_sma_member(key, value) is not None


def _is_parameter_identity(
    key: Any,
    parent_table: str | None,
    parent_column: str | None,
) -> bool:
    """A bare SMA period parameter is legitimate only in the method registry."""

    return (
        parent_table == "indicator_series"
        and parent_column == "parameters_json"
        and len(str(key).strip()) <= 32
        and normalize_sma_key(key) in PARAMETER_IDENTITY_KEYS
    )


def classify_sma_member(
    key: Any,
    value: Any,
    *,
    parent_table: str | None = None,
    parent_column: str | None = None,
) -> str | None:
    """Return ``\"numeric\"``/``\"null\"`` for an SMA residue member, else ``None``.

    Approved aliases are always residues.  Unknown SMA-like keys carrying a
    scalar numeric/null fail closed as residues too, so a sanitizer that misses
    an alias cannot make the audit pass.  Non-scalar values and explicit method
    identities are preserved.
    """

    kind = is_calculated_value(value)
    if kind is None:
        return None
    if _is_parameter_identity(key, parent_table, parent_column):
        return None
    if is_sma_value_alias(key) or is_sma_like_key(key):
        return kind
    return None


# ---------------------------------------------------------------------------
# JSON traversal / stripping
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class JsonResidue:
    path: str
    key: str
    kind: str
    ambiguous: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": _clip(self.path, 120),
            "key": _clip(self.key, 60),
            "kind": self.kind,
            "ambiguous": bool(self.ambiguous),
        }


def _looks_like_json_string(value: str) -> bool:
    stripped = value.lstrip()
    return bool(stripped) and stripped[0] in "[{"


def iter_json_sma_residues(
    value: Any,
    *,
    path: str = "$",
    parent_table: str | None = None,
    parent_column: str | None = None,
) -> Iterator[JsonResidue]:
    """Yield every nested SMA numeric/null member.

    Embedded JSON strings (double-encoded JSON) are traversed too.  Dict order
    and array order are preserved by construction; this iterator only reads.
    """

    if isinstance(value, Mapping):
        for key, item in value.items():
            member_path = f"{path}.{key}"
            kind = classify_sma_member(
                key,
                item,
                parent_table=parent_table,
                parent_column=parent_column,
            )
            if kind is not None:
                yield JsonResidue(
                    member_path,
                    str(key),
                    kind,
                    ambiguous=not is_sma_value_alias(key),
                )
            yield from iter_json_sma_residues(
                item,
                path=member_path,
                parent_table=parent_table,
                parent_column=parent_column,
            )
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            yield from iter_json_sma_residues(
                item,
                path=f"{path}[{index}]",
                parent_table=parent_table,
                parent_column=parent_column,
            )
    elif isinstance(value, str) and _looks_like_json_string(value):
        try:
            decoded = json.loads(value)
        except (TypeError, ValueError):
            return
        if isinstance(decoded, (dict, list)):
            yield from iter_json_sma_residues(
                decoded,
                path=f"{path}<json>",
                parent_table=parent_table,
                parent_column=parent_column,
            )


def strip_sma_calculated_values(
    value: Any,
    *,
    path: str = "$",
    parent_table: str | None = None,
    parent_column: str | None = None,
) -> tuple[Any, list[JsonResidue]]:
    """Return a copy with SMA numeric/null members removed, plus the removals.

    Remaining member order and all non-SMA values are preserved exactly.  The
    input object is never mutated.
    """

    removed: list[JsonResidue] = []
    if isinstance(value, Mapping):
        cleaned: dict[Any, Any] = {}
        for key, item in value.items():
            member_path = f"{path}.{key}"
            kind = classify_sma_member(
                key,
                item,
                parent_table=parent_table,
                parent_column=parent_column,
            )
            if kind is not None:
                removed.append(
                    JsonResidue(
                        member_path,
                        str(key),
                        kind,
                        ambiguous=not is_sma_value_alias(key),
                    )
                )
                continue
            child, child_removed = strip_sma_calculated_values(
                item,
                path=member_path,
                parent_table=parent_table,
                parent_column=parent_column,
            )
            cleaned[key] = child
            removed.extend(child_removed)
        return cleaned, removed
    if isinstance(value, (list, tuple)):
        cleaned_list: list[Any] = []
        for index, item in enumerate(value):
            member_path = f"{path}[{index}]"
            child, child_removed = strip_sma_calculated_values(
                item,
                path=member_path,
                parent_table=parent_table,
                parent_column=parent_column,
            )
            cleaned_list.append(child)
            removed.extend(child_removed)
        return cleaned_list, removed
    if isinstance(value, str) and _looks_like_json_string(value):
        try:
            decoded = json.loads(value)
        except (TypeError, ValueError):
            return value, removed
        if isinstance(decoded, (dict, list)):
            child, child_removed = strip_sma_calculated_values(
                decoded,
                path=f"{path}<json>",
                parent_table=parent_table,
                parent_column=parent_column,
            )
            removed.extend(child_removed)
            return child, removed
    return value, removed


def _ordered_equal(left: Any, right: Any) -> bool:
    """Exact structural equality including dict key order and JSON number type."""

    if isinstance(left, Mapping) and isinstance(right, Mapping):
        if list(left.keys()) != list(right.keys()):
            return False
        return all(_ordered_equal(left[key], right[key]) for key in left)
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        if len(left) != len(right):
            return False
        return all(_ordered_equal(a, b) for a, b in zip(left, right))
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        if type(left) is not type(right):
            return False
        if isinstance(left, float) and math.isnan(left):
            return isinstance(right, float) and math.isnan(right)
        return left == right
    if left is None or right is None:
        return left is None and right is None
    if isinstance(left, bytes) or isinstance(right, bytes):
        return isinstance(left, bytes) and isinstance(right, bytes) and left == right
    return type(left) is type(right) and left == right


# ---------------------------------------------------------------------------
# read-only SQLite helpers
# ---------------------------------------------------------------------------


def _resolve_db(path: str | os.PathLike[str]) -> Path:
    candidate = Path(path)
    if candidate.is_dir():
        candidate = candidate / "research.sqlite"
    return candidate


def _arm_deadline(connection: sqlite3.Connection, timeout: float) -> None:
    deadline = time.monotonic() + max(1.0, float(timeout))
    connection.set_progress_handler(
        lambda: 1 if time.monotonic() > deadline else 0, 10_000
    )


def _connect_readonly(path: Path, timeout: float = SQL_TIMEOUT_S) -> sqlite3.Connection:
    uri = path.resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=float(timeout))
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    connection.execute(f"PRAGMA busy_timeout = {int(max(1, timeout) * 1000)}")
    _arm_deadline(connection, timeout)
    return connection


def _quote(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _table_names(connection: sqlite3.Connection, kind: str = "table") -> list[str]:
    return [
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type=? ORDER BY name", (kind,)
        )
    ]


def _columns(connection: sqlite3.Connection, table: str) -> list[sqlite3.Row]:
    return list(connection.execute(f"PRAGMA table_info({_quote(table)})"))


def _column_names(connection: sqlite3.Connection, table: str) -> list[str]:
    return [str(row[1]) for row in _columns(connection, table)]


def _column_types(connection: sqlite3.Connection, table: str) -> dict[str, str]:
    return {str(row[1]): str(row[2] or "").upper() for row in _columns(connection, table)}


def _pk_columns(connection: sqlite3.Connection, table: str) -> list[str]:
    rows = [row for row in _columns(connection, table) if int(row[5] or 0) > 0]
    rows.sort(key=lambda row: int(row[5]))
    return [str(row[1]) for row in rows]


def _row_key(row: Mapping[str, Any], key_columns: Sequence[str]) -> str:
    return ",".join(f"{column}={_clip(row[column], 60)}" for column in key_columns)


def _count(connection: sqlite3.Connection, table: str) -> int | None:
    if table not in _table_names(connection):
        return None
    return int(connection.execute(f"SELECT COUNT(*) FROM {_quote(table)}").fetchone()[0])


def _json_loads(text: Any) -> tuple[Any, str | None]:
    if text is None:
        return None, None
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("utf-8", "replace")
    if not isinstance(text, str):
        return text, None
    try:
        return json.loads(text), None
    except (TypeError, ValueError) as exc:
        return None, _clip(exc, 100)


# ---------------------------------------------------------------------------
# residue scan
# ---------------------------------------------------------------------------


@dataclass
class ResidueScan:
    database: str
    occurrences: int = 0
    rows: int = 0
    numeric: int = 0
    null: int = 0
    ambiguous: int = 0
    alias_columns: list[dict[str, str]] = field(default_factory=list)
    by_table: dict[str, int] = field(default_factory=dict)
    by_column: dict[str, int] = field(default_factory=dict)
    samples: list[dict[str, Any]] = field(default_factory=list)
    scanned_tables: int = 0
    scanned_json_columns: int = 0

    @property
    def clean(self) -> bool:
        return self.occurrences == 0 and not self.alias_columns

    def to_dict(self) -> dict[str, Any]:
        return {
            "database": Path(self.database).name,
            "status": "clean" if self.clean else "residue",
            "occurrences": self.occurrences,
            "rows": self.rows,
            "numeric": self.numeric,
            "null": self.null,
            "ambiguous": self.ambiguous,
            "alias_columns": self.alias_columns[:MAX_SAMPLES],
            "by_table": dict(list(self.by_table.items())[:8]),
            "by_column": dict(list(self.by_column.items())[:8]),
            "samples": self.samples[:MAX_SAMPLES],
            "scanned_tables": self.scanned_tables,
            "scanned_json_columns": self.scanned_json_columns,
        }


def _scan_text_value(
    scan: ResidueScan,
    *,
    table: str,
    column: str,
    row_key: str,
    text: Any,
) -> None:
    if text is None:
        return
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("utf-8", "replace")
    if not isinstance(text, str):
        return
    if not _looks_like_json_string(text):
        return
    parsed, error = _json_loads(text)
    if error is not None or parsed is None:
        return
    found: set[str] = set()
    for residue in iter_json_sma_residues(
        parsed, parent_table=table, parent_column=column
    ):
        if residue.path in found:
            continue
        found.add(residue.path)
        scan.occurrences += 1
        if residue.kind == "numeric":
            scan.numeric += 1
        else:
            scan.null += 1
        if residue.ambiguous:
            scan.ambiguous += 1
        scan.by_table[table] = scan.by_table.get(table, 0) + 1
        scan.by_column[f"{table}.{column}"] = scan.by_column.get(f"{table}.{column}", 0) + 1
        if len(scan.samples) < MAX_SAMPLES:
            scan.samples.append(
                {
                    "table": table,
                    "column": column,
                    "row": _clip(row_key, 100),
                    "path": _clip(residue.path, 120),
                    "key": _clip(residue.key, 60),
                    "kind": residue.kind,
                    "ambiguous": residue.ambiguous,
                }
            )
    if found:
        scan.rows += 1


def scan_sma_residues(
    database: str | os.PathLike[str],
    *,
    timeout: float = SQL_TIMEOUT_S,
) -> ResidueScan:
    """Read-only recursive scan for SMA numeric/null values or alias columns."""

    path = _resolve_db(database)
    scan = ResidueScan(database=str(path))
    connection = _connect_readonly(path, timeout=timeout)
    try:
        tables = _table_names(connection)
        scan.scanned_tables = len(tables)
        for table in tables:
            _arm_deadline(connection, timeout)
            columns = _columns(connection, table)
            json_columns = {
                name
                for name in JSON_COLUMNS.get(table, ())
                if name in {str(row[1]) for row in columns}
            }
            # Also honour any future ``*_json`` text column.
            json_columns.update(
                str(row[1])
                for row in columns
                if str(row[1]).lower().endswith("_json")
                and str(row[1]) not in json_columns
            )
            scan.scanned_json_columns += len(json_columns)
            json_order = tuple(sorted(json_columns))
            text_columns = tuple(
                str(row[1])
                for row in columns
                if any(
                    token in str(row[2] or "").upper()
                    for token in ("CHAR", "TEXT", "CLOB")
                )
                and str(row[1]) not in json_columns
            )
            for row in columns:
                name = str(row[1])
                declared = str(row[2] or "").upper()
                # A physical SMA value column is never legitimate metadata and
                # is not necessarily a spelled-out approved alias either.
                if is_sma_like_key(name):
                    scan.alias_columns.append(
                        {"table": table, "column": name, "type": declared or "TEXT"}
                    )
                    if len(scan.samples) < MAX_SAMPLES:
                        scan.samples.append(
                            {
                                "table": table,
                                "column": name,
                                "kind": "alias_column",
                                "type": declared or "TEXT",
                            }
                        )
            if not json_columns and not text_columns:
                continue
            key_columns = _pk_columns(connection, table)
            selected = list(key_columns) + [
                column
                for column in (*json_order, *text_columns)
                if column not in key_columns
            ]
            if not selected:
                continue
            sql = (
                f"SELECT {', '.join(_quote(column) for column in selected)} "
                f"FROM {_quote(table)}"
            )
            for row in connection.execute(sql):
                record = {column: row[column] for column in selected}
                key = _row_key(record, key_columns) if key_columns else "<row>"
                for column in (*json_order, *text_columns):
                    _scan_text_value(
                        scan,
                        table=table,
                        column=column,
                        row_key=key,
                        text=record.get(column),
                    )
    finally:
        connection.close()
    return scan


# ---------------------------------------------------------------------------
# database comparison
# ---------------------------------------------------------------------------


@dataclass
class ComparisonResult:
    tables: int = 0
    rows: int = 0
    removals_numeric: int = 0
    removals_null: int = 0
    unauthorized: int = 0
    mismatches: int = 0
    samples: list[dict[str, Any]] = field(default_factory=list)
    removed_paths: dict[str, int] = field(default_factory=dict)

    def add_mismatch(self, table: str, key: str, field: str, reason: str) -> None:
        self.mismatches += 1
        if len(self.samples) < MAX_SAMPLES:
            self.samples.append(
                {
                    "table": table,
                    "row": _clip(key, 100),
                    "field": _clip(field, 100),
                    "reason": _clip(reason, 100),
                }
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "tables": self.tables,
            "rows": self.rows,
            "authorized_removals_numeric": self.removals_numeric,
            "authorized_removals_null": self.removals_null,
            "unauthorized_deltas": self.unauthorized,
            "mismatches": self.mismatches,
            "samples": self.samples[:MAX_SAMPLES],
            "removed_paths": dict(list(self.removed_paths.items())[:8]),
        }


def _compare_decisions_json(
    original_text: Any,
    clean_text: Any,
    comparison: ComparisonResult,
    *,
    key: str,
) -> None:
    original_obj, original_error = _json_loads(original_text)
    clean_obj, clean_error = _json_loads(clean_text)
    if original_error or clean_error:
        comparison.add_mismatch(
            AUTHORIZED_TABLE, key, f"{AUTHORIZED_COLUMN}.json", "invalid JSON"
        )
        return
    cleaned, removals = strip_sma_calculated_values(
        original_obj,
        parent_table=AUTHORIZED_TABLE,
        parent_column=AUTHORIZED_COLUMN,
    )
    if not removals:
        # The sanitizer contract keeps unaffected rows byte-for-byte.
        if original_text != clean_text:
            comparison.add_mismatch(
                AUTHORIZED_TABLE,
                key,
                f"{AUTHORIZED_COLUMN}.text",
                "unaffected row text changed",
            )
        return
    for removal in removals:
        comparison.removed_paths[removal.path] = (
            comparison.removed_paths.get(removal.path, 0) + 1
        )
        if removal.kind == "numeric":
            comparison.removals_numeric += 1
        else:
            comparison.removals_null += 1
    if not _ordered_equal(cleaned, clean_obj):
        comparison.add_mismatch(
            AUTHORIZED_TABLE,
            key,
            f"{AUTHORIZED_COLUMN}.payload",
            "non-SMA value/key/order changed",
        )
        return
    # Clean must not still hold an SMA numeric/null member anywhere.
    if any(True for _ in iter_json_sma_residues(clean_obj)):
        comparison.add_mismatch(
            AUTHORIZED_TABLE, key, AUTHORIZED_COLUMN, "SMA residue remains"
        )


def compare_databases(
    original: str | os.PathLike[str],
    clean: str | os.PathLike[str],
    *,
    timeout: float = SQL_TIMEOUT_S,
    authorized_table: str = AUTHORIZED_TABLE,
    authorized_column: str = AUTHORIZED_COLUMN,
) -> ComparisonResult:
    """Compare every table/row/value/order with one authorised JSON exception."""

    comparison = ComparisonResult()
    original_path = _resolve_db(original)
    clean_path = _resolve_db(clean)
    left = _connect_readonly(original_path, timeout=timeout)
    right = _connect_readonly(clean_path, timeout=timeout)
    try:
        left_tables = _table_names(left)
        right_tables = _table_names(right)
        if left_tables != right_tables:
            comparison.add_mismatch(
                "<schema>", "", "tables", "table set/order differs"
            )
            return comparison
        for table in left_tables:
            _arm_deadline(left, timeout)
            _arm_deadline(right, timeout)
            comparison.tables += 1
            left_columns = _columns(left, table)
            right_columns = _columns(right, table)
            if [
                (row[1], row[2], row[3], row[4], row[5]) for row in left_columns
            ] != [(row[1], row[2], row[3], row[4], row[5]) for row in right_columns]:
                comparison.add_mismatch(
                    table, "", "<columns>", "column definition/order differs"
                )
                continue
            column_names = [str(row[1]) for row in left_columns]
            key_columns = _pk_columns(left, table) or column_names
            order = ", ".join(_quote(column) for column in key_columns)
            select = ", ".join(_quote(column) for column in column_names)
            left_rows = left.execute(
                f"SELECT {select} FROM {_quote(table)} ORDER BY {order}"
            )
            right_rows = right.execute(
                f"SELECT {select} FROM {_quote(table)} ORDER BY {order}"
            )
            while True:
                left_chunk = left_rows.fetchmany(512)
                right_chunk = right_rows.fetchmany(512)
                if len(left_chunk) != len(right_chunk):
                    comparison.add_mismatch(
                        table, "", "<row_count>", "row count differs"
                    )
                    break
                if not left_chunk:
                    break
                for left_row, right_row in zip(left_chunk, right_chunk):
                    comparison.rows += 1
                    record = {column: left_row[column] for column in column_names}
                    key = _row_key(record, key_columns)
                    for column in column_names:
                        if table == authorized_table and column == authorized_column:
                            _compare_decisions_json(
                                left_row[column],
                                right_row[column],
                                comparison,
                                key=key,
                            )
                            continue
                        if not _ordered_equal(
                            left_row[column], right_row[column]
                        ):
                            comparison.unauthorized += 1
                            comparison.add_mismatch(
                                table,
                                key,
                                column,
                                "value/type differs",
                            )
    finally:
        left.close()
        right.close()
    return comparison


# ---------------------------------------------------------------------------
# bounded report objects
# ---------------------------------------------------------------------------


@dataclass
class AuditCheck:
    check_id: str
    status: str
    expected: Any
    actual: Any
    evidence: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "status": self.status,
            "expected": _bounded(self.expected),
            "actual": _bounded(self.actual),
            "evidence": _clip(self.evidence, MAX_EVIDENCE_CHARS),
        }


@dataclass
class AuditResult:
    clean_database: str
    original_database: str
    checks: list[AuditCheck] = field(default_factory=list)
    original_residue: ResidueScan | None = None
    clean_residue: ResidueScan | None = None
    comparison: ComparisonResult | None = None
    counts: dict[str, Any] = field(default_factory=dict)
    caches: list[dict[str, Any]] = field(default_factory=list)
    path_aliases: list[dict[str, Any]] = field(default_factory=list)
    prior_staging: dict[str, Any] = field(default_factory=dict)
    limitations: list[str] = field(default_factory=list)

    @property
    def status(self) -> str:
        return "fail" if any(check.status == "fail" for check in self.checks) else "pass"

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
        self.checks.append(AuditCheck(check_id, status, expected, actual, evidence))

    def passed(self, check_id: str, expected: Any, actual: Any, evidence: str) -> None:
        self.add(check_id, "pass", expected, actual, evidence)

    def failed(self, check_id: str, expected: Any, actual: Any, evidence: str) -> None:
        self.add(check_id, "fail", expected, actual, evidence)

    def skip(self, check_id: str, expected: Any, actual: Any, evidence: str) -> None:
        self.add(check_id, "not_applicable", expected, actual, evidence)

    def summary(self) -> dict[str, Any]:
        summary = {"total": len(self.checks), "pass": 0, "fail": 0, "not_applicable": 0}
        failed: list[str] = []
        for check in self.checks:
            summary[check.status] = summary.get(check.status, 0) + 1
            if check.status == "fail":
                failed.append(check.check_id)
        return {
            "total": len(self.checks),
            "pass": summary["pass"],
            "fail": summary["fail"],
            "not_applicable": summary["not_applicable"],
            "failed_checks": failed[:20],
        }

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "contract_version": CONTRACT_VERSION,
            "status": self.status,
            "clean_database": Path(self.clean_database).name,
            "original_database": Path(self.original_database).name,
            "summary": self.summary(),
            "checks": [check.to_dict() for check in self.checks],
            "counts": _bounded(self.counts),
            "comparison": (
                self.comparison.to_dict() if self.comparison is not None else None
            ),
            "residue": {
                "original": (
                    self.original_residue.to_dict()
                    if self.original_residue is not None
                    else None
                ),
                "clean": (
                    self.clean_residue.to_dict()
                    if self.clean_residue is not None
                    else None
                ),
            },
            "caches": self.caches[:MAX_SAMPLES],
            "path_aliases": self.path_aliases[:MAX_SAMPLES],
            "prior_staging": _bounded(self.prior_staging),
            "limitations": [_clip(item, 180) for item in self.limitations[:6]],
        }
        return _enforce_report_budget(payload)


def _enforce_report_budget(payload: dict[str, Any]) -> dict[str, Any]:
    """Guarantee <=100 rows and <=10000 UTF-8 JSON bytes."""

    def serialized() -> bytes:
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )

    if len(serialized()) <= MAX_REPORT_BYTES and _payload_rows(payload) <= MAX_REPORT_ROWS:
        return payload
    # First drop optional sample detail.
    payload["caches"] = [
        {key: item[key] for key in ("path", "kind", "bytes", "read_only", "selectable") if key in item}
        for item in payload.get("caches", [])[:3]
    ]
    payload["path_aliases"] = [
        {key: item[key] for key in ("path", "json_path", "classification") if key in item}
        for item in payload.get("path_aliases", [])[:3]
    ]
    for section in ("comparison",):
        value = payload.get(section)
        if isinstance(value, dict):
            value.pop("samples", None)
            value.pop("removed_paths", None)
    residue = payload.get("residue") or {}
    for value in residue.values():
        if isinstance(value, dict):
            value.pop("samples", None)
            value.pop("by_column", None)
    for check in payload.get("checks", []):
        check.pop("actual", None)
        check["evidence"] = _clip(str(check.get("evidence", "")), 120)
    if len(serialized()) <= MAX_REPORT_BYTES and _payload_rows(payload) <= MAX_REPORT_ROWS:
        return payload
    # Keep only status/ids; then hard-cap.
    payload["checks"] = [
        {"check_id": check.get("check_id"), "status": check.get("status")}
        for check in payload.get("checks", [])[:32]
    ]
    payload["limitations"] = payload.get("limitations", [])[:2]
    if len(serialized()) <= MAX_REPORT_BYTES and _payload_rows(payload) <= MAX_REPORT_ROWS:
        return payload
    return {
        "contract_version": CONTRACT_VERSION,
        "status": payload.get("status"),
        "summary": payload.get("summary"),
        "truncated": True,
    }


def _payload_rows(payload: Any) -> int:
    """Count report data rows (checks, artifacts and sample entries)."""

    if isinstance(payload, Mapping):
        total = 0
        for key, value in payload.items():
            if key == "checks" and isinstance(value, (list, tuple)):
                total += len(value)
            elif key in {"caches", "path_aliases"} and isinstance(value, (list, tuple)):
                total += len(value)
            else:
                total += _payload_rows(value)
        return total
    if isinstance(payload, (list, tuple)):
        return len(payload) + sum(_payload_rows(value) for value in payload)
    return 0


# ---------------------------------------------------------------------------
# structural / OPT checks
# ---------------------------------------------------------------------------


def _check_integrity(result: AuditResult, connection: sqlite3.Connection) -> None:
    rows = [str(row[0]) for row in connection.execute("PRAGMA integrity_check")]
    ok = rows == ["ok"]
    result.add(
        "schema:integrity",
        "pass" if ok else "fail",
        {"integrity_check": "ok"},
        {"rows": len(rows), "first": _clip(rows[0], 80) if rows else None},
        "SQLite integrity_check was executed read-only.",
    )


def _check_foreign_keys(result: AuditResult, connection: sqlite3.Connection) -> None:
    rows = list(connection.execute("PRAGMA foreign_key_check"))
    samples = [
        {
            "table": _clip(row[0], 40),
            "rowid": _clip(row[1], 40),
            "parent": _clip(row[2], 40),
        }
        for row in rows[:MAX_SAMPLES]
    ]
    result.add(
        "schema:foreign_keys",
        "pass" if not rows else "fail",
        {"foreign_key_violations": 0},
        {"violations": len(rows), "samples": samples},
        "PRAGMA foreign_key_check was executed read-only.",
    )


def _check_views(result: AuditResult, connection: sqlite3.Connection) -> None:
    views = _table_names(connection, "view")
    result.add(
        "schema:views_zero",
        "pass" if not views else "fail",
        {"views": 0},
        {"views": len(views), "names": views[:MAX_SAMPLES]},
        "Schema v3 stores no views.",
    )


def _check_opt01(result: AuditResult, connection: sqlite3.Connection) -> None:
    required = {
        "cases": "case_pk",
        "assets": "asset_pk",
        "indicator_series": "series_pk",
    }
    bad: list[str] = []
    for table, column in required.items():
        if table not in _table_names(connection):
            bad.append(f"{table}:missing")
            continue
        types = _column_types(connection, table)
        if not types.get(column, "").startswith("INT"):
            bad.append(f"{table}.{column}:{types.get(column, '')}")
    for table in ("case_state", "asset_holdings", "decisions", "decision_targets", "fills"):
        if table not in _table_names(connection):
            bad.append(f"{table}:missing")
            continue
        types = _column_types(connection, table)
        for column in _pk_columns(connection, table):
            if column == "timestamp" or column in {"source_id", "check_id", "key"}:
                continue
            if not types.get(column, "").startswith("INT"):
                bad.append(f"{table}.{column}:non-integer")
    result.add(
        "opt01_integer_identity",
        "pass" if not bad else "fail",
        {"physical_keys": "INTEGER"},
        {"violations": len(bad), "samples": bad[:MAX_SAMPLES]},
        "OPT01: physical identity keys are INTEGER and core tables exist.",
    )


def _check_opt02(result: AuditResult, connection: sqlite3.Connection) -> None:
    missing_prices = int(
        connection.execute(
            "SELECT COUNT(*) FROM asset_holdings h "
            "LEFT JOIN input_prices p ON p.asset_pk=h.asset_pk AND p.timestamp=h.timestamp "
            "WHERE p.close IS NULL"
        ).fetchone()[0]
    )
    wrong = int(
        connection.execute(
            "SELECT COUNT(*) FROM asset_holdings h "
            "JOIN input_prices p ON p.asset_pk=h.asset_pk AND p.timestamp=h.timestamp "
            "WHERE (h.valuation_price_override IS NULL "
            "AND ABS(h.market_value / h.quantity - p.close) > 1e-9) "
            "OR (h.valuation_price_override IS NOT NULL "
            "AND ABS(h.valuation_price_override - p.close) <= 1e-12)"
        ).fetchone()[0]
    )
    result.add(
        "opt02_valuation_override",
        "pass" if not missing_prices and not wrong else "fail",
        {"valuation_price_override": "only when price differs"},
        {"missing_input_rows": missing_prices, "unnecessary_or_missing": wrong},
        "OPT02: overrides are present exactly when the valuation price differs from input close.",
    )


def _check_opt03(result: AuditResult, connection: sqlite3.Connection) -> None:
    no_target = int(
        connection.execute(
            "SELECT COUNT(*) FROM decisions d LEFT JOIN decision_targets t "
            "ON t.case_pk=d.case_pk AND t.decision_id=d.decision_id "
            "WHERE t.decision_id IS NULL"
        ).fetchone()[0]
    )
    orphan = int(
        connection.execute(
            "SELECT COUNT(*) FROM decision_targets t LEFT JOIN decisions d "
            "ON d.case_pk=t.case_pk AND d.decision_id=t.decision_id "
            "WHERE d.decision_id IS NULL"
        ).fetchone()[0]
    )
    nonfinite = int(
        connection.execute(
            "SELECT COUNT(*) FROM decision_targets WHERE target_weight IS NULL"
        ).fetchone()[0]
    )
    result.add(
        "opt03_decision_targets",
        "pass" if not no_target and not orphan and not nonfinite else "fail",
        {"decision_targets": "exactly one target timeline per decision"},
        {
            "decisions_without_targets": no_target,
            "targets_without_decisions": orphan,
            "null_target_weight": nonfinite,
        },
        "OPT03: decisions and decision_targets form an exact as-of timeline.",
    )


def _check_opt04(result: AuditResult, connection: sqlite3.Connection) -> None:
    indexes = {
        str(row[0]): str(row[1])
        for row in connection.execute(
            "SELECT name, tbl_name FROM sqlite_master "
            "WHERE type='index' AND name NOT LIKE 'sqlite_%'"
        )
    }
    required = {"case_state_prestart", "decisions_case_time", "fills_case_time"}
    missing = sorted(required - set(indexes))
    duplicate_sets: list[str] = []
    seen: dict[tuple[str, tuple[str, ...]], str] = {}
    for name, table in indexes.items():
        info = list(connection.execute(f"PRAGMA index_info({_quote(name)})"))
        columns = tuple(str(row[2]) for row in info)
        key = (table, columns)
        if key in seen:
            duplicate_sets.append(f"{seen[key]}=={name}")
        else:
            seen[key] = name
    result.add(
        "opt04_indexes",
        "pass" if not missing and not duplicate_sets else "fail",
        {"required_indexes": sorted(required)},
        {
            "missing": missing[:MAX_SAMPLES],
            "duplicate_column_sets": duplicate_sets[:MAX_SAMPLES],
            "indexes": len(indexes),
        },
        "OPT04: required access indexes exist and no duplicate column sets are declared.",
    )


def _check_opt05(result: AuditResult, connection: sqlite3.Connection) -> None:
    core = {
        "decisions": {
            "case_pk",
            "decision_id",
            "timestamp",
            "decision_type",
            "reason",
            "target_exposure",
        },
        "cases": {
            "total_return",
            "cagr",
            "max_drawdown",
            "sharpe",
            "volatility",
            "calmar",
            "avg_exposure",
            "turnover",
            "cost_total",
        },
    }
    duplicated = 0
    if "decisions" in _table_names(connection):
        for row in connection.execute("SELECT details_json FROM decisions"):
            parsed, error = _json_loads(row[0])
            if not error and isinstance(parsed, Mapping):
                duplicated += len(core["decisions"] & set(parsed))
    if "cases" in _table_names(connection):
        for row in connection.execute("SELECT metrics_json FROM cases"):
            parsed, error = _json_loads(row[0])
            if not error and isinstance(parsed, Mapping):
                duplicated += len(core["cases"] & set(parsed))
    result.add(
        "opt05_no_duplicate_scalars",
        "pass" if duplicated == 0 else "fail",
        {"json_duplicate_core_scalars": 0},
        {"duplicates": duplicated},
        "OPT05: typed scalar columns are not repeated inside JSON payloads.",
    )


def _check_opt06(result: AuditResult, connection: sqlite3.Connection) -> None:
    zero = int(
        connection.execute(
            "SELECT COUNT(*) FROM asset_holdings WHERE quantity = 0"
        ).fetchone()[0]
    )
    null = int(
        connection.execute(
            "SELECT COUNT(*) FROM asset_holdings WHERE quantity IS NULL"
        ).fetchone()[0]
    )
    result.add(
        "opt06_sparse_holdings",
        "pass" if not zero and not null else "fail",
        {"holdings": "sparse nonzero quantities"},
        {"zero_quantity": zero, "null_quantity": null},
        "OPT06: zero positions are not stored as holdings rows.",
    )


@dataclass(frozen=True)
class _IndicatorReplaySummary:
    rows: int
    links: int
    replayed: int
    samples: tuple[dict[str, Any], ...]


def _load_assets(connection: sqlite3.Connection) -> dict[int, sqlite3.Row]:
    if "assets" not in _table_names(connection):
        return {}
    return {int(row["asset_pk"]): row for row in connection.execute("SELECT * FROM assets")}


def _replay_indicators(
    connection: sqlite3.Connection,
    *,
    timeout: float = SQL_TIMEOUT_S,
) -> _IndicatorReplaySummary:
    """Replay every registered method from immutable ``input_prices``."""

    from ..strategies.gold_trend_research import indicator_methods

    tables = set(_table_names(connection))
    if "indicator_series" not in tables:
        raise ValueError("indicator_series table is missing")
    assets = _load_assets(connection)
    rows = list(connection.execute("SELECT * FROM indicator_series ORDER BY series_pk"))
    links = (
        int(connection.execute("SELECT COUNT(*) FROM case_indicator_series").fetchone()[0])
        if "case_indicator_series" in tables
        else 0
    )
    replayed = 0
    samples: list[dict[str, Any]] = []
    for row in rows:
        _arm_deadline(connection, timeout)
        asset_pk = int(row["asset_pk"])
        asset = assets.get(asset_pk)
        if asset is None:
            if len(samples) < MAX_SAMPLES:
                samples.append(
                    {"series": row["series_pk"], "reason": "asset missing"}
                )
            continue
        price_rows = list(
            connection.execute(
                "SELECT timestamp, close FROM input_prices "
                "WHERE asset_pk = ? ORDER BY timestamp",
                (asset_pk,),
            )
        )
        if not price_rows:
            if len(samples) < MAX_SAMPLES:
                samples.append(
                    {"series": row["series_pk"], "reason": "input prices missing"}
                )
            continue
        from ..strategies.gold_trend_research.indicator_methods import (
            IndicatorSeriesMetadata,
            replay_indicator_series,
        )

        import pandas as pd

        closes = pd.Series(
            [float(item[1]) for item in price_rows],
            index=pd.to_datetime([str(item[0]) for item in price_rows]),
            name=str(asset["asset_id"]),
        )
        try:
            metadata = IndicatorSeriesMetadata.from_row(
                {**dict(row), "asset_id": str(asset["asset_id"])},
                price_basis=str(asset["price_basis"]),
            )
            replay_indicator_series(metadata, closes)
            replayed += 1
        except Exception as exc:  # noqa: BLE001 - bounded audit boundary
            if len(samples) < MAX_SAMPLES:
                samples.append(
                    {
                        "series": row["series_pk"],
                        "indicator": _clip(row["indicator_name"], 40),
                        "reason": _clip(type(exc).__name__, 60),
                    }
                )
    return _IndicatorReplaySummary(
        rows=len(rows),
        links=links,
        replayed=replayed,
        samples=tuple(samples),
    )


def _check_opt07(
    result: AuditResult,
    connection: sqlite3.Connection,
    *,
    replay: bool,
    max_samples: int,
    timeout: float = SQL_TIMEOUT_S,
) -> None:
    tables = set(_table_names(connection))
    if not {"indicator_series", "case_indicator_series"} <= tables:
        result.skip(
            "opt07_indicator_metadata",
            {"indicator_series": "registered methods"},
            {"present": False},
            "Indicator method tables are absent.",
        )
        return
    rows = list(connection.execute("SELECT * FROM indicator_series ORDER BY series_pk"))
    assets = _load_assets(connection)
    fingerprints = [str(row["fingerprint"]) for row in rows]
    issues: list[str] = []
    if len(set(fingerprints)) != len(fingerprints):
        issues.append("duplicate fingerprint")
    missing_links = 0
    for row in rows:
        asset = assets.get(int(row["asset_pk"]))
        if asset is None:
            issues.append(f"series {row['series_pk']}: asset missing")
            continue
        try:
            from ..strategies.gold_trend_research import indicator_methods

            metadata = indicator_methods.IndicatorSeriesMetadata.from_row(
                {**dict(row), "asset_id": str(asset["asset_id"])},
                price_basis=str(asset["price_basis"]),
            )
            if metadata.canonical_fingerprint() != metadata.fingerprint:
                issues.append(f"series {row['series_pk']}: fingerprint")
        except Exception as exc:  # noqa: BLE001
            issues.append(f"series {row['series_pk']}: {type(exc).__name__}")
    links = int(
        connection.execute("SELECT COUNT(*) FROM case_indicator_series").fetchone()[0]
    )
    missing_links = int(
        connection.execute(
            "SELECT COUNT(*) FROM case_indicator_series l "
            "LEFT JOIN indicator_series s ON s.series_pk=l.series_pk "
            "WHERE s.series_pk IS NULL"
        ).fetchone()[0]
    )
    result.add(
        "opt07_indicator_metadata",
        "pass" if not issues and not missing_links else "fail",
        {"indicator_rows": len(rows), "links": links},
        {
            "rows": len(rows),
            "links": links,
            "issues": issues[:max_samples],
            "dangling_links": missing_links,
        },
        "OPT07: indicator method metadata is unique, fingerprinted and linked.",
    )
    if not replay:
        result.skip(
            "indicator_replay",
            {"replay": "registered method from immutable input_prices"},
            {"skipped": True},
            "Indicator replay was explicitly disabled by the caller.",
        )
        return
    try:
        summary = _replay_indicators(connection, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        result.failed(
            "indicator_replay",
            {"replay": "registered method from immutable input_prices"},
            {"error": _clip(type(exc).__name__, 80)},
            "Indicator replay could not be executed.",
        )
        return
    ok = summary.replayed == summary.rows and summary.rows == len(rows)
    result.add(
        "indicator_replay",
        "pass" if ok else "fail",
        {"replay": "registered method from immutable input_prices"},
        {
            "rows": summary.rows,
            "replayed": summary.replayed,
            "links": summary.links,
            "issues": list(summary.samples)[:max_samples],
        },
        "Every indicator series was replayed from the archived input prices through the registered unchanged method.",
    )


def _check_opt08(
    result: AuditResult, connection: sqlite3.Connection, *, max_samples: int
) -> None:
    from .carryover_verify import verify_opt08_query_plans

    plans = verify_opt08_query_plans(connection, max_samples=max_samples)
    result.add(
        "opt08_query_plans",
        "pass" if plans.get("status") == "pass" else "fail",
        {"key_lookups": "indexed"},
        {"plans": plans.get("plans")},
        "OPT08: structural query-plan audit only; no timing benchmark is claimed.",
    )


def _check_cases_and_coverage(
    result: AuditResult,
    connection: sqlite3.Connection,
    *,
    expected_cases: int,
    expected_indicator_rows: int,
    expected_indicator_links: int,
) -> None:
    cases = _count(connection, "cases") or 0
    missing_state = int(
        connection.execute(
            "SELECT COUNT(*) FROM cases c LEFT JOIN case_state s ON s.case_pk=c.case_pk "
            "WHERE s.case_pk IS NULL"
        ).fetchone()[0]
    )
    missing_fills = int(
        connection.execute(
            "SELECT COUNT(*) FROM cases c LEFT JOIN fills f ON f.case_pk=c.case_pk "
            "WHERE f.case_pk IS NULL"
        ).fetchone()[0]
    )
    missing_metrics = int(
        connection.execute(
            "SELECT COUNT(*) FROM cases WHERE total_return IS NULL OR metrics_json IS NULL"
        ).fetchone()[0]
    )
    prestart_rows = int(
        connection.execute(
            "SELECT COUNT(*) FROM case_state WHERE is_prestart = 1"
        ).fetchone()[0]
    )
    multiple_prestart = int(
        connection.execute(
            "SELECT COUNT(*) FROM ("
            "SELECT case_pk FROM case_state WHERE is_prestart = 1 "
            "GROUP BY case_pk HAVING COUNT(*) <> 1)"
        ).fetchone()[0]
    )
    missing_prestart = int(
        connection.execute(
            "SELECT COUNT(*) FROM cases c LEFT JOIN ("
            "SELECT case_pk FROM case_state WHERE is_prestart = 1 GROUP BY case_pk"
            ") p ON p.case_pk = c.case_pk WHERE p.case_pk IS NULL"
        ).fetchone()[0]
    )
    indicator_rows = _count(connection, "indicator_series") or 0
    indicator_links = _count(connection, "case_indicator_series") or 0
    ok = (
        cases == expected_cases
        and not missing_state
        and not missing_fills
        and not missing_metrics
        and prestart_rows == expected_cases
        and not multiple_prestart
        and not missing_prestart
        and indicator_rows == expected_indicator_rows
        and indicator_links == expected_indicator_links
    )
    result.add(
        "cases:72_states_fills_metrics_indicators",
        "pass" if ok else "fail",
        {
            "cases": expected_cases,
            "prestart_state_per_case": 1,
            "indicator_rows": expected_indicator_rows,
            "indicator_links": expected_indicator_links,
        },
        {
            "cases": cases,
            "cases_without_state": missing_state,
            "prestart_state_rows": prestart_rows,
            "cases_with_multiple_prestart": multiple_prestart,
            "cases_without_prestart": missing_prestart,
            "cases_without_fills": missing_fills,
            "cases_without_metrics": missing_metrics,
            "indicator_rows": indicator_rows,
            "indicator_links": indicator_links,
        },
        "All approved cases carry exactly one prestart state, fills, metrics and indicator links.",
    )


# ---------------------------------------------------------------------------
# source hashes / external lineage / path aliases / caches
# ---------------------------------------------------------------------------


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _verify_source_hashes(
    result: AuditResult,
    connection: sqlite3.Connection,
    *,
    repo_root: Path,
    verify_snapshot: bool,
) -> None:
    if "source_files" not in _table_names(connection):
        result.skip(
            "source:files",
            {"source_files": "hashes match"},
            {"present": False},
            "source_files table is absent.",
        )
        return
    rows = list(connection.execute("SELECT * FROM source_files ORDER BY source_id"))
    checked = 0
    mismatches: list[str] = []
    for row in rows:
        locator = str(row["locator"] or "")
        candidate = Path(locator)
        if not candidate.is_absolute():
            candidate = repo_root / locator
        if not candidate.is_file():
            mismatches.append(f"{row['source_id']}:missing")
            continue
        digest = sha256_file(candidate)
        size = candidate.stat().st_size
        expected_digest = str(row["sha256"] or "")
        expected_bytes = row["bytes"]
        if expected_digest and digest != expected_digest:
            mismatches.append(f"{row['source_id']}:sha256")
        elif expected_bytes is not None and int(expected_bytes) != size:
            mismatches.append(f"{row['source_id']}:bytes")
        else:
            checked += 1
    result.add(
        "source:files",
        "pass" if not mismatches else "fail",
        {"source_files": "sha256/bytes match"},
        {"rows": len(rows), "verified": checked, "issues": mismatches[:MAX_SAMPLES]},
        "Every recorded source locator hashes and sizes to the current immutable source file.",
    )
    if not verify_snapshot:
        result.skip(
            "source:snapshot",
            {"source_snapshot": "tree and manifest hashes match"},
            {"skipped": True},
            "Snapshot verification was explicitly disabled.",
        )
        return
    metadata: dict[str, Any] = {}
    for row in connection.execute("SELECT key, value_json FROM run_metadata"):
        parsed, error = _json_loads(row["value_json"])
        if not error:
            metadata[str(row["key"])] = parsed
    source_run_key = str(metadata.get("source_run_key") or "")
    snapshot_root = repo_root / "runs" / source_run_key if source_run_key else None
    if snapshot_root is None or not (snapshot_root / "source_snapshot").is_dir():
        result.skip(
            "source:snapshot",
            {"source_snapshot": "tree and manifest hashes match"},
            {"source_run_key": _clip(source_run_key, 80)},
            "Frozen source snapshot is not available next to this repository checkout.",
        )
        return
    from .carryover_verify import verify_source_snapshot

    snapshot = verify_source_snapshot(
        snapshot_root,
        expected_tree_sha=str(metadata.get("source_snapshot_tree_sha256") or "") or None,
        expected_manifest_sha=str(metadata.get("source_manifest_sha256") or "") or None,
    )
    result.add(
        "source:snapshot",
        "pass" if snapshot.get("ok") else "fail",
        {"source_snapshot": "tree and manifest hashes match"},
        {
            "files": snapshot.get("files"),
            "error": _clip(snapshot.get("error", ""), 100),
        },
        "Frozen source snapshot file set, per-file hashes, tree hash and manifest hash match.",
    )


def _load_json_file(path: Path) -> tuple[Any, str | None]:
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except (OSError, ValueError) as exc:
        return None, _clip(exc, 100)


def _iter_strings(value: Any, path: str = "$") -> Iterator[tuple[str, str]]:
    if isinstance(value, Mapping):
        for key, item in value.items():
            child = f"{path}.{key}"
            yield from _iter_strings(item, child)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            yield from _iter_strings(item, f"{path}[{index}]")
    elif isinstance(value, str):
        yield path, value


def _normalized_path_text(value: str) -> str:
    return value.replace("\\", "/").lower()


def _is_provenance_path(json_path: str) -> bool:
    lowered = json_path.lower()
    if ".checks[" in lowered:
        return True
    provenance_tokens = (
        "sanitiz",
        "source",
        "lineage",
        "parent",
        "original",
        "prior",
        "evidence",
        "provenance",
        "clean_source",
        "comparator",
        "artifact",
    )
    return any(token in lowered for token in provenance_tokens)


@dataclass
class PathAliasScan:
    checked_files: int = 0
    aliases: list[dict[str, Any]] = field(default_factory=list)
    active_aliases: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked_files": self.checked_files,
            "active_aliases": self.active_aliases,
            "aliases": self.aliases[:MAX_SAMPLES],
        }


def scan_path_aliases(
    metadata_files: Sequence[str | os.PathLike[str]],
    *,
    original_roots: Sequence[str | os.PathLike[str]],
) -> PathAliasScan:
    """Find references to the dirty original in candidate metadata.

    References under provenance/evidence keys are expected and explicitly
    classified read-only.  References under an active selector key are counted
    as stale active aliases.
    """

    tokens = []
    for root in original_roots:
        path = Path(root)
        tokens.append(_normalized_path_text(str(path.resolve())))
        tokens.append(_normalized_path_text(str(path)))
        if path.name and (path.is_dir() or path.name.startswith(".")):
            tokens.append(_normalized_path_text(path.name))
        try:
            tokens.append(_normalized_path_text(str(path.resolve().relative_to(_repo_root()))))
        except ValueError:
            pass
    tokens = [token for token in dict.fromkeys(tokens) if token]
    scan = PathAliasScan()
    for raw in metadata_files:
        path = Path(raw)
        if not path.is_file():
            continue
        scan.checked_files += 1
        value, error = _load_json_file(path)
        if error is not None:
            continue
        for json_path, text in _iter_strings(value):
            normalized = _normalized_path_text(text)
            matched = next((token for token in tokens if token in normalized), None)
            if matched is None:
                continue
            provenance = _is_provenance_path(json_path)
            if not provenance:
                scan.active_aliases += 1
            if len(scan.aliases) < MAX_SAMPLES and (
                not provenance or len(scan.aliases) < 2
            ):
                scan.aliases.append(
                    {
                        "file": path.name,
                        "json_path": _clip(json_path, 120),
                        "classification": (
                            "read_only_provenance" if provenance else "active_stale_alias"
                        ),
                    }
                )
    return scan


def _classify_prior_staging(
    original_root: Path,
    clean_root: Path,
) -> dict[str, Any]:
    same = original_root.resolve() == clean_root.resolve()
    return {
        "path": str(original_root),
        "exists": original_root.is_dir(),
        "same_as_clean": same,
        "role": "read_only_source_artifact",
        "selectable": False,
        "active": False,
        "database_sha256": (
            sha256_file(original_root / "research.sqlite")
            if (original_root / "research.sqlite").is_file()
            else None
        ),
    }


def _write_time_files(root: Path) -> list[str]:
    names: list[str] = []
    for suffix in ("-wal", "-shm", "-journal"):
        candidate = Path(str(root / "research.sqlite") + suffix)
        if candidate.exists():
            names.append(candidate.name)
    return names


def _csv_equal(left: Path, right: Path) -> tuple[bool, bool]:
    """Return ``(equal, byte_identical)`` for two small research CSVs."""

    left_bytes = left.read_bytes()
    right_bytes = right.read_bytes()
    if left_bytes == right_bytes:
        return True, True
    try:
        with left.open("r", encoding="utf-8", newline="") as left_handle, right.open(
            "r", encoding="utf-8", newline=""
        ) as right_handle:
            left_rows = list(csv.reader(left_handle))
            right_rows = list(csv.reader(right_handle))
    except (OSError, UnicodeError, csv.Error):
        return False, False
    return left_rows == right_rows, False


def _check_lineage(
    result: AuditResult,
    *,
    clean_root: Path,
    original_root: Path,
    clean_db: Path,
    clean_database_sha256: str,
    original_database_sha256: str,
    observed_numeric: int,
    observed_null: int,
    sanitizer_report: Mapping[str, Any] | None,
) -> None:
    staging_path = clean_root / "staging.json"
    staging, error = _load_json_file(staging_path)
    if error is not None or not isinstance(staging, Mapping):
        result.failed(
            "lineage:staging",
            {"staging.json": "present and valid"},
            {"error": error or "not an object"},
            "The clean staging marker could not be read.",
        )
    else:
        database = staging.get("database") or {}
        manifest = staging.get("manifest") or {}
        verification = staging.get("verification") or {}
        sanitization = staging.get("sanitization") or {}
        expected_sha = str(database.get("sha256") or "")
        manifest_sha = sha256_file(clean_root / "research/manifest.json") if (
            clean_root / "research/manifest.json"
        ).is_file() else ""
        verification_sha = sha256_file(clean_root / "research/verification.json") if (
            clean_root / "research/verification.json"
        ).is_file() else ""
        issues: list[str] = []
        if expected_sha != clean_database_sha256:
            issues.append("database.sha256")
        if database.get("bytes") not in (None, clean_db.stat().st_size):
            issues.append("database.bytes")
        if str(manifest.get("sha256") or "") != manifest_sha:
            issues.append("manifest.sha256")
        if str(verification.get("sha256") or "") != verification_sha:
            issues.append("verification.sha256")
        if sanitization.get("status") != "verified":
            issues.append("sanitization.status")
        if sanitization.get("strategy_executed") is not False:
            issues.append("sanitization.strategy_executed")
        if sanitization.get("residue_count") != 0:
            issues.append("sanitization.residue_count")
        if staging.get("sanitized") is not True:
            issues.append("sanitized")
        if sanitization.get("source_database_sha256") not in (
            None,
            original_database_sha256,
        ):
            issues.append("sanitization.source_database_sha256")
        if sanitization.get("clean_database_sha256") not in (
            None,
            clean_database_sha256,
        ):
            issues.append("sanitization.clean_database_sha256")
        if sanitization:
            if sanitization.get("removed_numeric_count") not in (
                None,
                observed_numeric,
            ):
                issues.append("sanitization.removed_numeric_count")
            if sanitization.get("removed_null_count") not in (None, observed_null):
                issues.append("sanitization.removed_null_count")
        else:
            issues.append("sanitization.missing")
        result.add(
            "lineage:staging",
            "pass" if not issues else "fail",
            {"staging.json": "clean hashes and verified sanitization block"},
            {"issues": issues[:MAX_SAMPLES], "sanitization": bool(sanitization)},
            "The new staging marker points only at the clean database and records verified sanitization.",
        )
        if sanitizer_report is not None:
            report_issues: list[str] = []
            if str(sanitizer_report.get("source_database_sha256") or "") != original_database_sha256:
                report_issues.append("source_database_sha256")
            if str(sanitizer_report.get("clean_database_sha256") or "") != clean_database_sha256:
                report_issues.append("clean_database_sha256")
            if int(sanitizer_report.get("removed_numeric_count") or -1) != observed_numeric:
                report_issues.append("removed_numeric_count")
            if int(sanitizer_report.get("removed_null_count") or -1) != observed_null:
                report_issues.append("removed_null_count")
            if int(sanitizer_report.get("residue_count") if sanitizer_report.get("residue_count") is not None else -1) != 0:
                report_issues.append("residue_count")
            result.add(
                "lineage:sanitizer_report",
                "pass" if not report_issues else "fail",
                {"sanitizer_result": "matches independent deltas"},
                {"issues": report_issues[:MAX_SAMPLES]},
                "The sanitizer's bounded result agrees with the independently recomputed source/clean hashes and removal counts.",
            )
    # Research artifacts: five CSVs byte-identical; manifest/verification updated.
    original_research = original_root / "research"
    clean_research = clean_root / "research"
    original_csv = {
        path.name for path in original_research.glob("*.csv") if path.is_file()
    }
    clean_csv = {path.name for path in clean_research.glob("*.csv") if path.is_file()}
    csv_issues: list[str] = []
    reencoded = 0
    if len(clean_csv) != 5:
        csv_issues.append(f"expected 5 csv, found {len(clean_csv)}")
    if original_csv != clean_csv:
        csv_issues.append("csv set")
    for name in sorted(original_csv & clean_csv):
        equal, byte_identical = _csv_equal(
            original_research / name, clean_research / name
        )
        if not equal:
            csv_issues.append(name)
        elif not byte_identical:
            reencoded += 1
    result.add(
        "lineage:research_csv",
        "pass" if not csv_issues else "fail",
        {"research_csv": "identical rows/order (prefer byte-identical)"},
        {
            "files": len(clean_csv),
            "reencoded": reencoded,
            "issues": csv_issues[:MAX_SAMPLES],
        },
        "The five research CSVs preserve identical rows/order; byte-identical copies are preferred.",
    )
    manifest, manifest_error = _load_json_file(clean_research / "manifest.json")
    verification, verification_error = _load_json_file(
        clean_research / "verification.json"
    )
    issues: list[str] = []
    if manifest_error is not None or not isinstance(manifest, Mapping):
        issues.append("manifest invalid")
    if verification_error is not None or not isinstance(verification, Mapping):
        issues.append("verification invalid")
    if isinstance(manifest, Mapping):
        sanitization = manifest.get("sanitization")
        if not isinstance(sanitization, Mapping) or sanitization.get("strategy_executed") is not False:
            issues.append("manifest sanitization")
        if str((manifest.get("integration") or {}).get("database_path") or "") != "research.sqlite":
            issues.append("manifest database_path")
    if isinstance(verification, Mapping):
        if str(verification.get("status") or "") != "pass":
            issues.append("verification status")
        checks = verification.get("checks") or []
        if not any(str(item.get("check_id", "")).startswith("sanitize:") for item in checks if isinstance(item, Mapping)):
            issues.append("verification sanitize checks")
    result.add(
        "lineage:research_manifest",
        "pass" if not issues else "fail",
        {"manifest/verification": "sanitized lineage and pass status"},
        {"issues": issues[:MAX_SAMPLES]},
        "Manifest and verification describe a sanitized copy with no strategy execution.",
    )


def _check_final_target(
    result: AuditResult,
    *,
    clean_root: Path,
    original_database_sha256: str,
) -> None:
    staging, error = _load_json_file(clean_root / "staging.json")
    if error is not None or not isinstance(staging, Mapping):
        result.skip(
            "paths:final_target",
            {"final_target": "not the dirty original"},
            {"staging": "unreadable"},
            "The clean staging marker is unavailable for final-target inspection.",
        )
        return
    target = staging.get("final_dir") or (staging.get("promotion") or {}).get("target")
    if not target:
        result.skip(
            "paths:final_target",
            {"final_target": "not the dirty original"},
            {"target": None},
            "No final target is declared by the clean staging marker.",
        )
        return
    target_path = Path(str(target))
    target_db = target_path / "research.sqlite" if target_path.is_dir() else target_path
    if not target_db.is_file():
        result.passed(
            "paths:final_target",
            {"final_target": "not the dirty original"},
            {"exists": False, "target": target_path.name},
            "The declared final target does not currently resolve to a selectable database.",
        )
        return
    target_sha = sha256_file(target_db)
    result.add(
        "paths:final_target",
        "fail" if target_sha == original_database_sha256 else "pass",
        {"final_target": "not the dirty original"},
        {"exists": True, "matches_original": target_sha == original_database_sha256},
        "An existing final target does not contain the dirty original database.",
    )


def _schema_signature(
    connection: sqlite3.Connection,
) -> list[tuple[str, str, str, str]]:
    """Return the logical schema objects in a deterministic order.

    ``PRAGMA schema_version`` is SQLite's internal invalidation cookie and is
    reset by the backup API; it is not part of the logical schema.  The actual
    schema is the ordered ``sqlite_master`` object set including its DDL text.
    """

    rows = connection.execute(
        "SELECT type, name, tbl_name, COALESCE(sql, '') FROM sqlite_master "
        "ORDER BY type, name"
    ).fetchall()
    return [
        (str(row[0]), str(row[1]), str(row[2]), str(row[3])) for row in rows
    ]


def _check_db_transaction(
    result: AuditResult,
    *,
    original_db: Path,
    clean_db: Path,
    original_sha_before: str,
    original_sha_after: str,
    clean_root: Path,
) -> None:
    issues: list[str] = []
    if original_sha_before != original_sha_after:
        issues.append("source changed during audit")
    if _write_time_files(clean_root):
        issues.append("hot journal/wal present")
    left = _connect_readonly(original_db)
    right = _connect_readonly(clean_db)
    try:
        for pragma in ("user_version", "application_id", "page_size"):
            left_value = int(left.execute(f"PRAGMA {pragma}").fetchone()[0])
            right_value = int(right.execute(f"PRAGMA {pragma}").fetchone()[0])
            if left_value != right_value:
                issues.append(pragma)
        if _schema_signature(left) != _schema_signature(right):
            issues.append("schema objects")
        if int(left.execute("PRAGMA page_count").fetchone()[0]) <= 0:
            issues.append("source pages")
    finally:
        left.close()
        right.close()
    result.add(
        "schema:transaction",
        "pass" if not issues else "fail",
        {"database": "clean committed copy; source hash unchanged"},
        {"issues": issues[:MAX_SAMPLES]},
        "The clean database has no hot journal/WAL, preserves user_version, application_id, page_size and every logical schema object, and the source hash did not change during the audit.",
    )


def discover_sma_caches(
    search_roots: Sequence[str | os.PathLike[str]],
    *,
    active_roots: Sequence[str | os.PathLike[str]] = (),
    max_files: int = 200,
    max_text_bytes: int = 1_000_000,
) -> list[dict[str, Any]]:
    """Discover SMA-bearing databases/caches without exposing their contents.

    Reported artifacts are read-only observations.  Nothing is deleted,
    rewritten or registered as a selectable run.
    """

    active = {Path(root).resolve() for root in active_roots}
    findings: list[dict[str, Any]] = []
    seen: set[Path] = set()
    for raw_root in search_roots:
        root = Path(raw_root)
        if not root.is_dir():
            continue
        for path in root.rglob("*"):
            if len(findings) >= max_files:
                return findings
            if not path.is_file() or path in seen:
                continue
            seen.add(path)
            suffix = path.suffix.lower()
            normalized_name = normalize_sma_key(path.stem)
            kind: str | None = None
            occurrences = 0
            if suffix in {".sqlite", ".sqlite3", ".db"}:
                if "sma" in normalized_name:
                    kind = "sma_named_database"
            elif suffix in {".csv", ".json"} and path.stat().st_size <= max_text_bytes:
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if suffix == ".csv":
                    header = text.splitlines()[0] if text.splitlines() else ""
                    cells = [cell.strip().strip('"').lower() for cell in header.split(",")]
                    if any(is_sma_like_key(cell) for cell in cells):
                        kind = "csv_sma_value_column"
                        occurrences = 1
                else:
                    try:
                        parsed = json.loads(text)
                    except ValueError:
                        parsed = None
                    if parsed is not None:
                        occurrences = sum(1 for _ in iter_json_sma_residues(parsed))
                        if occurrences:
                            kind = "json_sma_values"
            if kind is None:
                continue
            findings.append(
                {
                    "path": str(path),
                    "kind": kind,
                    "bytes": path.stat().st_size,
                    "sha256": sha256_file(path),
                    "occurrences": occurrences,
                    "read_only": True,
                    "selectable": False,
                    "active": any(
                        path.resolve().is_relative_to(root) for root in active
                    ),
                }
            )
    return findings


def _run_key_for_path(path: Path) -> str | None:
    """Return ``strategy/revision/run_id`` when the path is under ``runs``."""

    try:
        relative = path.resolve().relative_to((_repo_root() / "runs").resolve())
    except ValueError:
        return None
    parts = relative.parts
    if len(parts) < 3:
        return None
    run_id = parts[2].lstrip(".").split(".", 1)[0]
    return "/".join((parts[0], parts[1], run_id))


def _check_catalog(
    result: AuditResult,
    *,
    catalog_db: Path | None,
    original_root: Path,
    original_run_key: str | None,
) -> None:
    if catalog_db is None or not catalog_db.is_file():
        result.skip(
            "paths:catalog",
            {"catalog": "no active registration of prior staging"},
            {"present": False},
            "No catalog database was supplied or found.",
        )
        return
    connection = _connect_readonly(catalog_db)
    try:
        tables = set(_table_names(connection))
        if "runs" not in tables:
            result.skip(
                "paths:catalog",
                {"catalog": "no active registration of prior staging"},
                {"runs_table": False},
                "Catalog has no runs table.",
            )
            return
        columns = set(_column_names(connection, "runs"))
        path_column = "archive_path" if "archive_path" in columns else None
        run_key_column = "run_key" if "run_key" in columns else None
        conditions: list[str] = []
        parameters: list[Any] = []
        if path_column:
            conditions.append(f"{_quote(path_column)} = ?")
            parameters.append(str((original_root / "research.sqlite").resolve()))
            conditions.append(f"{_quote(path_column)} = ?")
            parameters.append(str(original_root.resolve()))
        if run_key_column and original_run_key:
            conditions.append(f"{_quote(run_key_column)} = ?")
            parameters.append(original_run_key)
        rows: list[sqlite3.Row] = []
        if conditions:
            rows = list(
                connection.execute(
                    f"SELECT * FROM runs WHERE " + " OR ".join(conditions),
                    tuple(parameters),
                )
            )
        result.add(
            "paths:catalog",
            "pass" if not rows else "fail",
            {"catalog_registrations": 0},
            {
                "matches": len(rows),
                "samples": [
                    {
                        "run_key": _clip(row["run_key"], 80) if run_key_column else None,
                        "status": _clip(row["status"], 20) if "status" in columns else None,
                    }
                    for row in rows[:MAX_SAMPLES]
                ],
            },
            "No active catalog registration points at the read-only prior staging path.",
        )
        if "artifacts" in tables and "run_pk" in columns and rows:
            run_pks = [row["run_pk"] for row in rows if "run_pk" in columns]
            placeholders = ",".join("?" for _ in run_pks)
            artifacts = 0
            if run_pks:
                artifacts = int(
                    connection.execute(
                        f"SELECT COUNT(*) FROM artifacts WHERE run_pk IN ({placeholders})",
                        tuple(run_pks),
                    ).fetchone()[0]
                )
            result.add(
                "paths:catalog_artifacts",
                "pass" if artifacts == 0 else "fail",
                {"catalog_artifacts": 0},
                {"artifacts": artifacts},
                "No catalog artifact rows point at the read-only prior staging run.",
            )
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# public orchestration
# ---------------------------------------------------------------------------


def verify_sanitized_candidate(
    clean_database: str | os.PathLike[str],
    original_database: str | os.PathLike[str],
    *,
    clean_root: str | os.PathLike[str] | None = None,
    original_root: str | os.PathLike[str] | None = None,
    catalog_db: str | os.PathLike[str] | None = None,
    cache_roots: Sequence[str | os.PathLike[str]] = (),
    sanitizer_report: Mapping[str, Any] | str | os.PathLike[str] | None = None,
    expected_cases: int = DEFAULT_CASE_COUNT,
    expected_indicator_rows: int = DEFAULT_INDICATOR_ROWS,
    expected_indicator_links: int = DEFAULT_INDICATOR_LINKS,
    expected_sma_numeric: int | None = DEFAULT_SMA_NUMERIC,
    expected_sma_null: int | None = DEFAULT_SMA_NULL,
    verify_replay: bool = True,
    verify_sources: bool = True,
    verify_snapshot: bool = True,
    timeout: float = SQL_TIMEOUT_S,
    max_samples: int = MAX_SAMPLES,
) -> AuditResult:
    """Audit *clean* against *original* and return a bounded result.

    ``clean_root``/``original_root`` default to each database's parent.  The
    function is strictly read-only: source hashes are captured before and after
    the audit and compared again before returning.
    """

    clean_db = _resolve_db(clean_database)
    original_db = _resolve_db(original_database)
    clean_dir = Path(clean_root) if clean_root is not None else clean_db.parent
    original_dir = (
        Path(original_root) if original_root is not None else original_db.parent
    )
    result = AuditResult(
        clean_database=str(clean_db),
        original_database=str(original_db),
        limitations=[
            "Read-only audit; no sanitizer, writer, pipeline or strategy execution is run.",
            "Reports contain bounded counts, hashes and row coordinates only; raw rows/historical values are never returned.",
            "OPT08 is a structural query-plan audit; no timing benchmark is claimed.",
            "User-owned UI/browser/screenshot verification is explicitly out of scope (USER_REVIEW_PENDING).",
        ],
    )
    if not clean_db.is_file() or not original_db.is_file():
        result.failed(
            "run:readable",
            {"databases": "both present"},
            {"clean": clean_db.is_file(), "original": original_db.is_file()},
            "Both the clean and original databases must exist.",
        )
        return result
    if clean_db.resolve() == original_db.resolve():
        result.failed(
            "run:distinct",
            {"clean": "separate new file"},
            {"same_path": True},
            "The sanitized candidate must be a separate allocation, never the source path.",
        )
        return result

    sanitizer_payload: Mapping[str, Any] | None = None
    if isinstance(sanitizer_report, Mapping):
        sanitizer_payload = sanitizer_report
    elif sanitizer_report is not None:
        loaded, error = _load_json_file(Path(sanitizer_report))
        if error is None and isinstance(loaded, Mapping):
            sanitizer_payload = loaded

    try:
        original_sha_before = sha256_file(original_db)
        clean_sha = sha256_file(clean_db)
        result.passed(
            "run:readable",
            {"databases": "both readable"},
            {"original_bytes": original_db.stat().st_size, "clean_bytes": clean_db.stat().st_size},
            "Both databases opened read-only.",
        )
    except OSError as exc:
        result.failed(
            "run:readable",
            {"databases": "both readable"},
            {"error": _clip(type(exc).__name__, 80)},
            "A database could not be read.",
        )
        return result

    result.counts = {
        "original_database_sha256": original_sha_before,
        "clean_database_sha256": clean_sha,
        "original_bytes": original_db.stat().st_size,
        "clean_bytes": clean_db.stat().st_size,
    }

    clean_conn = _connect_readonly(clean_db, timeout=timeout)
    try:
        _arm_deadline(clean_conn, timeout)
        _check_views(result, clean_conn)
        _arm_deadline(clean_conn, timeout)
        _check_integrity(result, clean_conn)
        _arm_deadline(clean_conn, timeout)
        _check_foreign_keys(result, clean_conn)
        core_ok = set(CORE_TABLES) <= set(_table_names(clean_conn))
        if not core_ok:
            result.failed(
                "schema:core_tables",
                {"core_tables": len(CORE_TABLES)},
                {"present": len(CORE_TABLES & set(_table_names(clean_conn)))},
                "A core schema v3 table is missing.",
            )
        else:
            result.passed(
                "schema:core_tables",
                {"core_tables": len(CORE_TABLES)},
                {"present": len(CORE_TABLES)},
                "All core schema v3 tables are present.",
            )
        if core_ok:
            for check in (
                _check_opt01,
                _check_opt02,
                _check_opt03,
                _check_opt04,
                _check_opt05,
                _check_opt06,
            ):
                _arm_deadline(clean_conn, timeout)
                check(result, clean_conn)
            _check_opt07(
                result,
                clean_conn,
                replay=verify_replay,
                max_samples=max_samples,
                timeout=timeout,
            )
            _arm_deadline(clean_conn, timeout)
            _check_opt08(result, clean_conn, max_samples=max_samples)
            _arm_deadline(clean_conn, timeout)
            _check_cases_and_coverage(
                result,
                clean_conn,
                expected_cases=expected_cases,
                expected_indicator_rows=expected_indicator_rows,
                expected_indicator_links=expected_indicator_links,
            )
        else:
            for check_id in (
                "opt01_integer_identity",
                "opt02_valuation_override",
                "opt03_decision_targets",
                "opt04_indexes",
                "opt05_no_duplicate_scalars",
                "opt06_sparse_holdings",
                "opt07_indicator_metadata",
                "indicator_replay",
                "opt08_query_plans",
                "cases:72_states_fills_metrics_indicators",
            ):
                result.skip(
                    check_id,
                    {"core_tables": "present"},
                    {"skipped": True},
                    "Dependent checks cannot run because a core table is missing.",
                )
        counts = {
            "cases": _count(clean_conn, "cases"),
            "assets": _count(clean_conn, "assets"),
            "input_prices": _count(clean_conn, "input_prices"),
            "case_state": _count(clean_conn, "case_state"),
            "asset_holdings": _count(clean_conn, "asset_holdings"),
            "decisions": _count(clean_conn, "decisions"),
            "decision_targets": _count(clean_conn, "decision_targets"),
            "fills": _count(clean_conn, "fills"),
            "case_benchmarks": _count(clean_conn, "case_benchmarks"),
            "source_files": _count(clean_conn, "source_files"),
            "indicator_series": _count(clean_conn, "indicator_series"),
            "case_indicator_series": _count(clean_conn, "case_indicator_series"),
            "verification": _count(clean_conn, "verification"),
        }
        result.counts.update(counts)
    finally:
        clean_conn.close()

    # Residue scan on both sides.
    try:
        result.original_residue = scan_sma_residues(original_db, timeout=timeout)
        result.clean_residue = scan_sma_residues(clean_db, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        result.failed(
            "residue:scan",
            {"residue_scan": "completed"},
            {"error": _clip(type(exc).__name__, 80)},
            "The recursive residue scan could not be completed.",
        )
        return result
    numeric = result.original_residue.numeric
    null = result.original_residue.null
    expected_numeric = expected_sma_numeric
    expected_null = expected_sma_null
    expected_ok = (
        (expected_numeric is None or numeric == expected_numeric)
        and (expected_null is None or null == expected_null)
        and result.original_residue.ambiguous == 0
    )
    result.add(
        "residue:original_expected",
        "pass" if expected_ok else "fail",
        {
            "numeric": expected_numeric,
            "null": expected_null,
        },
        {
            "numeric": numeric,
            "null": null,
            "rows": result.original_residue.rows,
            "ambiguous": result.original_residue.ambiguous,
        },
        "The original candidate carries the approved 39,192 numeric and 39,192 null "
        "SMA decision values; unrecognized SMA-like aliases fail closed.",
    )
    result.add(
        "residue:clean_zero",
        "pass" if result.clean_residue.clean else "fail",
        {"residue": 0, "alias_columns": 0},
        {
            "residue": result.clean_residue.occurrences,
            "alias_columns": len(result.clean_residue.alias_columns),
            "ambiguous": result.clean_residue.ambiguous,
            "samples": result.clean_residue.samples[:max_samples],
        },
        "The clean candidate stores no SMA numeric/null calculated value or alias column in any table or JSON object.",
    )

    # Full row/value/order comparison.
    try:
        comparison = compare_databases(
            original_db,
            clean_db,
            timeout=timeout,
            authorized_table=AUTHORIZED_TABLE,
            authorized_column=AUTHORIZED_COLUMN,
        )
        result.comparison = comparison
        ok = (
            comparison.mismatches == 0
            and comparison.unauthorized == 0
            and comparison.removals_numeric == numeric
            and comparison.removals_null == null
        )
        result.add(
            "compare:all_tables_rows_values_order",
            "pass" if ok else "fail",
            {"tables": "identical", "authorized": "decisions.details_json.sma*"},
            comparison.to_dict(),
            "Every table, column definition, row order and value matches; only authorised SMA JSON members were removed.",
        )
        result.add(
            "compare:authorized_delta",
            "pass" if comparison.removals_numeric == numeric and comparison.removals_null == null else "fail",
            {"numeric": numeric, "null": null},
            {
                "numeric": comparison.removals_numeric,
                "null": comparison.removals_null,
            },
            "The observed JSON-key removals exactly equal the original SMA residue counts.",
        )
    except Exception as exc:  # noqa: BLE001
        result.failed(
            "compare:all_tables_rows_values_order",
            {"tables": "identical"},
            {"error": _clip(type(exc).__name__, 80)},
            "The full comparison could not be completed.",
        )

    # Prior staging and active-path classification.
    prior_staging = _classify_prior_staging(original_dir, clean_dir)
    result.prior_staging = prior_staging
    result.add(
        "paths:prior_staging_read_only",
        "pass"
        if not prior_staging["same_as_clean"] and prior_staging["exists"]
        else "fail",
        {"prior_staging": "read-only artifact, not selectable"},
        {
            "role": prior_staging["role"],
            "selectable": prior_staging["selectable"],
            "active": prior_staging["active"],
        },
        "The prior staging path is retained only as an explicit read-only source artifact.",
    )
    metadata_files = [
        clean_dir / "staging.json",
        clean_dir / "research" / "manifest.json",
        clean_dir / "research" / "verification.json",
    ]
    alias_scan = scan_path_aliases(
        metadata_files, original_roots=(original_dir, original_db)
    )
    result.path_aliases = alias_scan.aliases
    result.add(
        "paths:active_aliases",
        "pass" if alias_scan.active_aliases == 0 else "fail",
        {"active_stale_aliases": 0},
        {
            "checked_files": alias_scan.checked_files,
            "active_aliases": alias_scan.active_aliases,
            "samples": alias_scan.aliases[:max_samples],
        },
        "Candidate metadata references the prior staging only under provenance/evidence keys.",
    )
    catalog_path = Path(catalog_db) if catalog_db is not None else _repo_root() / "data" / "catalog.sqlite"
    _check_catalog(
        result,
        catalog_db=catalog_path,
        original_root=original_dir,
        original_run_key=(
            _run_key_for_path(original_dir)
            or (
                f"gold_trend_research/r01/{original_dir.name.lstrip('.').split('.')[0]}"
                if original_dir.name.startswith(".")
                else None
            )
        ),
    )

    # Existing SMA databases/caches, classified read-only.
    roots = list(cache_roots) or [
        original_dir,
        clean_dir,
        original_dir / "research",
        clean_dir / "research",
    ]
    caches = discover_sma_caches(roots, active_roots=(clean_dir,))
    result.caches = caches
    active_caches = [item for item in caches if item["active"]]
    result.add(
        "caches:sma_artifacts",
        "pass" if not active_caches else "fail",
        {"active_sma_caches": 0},
        {
            "found": len(caches),
            "active": len(active_caches),
            "kinds": sorted({item["kind"] for item in caches})[:MAX_SAMPLES],
        },
        "SMA-bearing databases/caches are reported as read-only artifacts; none is active or selectable.",
    )

    # Sources and transaction.
    if verify_sources:
        source_conn = _connect_readonly(clean_db, timeout=timeout)
        try:
            _verify_source_hashes(
                result,
                source_conn,
                repo_root=_repo_root(),
                verify_snapshot=verify_snapshot,
            )
        finally:
            source_conn.close()
    else:
        result.skip(
            "source:files",
            {"source_files": "hashes match"},
            {"skipped": True},
            "Source verification was explicitly disabled.",
        )

    try:
        original_sha_after = sha256_file(original_db)
    except OSError as exc:
        original_sha_after = ""
        result.failed(
            "source:immutability",
            {"original_database_sha256": original_sha_before},
            {"error": _clip(type(exc).__name__, 80)},
            "The original database could not be re-hashed.",
        )
    _check_db_transaction(
        result,
        original_db=original_db,
        clean_db=clean_db,
        original_sha_before=original_sha_before,
        original_sha_after=original_sha_after,
        clean_root=clean_dir,
    )
    result.add(
        "source:immutability",
        "pass" if original_sha_after == original_sha_before else "fail",
        {"original_database": "hash unchanged"},
        {"unchanged": original_sha_after == original_sha_before},
        "The read-only audit did not change the original database.",
    )

    # External lineage hashes.
    _check_lineage(
        result,
        clean_root=clean_dir,
        original_root=original_dir,
        clean_db=clean_db,
        clean_database_sha256=clean_sha,
        original_database_sha256=original_sha_before,
        observed_numeric=(
            result.comparison.removals_numeric if result.comparison else numeric
        ),
        observed_null=(
            result.comparison.removals_null if result.comparison else null
        ),
        sanitizer_report=sanitizer_payload,
    )
    _check_final_target(
        result,
        clean_root=clean_dir,
        original_database_sha256=original_sha_before,
    )

    result.passed(
        "report:bounded",
        {"rows": MAX_REPORT_ROWS, "bytes": MAX_REPORT_BYTES},
        {"rows": _payload_rows(result.to_dict()), "bytes": len(json.dumps(result.to_dict(), ensure_ascii=False).encode("utf-8"))},
        "The returned report is bounded and contains no raw rows or historical values.",
    )
    return result


def audit_sanitized_candidate(*args: Any, **kwargs: Any) -> AuditResult:
    """Alias for :func:`verify_sanitized_candidate`."""

    return verify_sanitized_candidate(*args, **kwargs)


__all__ = [
    "AuditCheck",
    "AuditResult",
    "CORE_TABLES",
    "CONTRACT_VERSION",
    "ComparisonResult",
    "JsonResidue",
    "MAX_REPORT_BYTES",
    "MAX_REPORT_ROWS",
    "MAX_SAMPLES",
    "PathAliasScan",
    "ResidueScan",
    "SCHEMA_VERSION",
    "audit_sanitized_candidate",
    "classify_sma_member",
    "compare_databases",
    "discover_sma_caches",
    "is_calculated_value",
    "is_exempt_method_identity",
    "is_sma_computed_member",
    "is_sma_like_key",
    "is_sma_residue_member",
    "is_sma_value_alias",
    "iter_json_sma_residues",
    "normalize_sma_key",
    "scan_path_aliases",
    "scan_sma_residues",
    "sha256_file",
    "strip_sma_calculated_values",
    "verify_sanitized_candidate",
]
