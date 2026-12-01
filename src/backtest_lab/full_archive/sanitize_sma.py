"""Crash-safe, explicit-user-approved SMA residue sanitizer.

This module produces a *new* staging candidate from an existing staged Run
without executing a strategy or touching the original candidate.  The only
database change is removal of SMA *calculated values* from decision JSON:

``decisions.details_json`` members whose normalized key is an approved
computed-SMA alias (``sma``, ``sma105``, ``sma_105``, ``SMA105``,
``sma105_value``, ``sma20_average``, ...) and whose value is numeric or
``null``, at any nesting depth.  Bare method/parameter metadata (for example
``sma_days`` inside ``indicator_series.parameters_json``) and string identities
are preserved; an ambiguous alias-shaped scalar fails closed.

Every other database value, table row, key order and indicator-method
metadata/fingerprint is preserved.  Computed SMA residue found anywhere else,
or an unhandled SMA-like value in a decision, fails closed before a candidate
is committed.  The original staging directory is opened read-only, hashed
before and after, and is never modified.

The candidate is assembled in a private sibling directory and committed with a
single directory rename.  A failed run leaves no partial candidate at the
requested output path.  Re-running with the same explicit output path is a
no-op only when the recorded sanitization evidence still matches the source and
the candidate's own hashes.

CLI::

    python -m backtest_lab.full_archive.sanitize_sma \
        --source-staging runs/.../.20261201-0002.native-staging

The seven research outputs (five CSVs plus ``manifest.json`` and
``verification.json``) are written from the source outputs when they still
match the source manifest, or deterministically exported from the copied
database when they do not.  No Runtime or strategy path is imported or run.
"""

from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

__all__ = [
    "SMA_SANITIZER_BUILDER",
    "SANITIZER_VERSION",
    "SmaCleanStats",
    "SmaSanitizationResult",
    "SmaSanitizerConflictError",
    "SmaSanitizerError",
    "SmaSanitizerNoResidueError",
    "SmaSanitizerUnsupportedResidueError",
    "clean_decoded_sma",
    "is_computed_sma_key",
    "is_computed_sma_member",
    "iter_computed_sma_members",
    "main",
    "sanitize_sma_json",
    "sanitize_sma_staging",
]

SANITIZER_VERSION = "1.0.0"
SMA_SANITIZER_BUILDER = "backtest_lab.full_archive.sanitize_sma"

RUN_SCHEMA_VERSION = 3
RUN_ID_PATTERN = re.compile(r"^\d{8}-\d{4}$")

PUBLISHED_CSVS = (
    "summary.csv",
    "comparison.csv",
    "annual.csv",
    "regime.csv",
    "underperformance_periods.csv",
)
PUBLISHED_DOCUMENTS = ("manifest.json", "verification.json")

# Canonical table -> artifact kind, matching the native pipeline vocabulary.
_ARTIFACT_KINDS = {
    "summary.csv": "case_summary",
    "comparison.csv": "case_comparison",
    "annual.csv": "annual_performance",
    "regime.csv": "regime_periods",
    "underperformance_periods.csv": "underperformance_periods",
}

# Normalized key forms that denote a stored SMA calculated value.  The
# canonical shape is ``sma`` + optional period digits + an optional approved
# calculated-value suffix (``sma``, ``sma105``, ``SMA_105``, ``sma105_value``,
# ``sma20_average``, ...).  The explicit set below records the discovered
# production residue and common spellings; the regexes extend the same shape to
# any period.  Bare ``signal``, ``direction``, ``sma_days`` and
# method/fingerprint identities never match: they are decision or method
# metadata and must be preserved.  A near-alias such as ``sma105_custom`` is
# ambiguous and fails closed when it carries a calculated-looking scalar.
SMA_COMPUTED_KEY_ALIASES = frozenset(
    {
        "sma",
        "sma105",
        "sma105value",
        "sma105values",
        "sma105calc",
        "sma105calculated",
        "sma105computed",
        "sma105result",
        "sma105close",
        "computedsma105",
        "calculatedsma105",
    }
)
_SMA_ALIAS_BASE = re.compile(r"^sma\d*$")
_SMA_ALIAS_SUFFIX = re.compile(
    r"^sma\d*"
    r"(?:values?|seriess?|histories?|history|curves?|levels?|lines?|prices?|"
    r"closes?|avgs?|averages?|means?|signals?|directions?|flags?|calcs?|"
    r"calculated|computed|results?)$"
)
# Method/parameter identities from the binding audit contract.  These never
# name a calculated value even when their value is numeric.
SMA_METHOD_IDENTITY_KEYS = frozenset(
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
# Bare period parameters are registry metadata, not values, but only inside the
# indicator method registry.  A decision's ``{"sma": 105}`` detail remains a
# computed value.
SMA_PARAMETER_METADATA_KEYS = frozenset({"sma", "smaperiod", "smadays"})
_NUMERIC_STRING = re.compile(
    r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$"
)

_PASS_STATUSES = {"pass", "passed", "ok", "completed", "complete", "verified"}
_FAIL_STATUSES = {"fail", "failed", "error", "blocked", "partial"}
_JSON_COLUMN_SUFFIX = "_json"
_MAX_FINDINGS = 10
_MAX_EVIDENCE_CHARS = 900

_SMA_RAW_HINT = re.compile(
    r'"(?:sma\d*(?:[_-]?(?:value|values|calc|calculated|computed|result|'
    r'close|signal|direction|average))?|computedsma\d*|calculatedsma\d*)"\s*:',
    re.IGNORECASE,
)


class SmaSanitizerError(RuntimeError):
    """Base exception for sanitizer failures."""


class SmaSanitizerConflictError(SmaSanitizerError):
    """The source or destination evidence is inconsistent or already exists."""


class SmaSanitizerNoResidueError(SmaSanitizerError):
    """The declared source contains no approved SMA computed residue."""


class SmaSanitizerUnsupportedResidueError(SmaSanitizerError):
    """SMA residue exists in an unapproved representation or location."""


@dataclass(frozen=True)
class SmaCleanStats:
    """Counts of removed computed-SMA JSON members."""

    removed_numeric: int = 0
    removed_null: int = 0
    affected_containers: int = 0

    @property
    def removed_total(self) -> int:
        return int(self.removed_numeric) + int(self.removed_null)

    @property
    def changed(self) -> bool:
        return self.removed_total > 0

    def __add__(self, other: "SmaCleanStats") -> "SmaCleanStats":
        if not isinstance(other, SmaCleanStats):
            return NotImplemented
        return SmaCleanStats(
            removed_numeric=self.removed_numeric + other.removed_numeric,
            removed_null=self.removed_null + other.removed_null,
            affected_containers=self.affected_containers
            + other.affected_containers,
        )

    def to_dict(self) -> dict[str, int]:
        return {
            "removed_numeric": self.removed_numeric,
            "removed_null": self.removed_null,
            "removed_total": self.removed_total,
            "affected_containers": self.affected_containers,
        }


@dataclass(frozen=True)
class SmaSanitizationResult:
    """Bounded result metadata for one sanitized candidate."""

    status: str
    source_staging_dir: str
    output_staging_dir: str
    source_database_sha256: str
    clean_database_sha256: str
    source_database_bytes: int
    clean_database_bytes: int
    removed_numeric_count: int
    removed_null_count: int
    removed_total_count: int
    affected_decision_rows: int
    scanned_tables: tuple[str, ...]
    scanned_json_columns: tuple[str, ...]
    residue_count: int
    database_delta_rows_compared: int
    database_delta_mismatches: int
    indicator_series_rows: int
    case_indicator_links: int
    case_rows: int
    decision_rows: int
    artifacts: Mapping[str, Mapping[str, Any]]
    manifest_sha256: str
    verification_sha256: str
    staging_marker_sha256: str
    reused_existing: bool
    generated_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "sanitizer": SMA_SANITIZER_BUILDER,
            "sanitizer_version": SANITIZER_VERSION,
            "source_staging_dir": self.source_staging_dir,
            "output_staging_dir": self.output_staging_dir,
            "source_database_sha256": self.source_database_sha256,
            "clean_database_sha256": self.clean_database_sha256,
            "source_database_bytes": self.source_database_bytes,
            "clean_database_bytes": self.clean_database_bytes,
            "removed_numeric_count": self.removed_numeric_count,
            "removed_null_count": self.removed_null_count,
            "removed_total_count": self.removed_total_count,
            "affected_decision_rows": self.affected_decision_rows,
            "scanned_tables": list(self.scanned_tables),
            "scanned_json_columns": list(self.scanned_json_columns),
            "residue_count": self.residue_count,
            "database_delta_rows_compared": self.database_delta_rows_compared,
            "database_delta_mismatches": self.database_delta_mismatches,
            "indicator_series_rows": self.indicator_series_rows,
            "case_indicator_links": self.case_indicator_links,
            "case_rows": self.case_rows,
            "decision_rows": self.decision_rows,
            "artifacts": {
                name: dict(entry) for name, entry in self.artifacts.items()
            },
            "manifest_sha256": self.manifest_sha256,
            "verification_sha256": self.verification_sha256,
            "staging_marker_sha256": self.staging_marker_sha256,
            "reused_existing": self.reused_existing,
            "strategy_executed": False,
            "source_modified": False,
            "catalog_registration": "not_performed",
            "generated_at_utc": self.generated_at_utc,
        }


# ---------------------------------------------------------------------------
# public recursive cleaning API (shared with writer/reader boundaries)
# ---------------------------------------------------------------------------


def _normalize_key(key: object) -> str:
    return re.sub(r"[\s_.\-]+", "", str(key).strip().lower())


def is_computed_sma_key(key: object) -> bool:
    """Return whether *key* names an SMA calculated value.

    Matches bare ``sma``, ``sma`` + period digits and the approved value
    suffixes.  Binding method/parameter identities such as ``sma_days`` never
    match.
    """

    normalized = _normalize_key(key)
    if normalized in SMA_METHOD_IDENTITY_KEYS:
        return False
    if normalized in SMA_COMPUTED_KEY_ALIASES:
        return True
    if (
        _SMA_ALIAS_BASE.fullmatch(normalized)
        or _SMA_ALIAS_SUFFIX.fullmatch(normalized)
    ):
        return True
    # Legacy spellings prefix the whole alias with computed/calculated.  The
    # binding audit accepts these as residue too, so both sides remove them.
    for prefix in ("computed", "calculated"):
        if normalized.startswith(prefix):
            remainder = normalized[len(prefix) :]
            if (
                _SMA_ALIAS_BASE.fullmatch(remainder)
                or _SMA_ALIAS_SUFFIX.fullmatch(remainder)
            ):
                return True
    return False


def _is_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
    )


def _is_numeric_string(value: object) -> bool:
    return isinstance(value, str) and bool(_NUMERIC_STRING.fullmatch(value.strip()))


def _is_indicator_parameters_path(path: object) -> bool:
    """True for the indicator-method registry's ``parameters_json`` container."""

    normalized = _normalize_key(path)
    return (
        normalized.startswith("indicatorseries")
        and "parametersjson" in normalized
    )


def _is_method_parameter_member(key: object, value: object, path: object) -> bool:
    """True for a bare period parameter stored in the indicator registry."""

    return (
        (value is None or _is_number(value))
        and _normalize_key(key) in SMA_PARAMETER_METADATA_KEYS
        and _is_indicator_parameters_path(path)
    )


def _is_ambiguous_unknown_sma_member(key: object, value: object) -> bool:
    """True for an unapproved near-alias carrying a calculated-looking scalar.

    Per the binding audit contract, keys that start with ``sma`` or contain
    ``sma105`` and are not a binding method identity are ambiguous when they
    carry numeric/null (or a numeric string).  ``sma_note`` with a method
    string is preserved by non-strict metadata cleaning; a value there fails
    closed instead of being silently kept or silently removed.
    """

    normalized = _normalize_key(key)
    if normalized in SMA_METHOD_IDENTITY_KEYS:
        return False
    if is_computed_sma_key(key):
        return False
    if not (normalized.startswith("sma") or "sma105" in normalized):
        return False
    return (
        value is None
        or _is_number(value)
        or _is_numeric_string(value)
    )


def is_computed_sma_member(
    key: object,
    value: object,
    *,
    path: object = "",
) -> bool:
    """Predicate used by writer/reader boundaries.

    True only for an approved alias key carrying a numeric or ``null`` value.
    Booleans, strings and containers are not silently classified as computed
    values; strict callers handle those separately.  Bare period parameters in
    the indicator method registry are metadata, not computed values.
    """

    if _is_method_parameter_member(key, value, path):
        return False
    return is_computed_sma_key(key) and (value is None or _is_number(value))


def clean_decoded_sma(
    value: Any,
    *,
    path: str = "",
    strict_values: bool = True,
) -> tuple[Any, SmaCleanStats]:
    """Recursively copy *value* without computed-SMA object members.

    The input is never mutated.  Lists are traversed, dictionaries preserve
    the insertion order of surviving members, and all non-SMA values are
    returned unchanged.  Numeric/``null`` members of the approved aliases
    (including bare ``sma`` and its period/suffix forms) are removed at any
    depth.  Bare period parameters inside the indicator method registry are
    preserved.

    When ``strict_values`` is true, an alias key carrying a string/bool value
    raises :class:`SmaSanitizerUnsupportedResidueError` rather than guessing
    that it is metadata.  Use ``strict_values=False`` only for known
    method-metadata scans, where non-numeric fingerprint strings are
    legitimate.  A numeric-looking string or boolean remains ambiguous and
    fails closed in either mode, as does a calculated-looking value under an
    unrecognized near-alias such as ``sma105_custom``.
    """

    numeric = 0
    nulls = 0
    containers = 0

    def walk(node: Any, node_path: str) -> Any:
        nonlocal numeric, nulls, containers
        if isinstance(node, Mapping):
            cleaned: dict[Any, Any] = {}
            removed_here = False
            for key, item in node.items():
                child_path = f"{node_path}.{key}" if node_path else str(key)
                if _is_method_parameter_member(key, item, node_path):
                    cleaned[key] = walk(item, child_path)
                    continue
                if is_computed_sma_key(key):
                    if item is None:
                        nulls += 1
                        removed_here = True
                        continue
                    if _is_number(item):
                        numeric += 1
                        removed_here = True
                        continue
                    if (
                        strict_values
                        or isinstance(item, bool)
                        or _is_numeric_string(item)
                    ):
                        raise SmaSanitizerUnsupportedResidueError(
                            "unhandled computed-SMA value at "
                            f"{child_path!r}: {type(item).__name__}"
                        )
                    # Non-strict metadata scans may legitimately store a
                    # non-numeric identity string (for example a fingerprint).
                elif _is_ambiguous_unknown_sma_member(key, item):
                    raise SmaSanitizerUnsupportedResidueError(
                        "unrecognized SMA-like computed value at "
                        f"{child_path!r}; approved aliases are sma[<period>]"
                        "[_value|_signal|_average|...] and bare period "
                        "parameters are only metadata inside the indicator "
                        "method registry"
                    )
                cleaned[key] = walk(item, child_path)
            if removed_here:
                containers += 1
            return cleaned
        if isinstance(node, list):
            return [walk(item, f"{node_path}[{index}]") for index, item in enumerate(node)]
        return node

    cleaned_value = walk(value, path)
    return cleaned_value, SmaCleanStats(
        removed_numeric=numeric,
        removed_null=nulls,
        affected_containers=containers,
    )


def sanitize_sma_json(
    text: str,
    *,
    path: str = "",
    strict_values: bool = True,
) -> tuple[str, SmaCleanStats]:
    """Remove computed-SMA members from a JSON text string.

    Clean text is returned byte-for-byte.  When a member is removed the
    surviving object order is preserved and the text is emitted in the
    canonical compact form used by the Run writer (UTF-8, ``ensure_ascii``
    false, comma/colon separators).
    """

    if not isinstance(text, str):
        raise SmaSanitizerUnsupportedResidueError(
            f"expected JSON text at {path or '<root>'}"
        )
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        raise SmaSanitizerUnsupportedResidueError(
            f"invalid JSON at {path or '<root>'}"
        ) from exc
    cleaned, stats = clean_decoded_sma(parsed, path=path, strict_values=strict_values)
    if not stats.changed:
        return text, stats
    return (
        json.dumps(
            cleaned,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ),
        stats,
    )


def _is_unapproved_sma_key(key: object) -> bool:
    normalized = _normalize_key(key)
    if normalized in SMA_METHOD_IDENTITY_KEYS:
        return False
    if is_computed_sma_key(key):
        return False
    return normalized.startswith("sma") or "sma105" in normalized


def _iter_unapproved_sma_members(
    value: Any,
    *,
    path: str = "",
) -> Iterator[str]:
    """Yield calculated-looking near-alias members that are not approved."""

    if isinstance(value, Mapping):
        for key, item in value.items():
            child_path = f"{path}.{key}" if path else str(key)
            if (
                not is_computed_sma_key(key)
                and _is_unapproved_sma_key(key)
                and (
                    item is None
                    or _is_number(item)
                    or _is_numeric_string(item)
                )
            ):
                yield child_path
            else:
                yield from _iter_unapproved_sma_members(item, path=child_path)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _iter_unapproved_sma_members(
                item, path=f"{path}[{index}]"
            )


def iter_computed_sma_members(
    value: Any,
    *,
    path: str = "",
) -> Iterator[str]:
    """Yield bounded dotted paths of numeric/null computed-SMA members.

    Bare period parameters stored in the indicator method registry are
    metadata and are not yielded.
    """

    def walk(node: Any, node_path: str) -> Iterator[str]:
        if isinstance(node, Mapping):
            for key, item in node.items():
                child_path = f"{node_path}.{key}" if node_path else str(key)
                if is_computed_sma_member(key, item, path=node_path):
                    yield child_path
                elif _is_ambiguous_unknown_sma_member(key, item):
                    # Ambiguity fails closed at every boundary: an
                    # unrecognized near-alias carrying a calculated-looking
                    # scalar is reported just like a known residue.
                    yield child_path
                else:
                    yield from walk(item, child_path)
        elif isinstance(node, list):
            for index, item in enumerate(node):
                yield from walk(item, f"{node_path}[{index}]")

    for index, member_path in enumerate(walk(value, path)):
        if index >= _MAX_FINDINGS:
            return
        yield member_path


# ---------------------------------------------------------------------------
# small deterministic helpers
# ---------------------------------------------------------------------------


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path, chunk_size: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _read_json(path: Path, *, label: str) -> dict[str, Any]:
    if not path.is_file():
        raise SmaSanitizerConflictError(f"{label} is missing: {path}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SmaSanitizerConflictError(f"{label} is unreadable: {path}") from exc
    if not isinstance(value, Mapping):
        raise SmaSanitizerConflictError(f"{label} is not a JSON object: {path}")
    return dict(value)


def _json_safe(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(
        f".{path.name}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    )
    try:
        temporary.write_text(
            json.dumps(
                _json_safe(payload),
                indent=2,
                ensure_ascii=False,
                allow_nan=False,
            )
            + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _connect_readonly(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise SmaSanitizerConflictError(f"SQLite archive is missing: {path}")
    uri = path.resolve().as_uri() + "?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=30.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
    except sqlite3.Error as exc:  # pragma: no cover - OS/URI failure path
        raise SmaSanitizerConflictError(
            f"cannot open SQLite archive read-only: {path}"
        ) from exc
    return connection


def _connect_rw(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path, timeout=30.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA journal_mode=DELETE")
    return connection


def _quote_identifier(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _table_names(connection: sqlite3.Connection) -> list[str]:
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [str(row[0]) for row in rows]


def _table_columns(connection: sqlite3.Connection, table: str) -> list[str]:
    rows = connection.execute(
        f"PRAGMA table_info({_quote_identifier(table)})"
    ).fetchall()
    return [str(row[1]) for row in rows]


def _primary_key_columns(
    connection: sqlite3.Connection, table: str
) -> list[str]:
    rows = connection.execute(
        f"PRAGMA table_info({_quote_identifier(table)})"
    ).fetchall()
    ordered = sorted(
        ((int(row[5]), str(row[1])) for row in rows if int(row[5]) > 0),
        key=lambda item: item[0],
    )
    return [name for _position, name in ordered]


def _json_columns(
    connection: sqlite3.Connection,
) -> list[tuple[str, str]]:
    columns: list[tuple[str, str]] = []
    for table in _table_names(connection):
        for column in _table_columns(connection, table):
            if column.lower().endswith(_JSON_COLUMN_SUFFIX):
                columns.append((table, column))
    return columns


def _table_count(connection: sqlite3.Connection, table: str) -> int | None:
    if table not in set(_table_names(connection)):
        return None
    return int(
        connection.execute(
            f"SELECT COUNT(*) FROM {_quote_identifier(table)}"
        ).fetchone()[0]
    )


_COUNT_TABLES = (
    "assets",
    "cases",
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
)


def _table_counts(connection: sqlite3.Connection) -> dict[str, int]:
    counts: dict[str, int] = {}
    for table in _COUNT_TABLES:
        count = _table_count(connection, table)
        if count is not None:
            counts[table] = count
    return counts


def _integrity(connection: sqlite3.Connection) -> dict[str, Any]:
    integrity = [
        str(row[0]) for row in connection.execute("PRAGMA integrity_check")
    ]
    foreign_keys = len(
        connection.execute("PRAGMA foreign_key_check").fetchall()
    )
    views = [
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='view' ORDER BY name"
        )
    ]
    user_version = int(
        connection.execute("PRAGMA user_version").fetchone()[0]
    )
    return {
        "integrity_check": integrity,
        "foreign_key_violations": foreign_keys,
        "views": views,
        "user_version": user_version,
    }


def _csv_row_count(path: Path) -> int:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        try:
            next(reader)
        except StopIteration:
            return 0
        return sum(1 for _ in reader)


def _looks_like_sma_json(raw: str) -> bool:
    return bool(_SMA_RAW_HINT.search(raw))


def _check(
    check_id: str,
    passed: bool,
    expected: Any,
    actual: Any,
    evidence: str,
) -> dict[str, Any]:
    return {
        "check_id": check_id,
        "status": "pass" if passed else "fail",
        "expected": _json_safe(expected),
        "actual": _json_safe(actual),
        "evidence": evidence[:_MAX_EVIDENCE_CHARS],
    }


def _failed_checks(checks: Sequence[Mapping[str, Any]]) -> list[str]:
    return [
        str(item.get("check_id"))
        for item in checks
        if str(item.get("status", "")).lower() in _FAIL_STATUSES
    ]


# ---------------------------------------------------------------------------
# JSON residue scanning and decision sanitization
# ---------------------------------------------------------------------------


@dataclass
class _JsonScan:
    residue_count: int = 0
    findings: list[str] = field(default_factory=list)
    scanned_tables: set[str] = field(default_factory=set)
    scanned_columns: set[str] = field(default_factory=set)

    def add_finding(self, message: str) -> None:
        if len(self.findings) < _MAX_FINDINGS:
            self.findings.append(message[:_MAX_EVIDENCE_CHARS])


def _scan_json_columns(
    connection: sqlite3.Connection,
    *,
    decisions_expected: bool,
) -> _JsonScan:
    """Scan every ``*_json`` text column recursively.

    ``decisions_expected`` is true during the pre-clean scan, when computed
    members in ``decisions.details_json`` are the approved residue to remove.
    Any computed member in another column, or any unhandled SMA-like value in
    a decision, is reported as unsupported.
    """

    scan = _JsonScan()
    for table, column in _json_columns(connection):
        scan.scanned_tables.add(table)
        scan.scanned_columns.add(f"{table}.{column}")
        is_decision_details = table == "decisions" and column == "details_json"
        strict = is_decision_details
        cursor = connection.execute(
            f"SELECT {_quote_identifier(column)} FROM {_quote_identifier(table)} "
            f"WHERE {_quote_identifier(column)} IS NOT NULL"
        )
        for row in cursor:
            raw = row[0]
            if not isinstance(raw, str) or not raw.strip():
                continue
            try:
                parsed = json.loads(raw)
            except ValueError:
                if is_decision_details or _looks_like_sma_json(raw):
                    scan.residue_count += 1
                    scan.add_finding(
                        f"{table}.{column}: invalid JSON containing SMA-like text"
                    )
                continue
            try:
                _cleaned, stats = clean_decoded_sma(
                    parsed,
                    path=f"{table}.{column}",
                    strict_values=strict,
                )
            except SmaSanitizerUnsupportedResidueError as exc:
                scan.residue_count += 1
                scan.add_finding(str(exc))
                continue
            unapproved: list[str] = []
            for member_path in _iter_unapproved_sma_members(
                parsed, path=f"{table}.{column}"
            ):
                unapproved.append(member_path)
                if len(unapproved) >= _MAX_FINDINGS:
                    break
            if not stats.changed and not unapproved:
                continue
            if is_decision_details and decisions_expected and not unapproved:
                continue
            paths = list(
                iter_computed_sma_members(
                    parsed, path=f"{table}.{column}"
                )
            )
            paths.extend(unapproved)
            scan.residue_count += stats.removed_total + len(unapproved)
            scan.add_finding(
                f"{table}.{column}: computed SMA in unapproved location "
                f"({stats.removed_total + len(unapproved)} member(s); "
                f"{', '.join(paths[:3])})"
            )
    return scan


def _clean_decisions(
    connection: sqlite3.Connection,
) -> tuple[SmaCleanStats, int]:
    updates: list[tuple[str, int, int]] = []
    stats = SmaCleanStats()
    rows = connection.execute(
        "SELECT case_pk, decision_id, details_json FROM decisions "
        "ORDER BY case_pk, decision_id"
    ).fetchall()
    for case_pk, decision_id, raw in rows:
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise SmaSanitizerUnsupportedResidueError(
                f"decisions.details_json is not valid JSON for "
                f"case_pk={case_pk}, decision_id={decision_id}"
            ) from exc
        cleaned, row_stats = clean_decoded_sma(
            parsed,
            path=f"decisions[{case_pk},{decision_id}].details_json",
            strict_values=True,
        )
        if not row_stats.changed:
            continue
        text = json.dumps(
            cleaned,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        updates.append((text, int(case_pk), int(decision_id)))
        stats = stats + row_stats
    if not updates:
        return stats, 0
    connection.execute("BEGIN IMMEDIATE")
    try:
        connection.executemany(
            "UPDATE decisions SET details_json=? "
            "WHERE case_pk=? AND decision_id=?",
            updates,
        )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    return stats, len(updates)


# ---------------------------------------------------------------------------
# database comparison / metadata evidence
# ---------------------------------------------------------------------------


@dataclass
class _DatabaseDelta:
    rows_compared: int = 0
    mismatches: int = 0
    samples: list[str] = field(default_factory=list)
    tables_compared: list[str] = field(default_factory=list)
    truncated: bool = False


def _canonical_row(
    table: str,
    columns: Sequence[str],
    row: sqlite3.Row | Sequence[Any],
) -> str:
    record = {column: row[index] for index, column in enumerate(columns)}
    if table == "decisions" and "details_json" in record:
        raw = record["details_json"]
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
                cleaned, _stats = clean_decoded_sma(
                    parsed,
                    path="decisions.details_json",
                    strict_values=False,
                )
                record["details_json"] = cleaned
            except ValueError:
                pass
    return json.dumps(
        record,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=_json_default,
    )


def _json_default(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    return repr(value)


def _order_clause(
    connection: sqlite3.Connection, table: str, columns: Sequence[str]
) -> str:
    primary = _primary_key_columns(connection, table)
    ordered = primary or list(columns)
    return ", ".join(_quote_identifier(name) for name in ordered)


def _compare_databases(
    source_path: Path,
    candidate_path: Path,
    *,
    max_samples: int = 5,
) -> _DatabaseDelta:
    """Structural row comparison except the approved decisions.details_json delta."""

    source = _connect_readonly(source_path)
    candidate = _connect_readonly(candidate_path)
    delta = _DatabaseDelta()
    try:
        source_tables = _table_names(source)
        candidate_tables = _table_names(candidate)
        if source_tables != candidate_tables:
            delta.mismatches += 1
            delta.samples.append("table set differs")
            return delta
        for table in source_tables:
            delta.tables_compared.append(table)
            source_columns = _table_columns(source, table)
            candidate_columns = _table_columns(candidate, table)
            if source_columns != candidate_columns:
                delta.mismatches += 1
                delta.samples.append(f"{table}: column set differs")
                if len(delta.samples) >= max_samples:
                    delta.truncated = True
                    return delta
                continue
            order = _order_clause(source, table, source_columns)
            select = ", ".join(
                _quote_identifier(column) for column in source_columns
            )
            source_rows = source.execute(
                f"SELECT {select} FROM {_quote_identifier(table)} ORDER BY {order}"
            )
            candidate_rows = candidate.execute(
                f"SELECT {select} FROM {_quote_identifier(table)} ORDER BY {order}"
            )
            while True:
                left = source_rows.fetchone()
                right = candidate_rows.fetchone()
                if left is None and right is None:
                    break
                delta.rows_compared += 1
                if left is None or right is None:
                    delta.mismatches += 1
                    delta.samples.append(f"{table}: row count differs")
                elif _canonical_row(table, source_columns, left) != _canonical_row(
                    table, source_columns, right
                ):
                    delta.mismatches += 1
                    delta.samples.append(f"{table}: row value differs")
                if delta.mismatches >= max_samples:
                    delta.truncated = True
                    return delta
    finally:
        source.close()
        candidate.close()
    return delta


def _indicator_evidence(
    connection: sqlite3.Connection,
) -> tuple[int, int, str]:
    rows = connection.execute(
        "SELECT series_pk, fingerprint, asset_pk, indicator_name, "
        "parameters_json, input_hash, warmup_start, calculation_start, "
        "calculation_end, algorithm_version "
        "FROM indicator_series ORDER BY series_pk"
    ).fetchall()
    payload = [
        [row[index] for index in range(len(row))] for row in rows
    ]
    digest = _sha256_bytes(
        json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=_json_default,
        ).encode("utf-8")
    )
    links = int(
        connection.execute(
            "SELECT COUNT(*) FROM case_indicator_series"
        ).fetchone()[0]
    )
    return len(rows), links, digest


# ---------------------------------------------------------------------------
# source evidence / destination selection
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _SourceEvidence:
    root: Path
    database_path: Path
    database_sha256: str
    database_bytes: int
    staging_path: Path
    staging_sha256: str
    staging: Mapping[str, Any]
    manifest_path: Path
    manifest_sha256: str
    manifest: Mapping[str, Any]
    verification_path: Path
    verification_sha256: str
    verification: Mapping[str, Any]
    run_id: str
    run_key: str
    fingerprint: str
    research_hashes: Mapping[str, str]
    research_files: tuple[str, ...]


def _load_source_evidence(source_staging: str | os.PathLike[str]) -> _SourceEvidence:
    root = Path(source_staging).expanduser().resolve()
    if not root.is_dir():
        raise SmaSanitizerConflictError(
            f"source staging directory is missing: {root}"
        )
    staging_path = root / "staging.json"
    staging = _read_json(staging_path, label="source staging marker")
    if bool(staging.get("sanitized")):
        raise SmaSanitizerConflictError(
            "source staging is already a sanitized candidate"
        )
    if staging.get("published") or staging.get("official"):
        raise SmaSanitizerConflictError(
            "source staging is published/official; sanitizer only handles withheld staging"
        )
    if str(staging.get("status")) != "staged":
        raise SmaSanitizerConflictError(
            "source staging status must be 'staged'; found "
            f"{staging.get('status')!r}"
        )
    run_id = str(staging.get("run_id") or "")
    if not RUN_ID_PATTERN.match(run_id):
        raise SmaSanitizerConflictError(
            f"source staging has an invalid run_id: {run_id!r}"
        )
    database_path = root / "research.sqlite"
    if not database_path.is_file():
        raise SmaSanitizerConflictError(
            f"source database is missing: {database_path}"
        )
    database_sha256 = _sha256_file(database_path)
    database_bytes = database_path.stat().st_size
    manifest_path = root / "research" / "manifest.json"
    verification_path = root / "research" / "verification.json"
    manifest = _read_json(manifest_path, label="source manifest")
    for label, container in (
        ("staging marker", staging),
        ("source manifest", manifest),
    ):
        recorded = container.get("database") if isinstance(container, Mapping) else None
        if not isinstance(recorded, Mapping) or not recorded.get("sha256"):
            raise SmaSanitizerConflictError(
                f"{label} does not record the source database hash"
            )
        if str(recorded["sha256"]) != database_sha256:
            raise SmaSanitizerConflictError(
                f"{label} database hash does not match research.sqlite"
            )
        if recorded.get("bytes") is not None and int(recorded["bytes"]) != database_bytes:
            raise SmaSanitizerConflictError(
                f"{label} database byte size does not match research.sqlite"
            )
    verification = _read_json(verification_path, label="source verification")
    manifest_sha256 = _sha256_file(manifest_path)
    verification_sha256 = _sha256_file(verification_path)
    if str(verification.get("status", "")).lower() not in _PASS_STATUSES:
        raise SmaSanitizerConflictError(
            "source verification is not passing"
        )
    if verification.get("failed"):
        raise SmaSanitizerConflictError(
            "source verification reports failed checks"
        )
    if manifest.get("published") or manifest.get("official"):
        raise SmaSanitizerConflictError(
            "source manifest is published/official; sanitizer only handles withheld candidates"
        )
    if "status" in manifest and str(manifest.get("status")) != "staged":
        raise SmaSanitizerConflictError(
            "source manifest status must be 'staged'; found "
            f"{manifest.get('status')!r}"
        )
    if bool(manifest.get("archived")):
        raise SmaSanitizerConflictError(
            "source manifest is archived; sanitizer only handles staging"
        )
    recorded_manifest = manifest.get("verification")
    if isinstance(recorded_manifest, Mapping) and recorded_manifest.get("sha256"):
        if str(recorded_manifest["sha256"]) != verification_sha256:
            raise SmaSanitizerConflictError(
                "source manifest verification hash does not match verification.json"
            )
    for label, entry, actual_sha in (
        ("manifest", staging.get("manifest"), manifest_sha256),
        ("verification", staging.get("verification"), verification_sha256),
    ):
        if isinstance(entry, Mapping) and entry.get("sha256"):
            if str(entry["sha256"]) != actual_sha:
                raise SmaSanitizerConflictError(
                    f"source staging {label} hash does not match its file"
                )
    for field_name in ("run_id", "run_key"):
        manifest_value = manifest.get(field_name)
        staging_value = staging.get(field_name)
        if manifest_value and staging_value and str(manifest_value) != str(staging_value):
            raise SmaSanitizerConflictError(
                f"source staging/manifest {field_name} mismatch"
            )
    research_dir = root / "research"
    research_hashes: dict[str, str] = {}
    if research_dir.is_dir():
        for path in sorted(research_dir.iterdir()):
            if path.is_file():
                research_hashes[path.name] = _sha256_file(path)
    return _SourceEvidence(
        root=root,
        database_path=database_path,
        database_sha256=database_sha256,
        database_bytes=database_bytes,
        staging_path=staging_path,
        staging_sha256=_sha256_file(staging_path),
        staging=staging,
        manifest_path=manifest_path,
        manifest_sha256=manifest_sha256,
        manifest=manifest,
        verification_path=verification_path,
        verification_sha256=verification_sha256,
        verification=verification,
        run_id=run_id,
        run_key=str(staging.get("run_key") or manifest.get("run_key") or ""),
        fingerprint=str(staging.get("fingerprint") or manifest.get("fingerprint") or ""),
        research_hashes=research_hashes,
        research_files=tuple(sorted(research_hashes)),
    )


def _default_output_path(source: _SourceEvidence) -> Path:
    return source.root.parent / f".{source.run_id}.native-sanitized-staging"


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _select_output_path(
    source: _SourceEvidence,
    output_staging: str | os.PathLike[str] | None,
) -> Path:
    destination = (
        Path(output_staging).expanduser()
        if output_staging is not None
        else _default_output_path(source)
    )
    destination = destination.resolve()
    if destination == source.root or _is_within(destination, source.root):
        raise SmaSanitizerConflictError(
            "output staging must not be the source or inside it"
        )
    if _is_within(source.root, destination):
        raise SmaSanitizerConflictError(
            "output staging must not contain the source"
        )
    parent = destination.parent
    if not parent.is_dir():
        raise SmaSanitizerConflictError(
            f"output staging parent is missing: {parent}"
        )
    return destination


def _allocate_temporary_directory(destination: Path) -> Path:
    for _attempt in range(32):
        temporary = destination.parent / (
            f".{destination.name}.partial-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        )
        try:
            temporary.mkdir(mode=0o700, exist_ok=False)
            return temporary
        except FileExistsError:
            continue
    raise SmaSanitizerConflictError(
        f"cannot allocate a private working directory beside {destination}"
    )


# ---------------------------------------------------------------------------
# existing-candidate evidence / idempotency
# ---------------------------------------------------------------------------


def _artifact_map(manifest: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    result: dict[str, Mapping[str, Any]] = {}
    for item in manifest.get("artifacts") or []:
        if isinstance(item, Mapping) and item.get("path"):
            result[str(item["path"]).replace("\\", "/")] = item
    return result


def _validate_existing_candidate(
    source: _SourceEvidence,
    destination: Path,
) -> SmaSanitizationResult:
    marker_path = destination / "staging.json"
    marker = _read_json(marker_path, label="candidate staging marker")
    if not bool(marker.get("sanitized")):
        raise SmaSanitizerConflictError(
            f"output path already exists without sanitization evidence: {destination}"
        )
    sanitization = marker.get("sanitization")
    if not isinstance(sanitization, Mapping):
        raise SmaSanitizerConflictError(
            f"output marker has no sanitization evidence: {destination}"
        )
    if str(sanitization.get("status")) != "verified":
        raise SmaSanitizerConflictError(
            f"output marker is not verified sanitized: {destination}"
        )
    if str(sanitization.get("source_database_sha256")) != source.database_sha256:
        raise SmaSanitizerConflictError(
            "existing output was sanitized from different source database evidence"
        )
    if str(sanitization.get("source_staging_sha256")) != source.staging_sha256:
        raise SmaSanitizerConflictError(
            "existing output was sanitized from a different source staging marker"
        )
    if str(sanitization.get("source_manifest_sha256")) != source.manifest_sha256:
        raise SmaSanitizerConflictError(
            "existing output was sanitized from a different source manifest"
        )
    recorded_research = sanitization.get("source_research_sha256")
    if isinstance(recorded_research, Mapping):
        if {
            str(name): str(digest)
            for name, digest in recorded_research.items()
        } != dict(source.research_hashes):
            raise SmaSanitizerConflictError(
                "existing output was sanitized from different source research files"
            )
    recorded_source = Path(str(sanitization.get("source_staging") or ""))
    if recorded_source.resolve() != source.root:
        raise SmaSanitizerConflictError(
            "existing output records a different source staging directory"
        )
    database_path = destination / "research.sqlite"
    if not database_path.is_file():
        raise SmaSanitizerConflictError(
            f"existing output is missing research.sqlite: {destination}"
        )
    clean_sha = _sha256_file(database_path)
    if clean_sha != str(sanitization.get("clean_database_sha256")):
        raise SmaSanitizerConflictError(
            "existing output database hash no longer matches its evidence"
        )
    database_entry = marker.get("database")
    if isinstance(database_entry, Mapping) and database_entry.get("sha256"):
        if str(database_entry["sha256"]) != clean_sha:
            raise SmaSanitizerConflictError(
                "existing output staging marker database hash mismatch"
            )
    manifest_path = destination / "research" / "manifest.json"
    verification_path = destination / "research" / "verification.json"
    manifest = _read_json(manifest_path, label="candidate manifest")
    verification = _read_json(verification_path, label="candidate verification")
    manifest_sha = _sha256_file(manifest_path)
    verification_sha = _sha256_file(verification_path)
    manifest_entry = marker.get("manifest")
    if isinstance(manifest_entry, Mapping) and manifest_entry.get("sha256"):
        if str(manifest_entry["sha256"]) != manifest_sha:
            raise SmaSanitizerConflictError(
                "existing output manifest hash mismatch"
            )
    verification_entry = marker.get("verification")
    if isinstance(verification_entry, Mapping) and verification_entry.get("sha256"):
        if str(verification_entry["sha256"]) != verification_sha:
            raise SmaSanitizerConflictError(
                "existing output verification hash mismatch"
            )
    if str(verification.get("status", "")).lower() not in _PASS_STATUSES:
        raise SmaSanitizerConflictError(
            "existing output verification is not passing"
        )
    manifest_db = manifest.get("database")
    if isinstance(manifest_db, Mapping) and manifest_db.get("sha256"):
        if str(manifest_db["sha256"]) != clean_sha:
            raise SmaSanitizerConflictError(
                "existing output manifest database hash mismatch"
            )
    artifacts = _artifact_map(manifest)
    for name in PUBLISHED_CSVS:
        path = destination / "research" / name
        entry = artifacts.get(f"research/{name}")
        if not path.is_file() or not isinstance(entry, Mapping):
            raise SmaSanitizerConflictError(
                f"existing output is missing research artifact: {name}"
            )
        if str(entry.get("sha256")) != _sha256_file(path):
            raise SmaSanitizerConflictError(
                f"existing output artifact hash mismatch: {name}"
            )
    connection = _connect_readonly(database_path)
    try:
        scan = _scan_json_columns(connection, decisions_expected=False)
        if scan.residue_count:
            raise SmaSanitizerConflictError(
                "existing output database still contains SMA residue"
            )
        counts = _table_counts(connection)
        indicator_rows, links, _indicator_sha = _indicator_evidence(connection)
        integrity = _integrity(connection)
    finally:
        connection.close()
    if integrity["integrity_check"] != ["ok"]:
        raise SmaSanitizerConflictError("existing output integrity check failed")
    if integrity["foreign_key_violations"]:
        raise SmaSanitizerConflictError(
            "existing output has foreign-key violations"
        )
    if int(sanitization.get("indicator_series_rows", -1)) != indicator_rows:
        raise SmaSanitizerConflictError(
            "existing output indicator metadata count changed"
        )
    if int(sanitization.get("decision_rows", -1)) != counts.get("decisions", -1):
        raise SmaSanitizerConflictError(
            "existing output decision row count changed"
        )
    return SmaSanitizationResult(
        status="verified_sanitized",
        source_staging_dir=str(source.root),
        output_staging_dir=str(destination),
        source_database_sha256=source.database_sha256,
        clean_database_sha256=clean_sha,
        source_database_bytes=source.database_bytes,
        clean_database_bytes=database_path.stat().st_size,
        removed_numeric_count=int(sanitization.get("removed_numeric_count", 0)),
        removed_null_count=int(sanitization.get("removed_null_count", 0)),
        removed_total_count=int(sanitization.get("removed_total_count", 0)),
        affected_decision_rows=int(
            sanitization.get("affected_decision_rows", 0)
        ),
        scanned_tables=tuple(str(item) for item in sanitization.get("scanned_tables", ())),
        scanned_json_columns=tuple(
            str(item) for item in sanitization.get("scanned_json_columns", ())
        ),
        residue_count=int(sanitization.get("residue_count", 0)),
        database_delta_rows_compared=int(
            sanitization.get("database_delta_rows_compared", 0)
        ),
        database_delta_mismatches=int(
            sanitization.get("database_delta_mismatches", 0)
        ),
        indicator_series_rows=indicator_rows,
        case_indicator_links=links,
        case_rows=int(sanitization.get("case_rows", counts.get("cases", 0))),
        decision_rows=counts.get("decisions", 0),
        artifacts={
            "research.sqlite": {
                "path": "research.sqlite",
                "sha256": clean_sha,
                "bytes": database_path.stat().st_size,
            },
            **{
                name: {
                    "path": f"research/{name}",
                    "sha256": _sha256_file(destination / "research" / name),
                    "bytes": (destination / "research" / name).stat().st_size,
                }
                for name in PUBLISHED_CSVS
            },
            "manifest.json": {
                "path": "research/manifest.json",
                "sha256": manifest_sha,
                "bytes": manifest_path.stat().st_size,
            },
            "verification.json": {
                "path": "research/verification.json",
                "sha256": verification_sha,
                "bytes": verification_path.stat().st_size,
            },
            "staging.json": {
                "path": "staging.json",
                "sha256": _sha256_file(marker_path),
                "bytes": marker_path.stat().st_size,
            },
        },
        manifest_sha256=manifest_sha,
        verification_sha256=verification_sha,
        staging_marker_sha256=_sha256_file(marker_path),
        reused_existing=True,
        generated_at_utc=str(
            sanitization.get("generated_at_utc") or _utc_now()
        ),
    )


# ---------------------------------------------------------------------------
# research outputs
# ---------------------------------------------------------------------------


def _source_artifact_entries(
    source: _SourceEvidence,
) -> dict[str, Mapping[str, Any]]:
    entries: dict[str, Mapping[str, Any]] = {}
    for item in source.manifest.get("artifacts") or []:
        if not isinstance(item, Mapping):
            continue
        normalised = str(item.get("path") or "").replace("\\", "/")
        name = normalised.rsplit("/", 1)[-1]
        if name in PUBLISHED_CSVS:
            entries[name] = item
    return entries


def _prepare_research_outputs(
    source: _SourceEvidence,
    research_dir: Path,
    database_path: Path,
) -> dict[str, dict[str, Any]]:
    research_dir.mkdir(parents=True, exist_ok=True)
    source_dir = source.root / "research"
    recorded = _source_artifact_entries(source)
    source_files = {name: source_dir / name for name in PUBLISHED_CSVS}
    have_all = all(path.is_file() for path in source_files.values())
    if have_all:
        for name, path in source_files.items():
            expected = recorded.get(name)
            if isinstance(expected, Mapping) and expected.get("sha256"):
                if str(expected["sha256"]) != _sha256_file(path):
                    raise SmaSanitizerConflictError(
                        f"source research artifact hash mismatch: {name}"
                    )
        artifacts: dict[str, dict[str, Any]] = {}
        for name, source_path in source_files.items():
            destination = research_dir / name
            shutil.copyfile(source_path, destination)
            if _sha256_file(destination) != _sha256_file(source_path):
                raise SmaSanitizerError(
                    f"copied research artifact differs from source: {name}"
                )
            entry = recorded.get(name) or {}
            rows = entry.get("rows")
            if rows is None:
                rows = _csv_row_count(destination)
            artifacts[name] = {
                "path": f"research/{name}",
                "kind": str(entry.get("kind") or _ARTIFACT_KINDS[name]),
                "rows": int(rows),
                "bytes": destination.stat().st_size,
                "sha256": _sha256_file(destination),
            }
        return artifacts

    # Deterministic export from the copied database, no strategy execution.
    try:
        from .native_export import export_native_research
    except Exception as exc:  # pragma: no cover - import environment failure
        raise SmaSanitizerError(
            "research outputs are missing and the deterministic exporter "
            "is unavailable"
        ) from exc
    try:
        result = export_native_research(
            database_path,
            research_dir,
            include_diagnostics=False,
            include_periods=True,
        )
    except Exception as exc:
        raise SmaSanitizerError(
            "deterministic research export failed"
        ) from exc
    produced = {
        path.name
        for path in research_dir.iterdir()
        if path.is_file()
    }
    expected_set = set(PUBLISHED_CSVS)
    for name in PUBLISHED_CSVS:
        if name not in produced:
            raise SmaSanitizerError(
                f"deterministic research export did not produce {name}"
            )
    for extra in sorted(produced - expected_set):
        # Keep the candidate to exactly the seven approved outputs.
        path = research_dir / extra
        if path.is_file():
            path.unlink()
    artifacts = {}
    entry_map = {
        str(item.get("path")): item
        for item in result.get("artifacts", {}).values()
        if isinstance(item, Mapping)
    }
    for name in PUBLISHED_CSVS:
        path = research_dir / name
        entry = entry_map.get(name) or {}
        artifacts[name] = {
            "path": f"research/{name}",
            "kind": _ARTIFACT_KINDS[name],
            "rows": int(entry.get("rows", _csv_row_count(path))),
            "bytes": path.stat().st_size,
            "sha256": _sha256_file(path),
        }
    return artifacts


# ---------------------------------------------------------------------------
# document construction
# ---------------------------------------------------------------------------


def _sanitization_block(
    *,
    source: _SourceEvidence,
    clean_sha: str,
    clean_bytes: int,
    stats: SmaCleanStats,
    affected_rows: int,
    scan: _JsonScan,
    delta: _DatabaseDelta,
    indicator_rows: int,
    links: int,
    counts: Mapping[str, int],
    generated_at: str,
) -> dict[str, Any]:
    return {
        "status": "verified",
        "sanitizer": SMA_SANITIZER_BUILDER,
        "sanitizer_version": SANITIZER_VERSION,
        "strategy_executed": False,
        "source_staging": str(source.root),
        "source_database_sha256": source.database_sha256,
        "source_database_bytes": source.database_bytes,
        "source_staging_sha256": source.staging_sha256,
        "source_manifest_sha256": source.manifest_sha256,
        "source_verification_sha256": source.verification_sha256,
        "source_research_sha256": dict(source.research_hashes),
        "clean_database_sha256": clean_sha,
        "clean_database_bytes": clean_bytes,
        "removed_numeric_count": stats.removed_numeric,
        "removed_null_count": stats.removed_null,
        "removed_total_count": stats.removed_total,
        "affected_decision_rows": affected_rows,
        "residue_count": scan.residue_count,
        "scanned_tables": sorted(scan.scanned_tables),
        "scanned_json_columns": sorted(scan.scanned_columns),
        "database_delta_rows_compared": delta.rows_compared,
        "database_delta_mismatches": delta.mismatches,
        "indicator_series_rows": indicator_rows,
        "case_indicator_links": links,
        "case_rows": int(counts.get("cases", 0)),
        "decision_rows": int(counts.get("decisions", 0)),
        "catalog_registration": "not_performed",
        "source_modified": False,
        "generated_at_utc": generated_at,
    }


def _build_checks(
    *,
    source: _SourceEvidence,
    clean_sha: str,
    clean_bytes: int,
    stats: SmaCleanStats,
    affected_rows: int,
    scan: _JsonScan,
    delta: _DatabaseDelta,
    integrity: Mapping[str, Any],
    indicator_rows: int,
    indicator_links: int,
    indicator_sha: str,
    source_indicator: tuple[int, int, str],
    counts: Mapping[str, int],
    source_counts: Mapping[str, int],
    artifacts: Mapping[str, Mapping[str, Any]],
    source_research_hashes: Mapping[str, str],
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    checks.append(
        _check(
            "sanitize:source_database_hash",
            source.database_sha256 == _sha256_file(source.database_path),
            source.database_sha256,
            _sha256_file(source.database_path),
            "The source database still matches its staged hash.",
        )
    )
    checks.append(
        _check(
            "sanitize:database_copy",
            clean_sha != source.database_sha256 and clean_bytes > 0,
            {
                "source_sha256": source.database_sha256,
                "distinct_copy": True,
            },
            {"clean_sha256": clean_sha, "clean_bytes": clean_bytes},
            "A fresh SQLite copy was sanitized; the source was not modified.",
        )
    )
    checks.append(
        _check(
            "sanitize:decision_members_removed",
            stats.removed_total > 0 and affected_rows > 0,
            {
                "removed_numeric": ">=1",
                "removed_null": ">=0",
                "affected_rows": ">=1",
            },
            {
                "removed_numeric": stats.removed_numeric,
                "removed_null": stats.removed_null,
                "removed_total": stats.removed_total,
                "affected_rows": affected_rows,
            },
            "Only approved computed-SMA members were removed from decisions.details_json.",
        )
    )
    checks.append(
        _check(
            "sanitize:json_residue_scan",
            scan.residue_count == 0,
            0,
            {
                "residue_count": scan.residue_count,
                "findings": scan.findings[: _MAX_FINDINGS],
            },
            "A recursive scan of every *_json column found no computed SMA residue.",
        )
    )
    checks.append(
        _check(
            "sanitize:database_delta",
            delta.mismatches == 0,
            {"mismatches": 0},
            {
                "rows_compared": delta.rows_compared,
                "mismatches": delta.mismatches,
                "samples": delta.samples,
            },
            "Every table row is identical except the approved decision JSON members.",
        )
    )
    checks.append(
        _check(
            "sanitize:indicator_metadata",
            (indicator_rows, indicator_links, indicator_sha) == source_indicator,
            {
                "indicator_rows": source_indicator[0],
                "links": source_indicator[1],
                "digest": source_indicator[2],
            },
            {
                "indicator_rows": indicator_rows,
                "links": indicator_links,
                "digest": indicator_sha,
            },
            "Indicator method metadata, fingerprints and links are preserved exactly.",
        )
    )
    checks.append(
        _check(
            "sanitize:core_counts",
            dict(counts) == dict(source_counts),
            dict(source_counts),
            dict(counts),
            "All canonical table row counts match the source except no row was added or removed.",
        )
    )
    checks.append(
        _check(
            "sanitize:integrity",
            integrity.get("integrity_check") == ["ok"]
            and int(integrity.get("foreign_key_violations", 0)) == 0,
            {"integrity_check": ["ok"], "foreign_key_violations": 0},
            {
                "integrity_check": integrity.get("integrity_check"),
                "foreign_key_violations": integrity.get("foreign_key_violations"),
            },
            "The sanitized database passes integrity and foreign-key checks.",
        )
    )
    checks.append(
        _check(
            "sanitize:no_views",
            not integrity.get("views"),
            [],
            integrity.get("views"),
            "No SQLite view is introduced.",
        )
    )
    source_has_all_research = all(
        name in source_research_hashes for name in PUBLISHED_CSVS
    )
    research_ok = set(artifacts) == set(PUBLISHED_CSVS) and (
        not source_has_all_research
        or all(
            str(artifacts[name].get("sha256"))
            == str(source_research_hashes[name])
            for name in PUBLISHED_CSVS
        )
    )
    checks.append(
        _check(
            "sanitize:research_outputs",
            research_ok,
            {
                "files": list(PUBLISHED_CSVS),
                "source_hashes_preserved": source_has_all_research,
            },
            {
                "files": sorted(artifacts),
                "hashes": {
                    name: artifacts[name].get("sha256")
                    for name in PUBLISHED_CSVS
                },
            },
            "The five research CSVs are the approved source outputs (or a deterministic export).",
        )
    )
    checks.append(
        _check(
            "sanitize:no_strategy_execution",
            True,
            {"strategy_executed": False},
            {"strategy_executed": False},
            "The sanitizer copies data and documents only; no Runtime or strategy path ran.",
        )
    )
    source_research_ok = all(
        _sha256_file(source.root / "research" / name) == digest
        for name, digest in source_research_hashes.items()
    )
    checks.append(
        _check(
            "sanitize:source_immutable",
            source.database_sha256 == _sha256_file(source.database_path)
            and source.staging_sha256 == _sha256_file(source.staging_path)
            and source_research_ok,
            "source staging files unchanged",
            {
                "database_sha256": source.database_sha256,
                "staging_sha256": source.staging_sha256,
                "research_files_unchanged": source_research_ok,
            },
            "The original staging marker, database and research files remain byte-identical.",
        )
    )
    return checks


def _build_verification_document(
    *,
    source: _SourceEvidence,
    checks: Sequence[Mapping[str, Any]],
    sanitization: Mapping[str, Any],
) -> dict[str, Any]:
    document = copy.deepcopy(dict(source.verification))
    legacy_checks = [
        dict(item)
        for item in (source.verification.get("checks") or [])
        if isinstance(item, Mapping)
    ]
    combined = [dict(item) for item in checks] + legacy_checks
    failed = _failed_checks(combined)
    if failed:
        raise SmaSanitizerError(
            "sanitization checks failed: " + ", ".join(failed[: _MAX_FINDINGS])
        )
    document.update(
        {
            "status": "pass",
            "failed": [],
            "message": None,
            "generated_at_utc": sanitization["generated_at_utc"],
            "sanitized": True,
            "verification_mode": "sanitized_existing_candidate_no_strategy_rerun",
            "source_verification_sha256": source.verification_sha256,
            "sanitization": dict(sanitization),
            "checks": combined,
        }
    )
    return document


def _build_manifest_document(
    *,
    source: _SourceEvidence,
    clean_sha: str,
    clean_bytes: int,
    counts: Mapping[str, int],
    artifacts: Mapping[str, Mapping[str, Any]],
    verification_sha: str,
    verification_bytes: int,
    checks: Sequence[Mapping[str, Any]],
    sanitization: Mapping[str, Any],
) -> dict[str, Any]:
    document = copy.deepcopy(dict(source.manifest))
    database = dict(document.get("database") or {})
    database.update(
        {
            "path": "research.sqlite",
            "sha256": clean_sha,
            "bytes": clean_bytes,
            "schema_version": RUN_SCHEMA_VERSION,
            "hash_recorded_external_to_database": True,
        }
    )
    document["database"] = database
    source_expected = {}
    source_counts = source.manifest.get("counts")
    if isinstance(source_counts, Mapping) and isinstance(
        source_counts.get("expected"), Mapping
    ):
        source_expected = dict(source_counts["expected"])
    preserved_counts = {
        str(key): value
        for key, value in (source_counts or {}).items()
        if key != "expected"
    } if isinstance(source_counts, Mapping) else {}
    document["counts"] = {
        **preserved_counts,
        **{key: int(value) for key, value in counts.items()},
        "expected": {
            key: int(value) for key, value in source_expected.items()
        },
    }
    artifact_list: list[dict[str, Any]] = [
        {
            "path": "research.sqlite",
            "kind": "run_database",
            "bytes": clean_bytes,
            "sha256": clean_sha,
        }
    ]
    for name in PUBLISHED_CSVS:
        entry = dict(artifacts[name])
        artifact_list.append(entry)
    artifact_list.append(
        {
            "path": "research/verification.json",
            "kind": "verification_document",
            "bytes": verification_bytes,
            "sha256": verification_sha,
        }
    )
    document["artifacts"] = artifact_list
    document["verification"] = {
        "path": "research/verification.json",
        "status": "pass",
        "sha256": verification_sha,
        "bytes": verification_bytes,
    }
    document["sanitized"] = True
    document["sanitized_at_utc"] = sanitization["generated_at_utc"]
    document["sanitization"] = dict(sanitization)
    document["checks"] = {
        "total": len(checks),
        "passed": sum(
            1
            for item in checks
            if str(item.get("status", "")).lower() in _PASS_STATUSES
        ),
        "failed": _failed_checks(checks),
    }
    limitations = [
        str(item) for item in (document.get("limitations") or [])
    ]
    note = (
        "Sanitized local staging candidate: only decisions.details_json "
        "computed SMA members were removed; no strategy was rerun."
    )
    if note not in limitations:
        limitations.append(note)
    note = "Source staging and database remain byte-identical and unmodified."
    if note not in limitations:
        limitations.append(note)
    document["limitations"] = limitations
    return document


def _build_staging_marker(
    *,
    source: _SourceEvidence,
    clean_sha: str,
    clean_bytes: int,
    manifest_sha: str,
    manifest_bytes: int,
    verification_sha: str,
    verification_bytes: int,
    counts: Mapping[str, int],
    sanitization: Mapping[str, Any],
) -> dict[str, Any]:
    marker = copy.deepcopy(dict(source.staging))
    existing_counts = marker.get("counts")
    merged_counts = (
        {str(key): value for key, value in existing_counts.items()}
        if isinstance(existing_counts, Mapping)
        else {}
    )
    merged_counts.update({key: int(value) for key, value in counts.items()})
    marker.update(
        {
            "status": "staged",
            "sanitized": True,
            "sanitized_at_utc": sanitization["generated_at_utc"],
            "verified_at_utc": sanitization["generated_at_utc"],
            "database": {
                "path": "research.sqlite",
                "sha256": clean_sha,
                "bytes": clean_bytes,
            },
            "manifest": {
                "path": "research/manifest.json",
                "sha256": manifest_sha,
                "bytes": manifest_bytes,
            },
            "verification": {
                "path": "research/verification.json",
                "sha256": verification_sha,
                "bytes": verification_bytes,
            },
            "counts": merged_counts,
            "sanitization": dict(sanitization),
        }
    )
    return marker


def _candidate_artifacts(
    *,
    clean_sha: str,
    clean_bytes: int,
    artifacts: Mapping[str, Mapping[str, Any]],
    manifest_sha: str,
    manifest_bytes: int,
    verification_sha: str,
    verification_bytes: int,
    marker_sha: str,
    marker_bytes: int,
) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {
        "research.sqlite": {
            "path": "research.sqlite",
            "bytes": clean_bytes,
            "sha256": clean_sha,
        }
    }
    for name in PUBLISHED_CSVS:
        result[name] = dict(artifacts[name])
    result["manifest.json"] = {
        "path": "research/manifest.json",
        "bytes": manifest_bytes,
        "sha256": manifest_sha,
    }
    result["verification.json"] = {
        "path": "research/verification.json",
        "bytes": verification_bytes,
        "sha256": verification_sha,
    }
    result["staging.json"] = {
        "path": "staging.json",
        "bytes": marker_bytes,
        "sha256": marker_sha,
    }
    return result


# ---------------------------------------------------------------------------
# orchestration
# ---------------------------------------------------------------------------


def _verify_written_candidate(
    *,
    temporary: Path,
    marker_sha: str,
    manifest_sha: str,
    verification_sha: str,
    artifacts: Mapping[str, Mapping[str, Any]],
) -> None:
    research_dir = temporary / "research"
    expected = set(PUBLISHED_CSVS) | set(PUBLISHED_DOCUMENTS)
    present = {path.name for path in research_dir.iterdir() if path.is_file()}
    if present != expected:
        raise SmaSanitizerError(
            "candidate research directory does not contain exactly the seven outputs"
        )
    if _sha256_file(temporary / "staging.json") != marker_sha:
        raise SmaSanitizerError("candidate staging marker hash changed unexpectedly")
    if _sha256_file(research_dir / "manifest.json") != manifest_sha:
        raise SmaSanitizerError("candidate manifest hash changed unexpectedly")
    if _sha256_file(research_dir / "verification.json") != verification_sha:
        raise SmaSanitizerError("candidate verification hash changed unexpectedly")
    for name, entry in artifacts.items():
        path = temporary / str(entry["path"]) if name != "staging.json" else temporary / "staging.json"
        if name == "manifest.json":
            path = research_dir / "manifest.json"
        elif name == "verification.json":
            path = research_dir / "verification.json"
        elif name in PUBLISHED_CSVS:
            path = research_dir / name
        if not path.is_file():
            raise SmaSanitizerError(f"candidate artifact is missing: {name}")
        if _sha256_file(path) != str(entry["sha256"]):
            raise SmaSanitizerError(f"candidate artifact hash mismatch: {name}")
    for name in PUBLISHED_CSVS:
        path = research_dir / name
        if _sha256_file(path) != str(artifacts[name]["sha256"]):
            raise SmaSanitizerError(f"candidate CSV hash mismatch: {name}")


def sanitize_sma_staging(
    source_staging: str | os.PathLike[str],
    output_staging: str | os.PathLike[str] | None = None,
    *,
    reuse_existing: bool = True,
) -> SmaSanitizationResult:
    """Create a fresh sanitized staging candidate from a staged Run.

    ``source_staging`` must point at an unsanitized ``status="staged"``
    candidate.  When ``output_staging`` exists, the call succeeds only if
    ``reuse_existing`` is true and every recorded sanitization hash and the
    source evidence still match; otherwise it raises
    :class:`SmaSanitizerConflictError` without writing anything.

    The source directory and database are read-only and hashed before and
    after.  A candidate is built in a private sibling directory and appears at
    ``output_staging`` only after all checks pass, via one atomic rename.
    """

    source = _load_source_evidence(source_staging)
    destination = _select_output_path(source, output_staging)
    if destination.exists():
        if not reuse_existing:
            raise SmaSanitizerConflictError(
                f"output staging already exists: {destination}"
            )
        if not destination.is_dir():
            raise SmaSanitizerConflictError(
                f"output staging exists and is not a directory: {destination}"
            )
        return _validate_existing_candidate(source, destination)

    temporary = _allocate_temporary_directory(destination)
    committed = False
    try:
        temporary_db = temporary / "research.sqlite"
        temporary_research = temporary / "research"

        # Copy through SQLite's backup API; the source connection is read-only.
        source_connection = _connect_readonly(source.database_path)
        try:
            if int(
                source_connection.execute("PRAGMA user_version").fetchone()[0]
            ) != RUN_SCHEMA_VERSION:
                raise SmaSanitizerConflictError(
                    "source database is not Run schema version "
                    f"{RUN_SCHEMA_VERSION}"
                )
            destination_connection = sqlite3.connect(temporary_db, timeout=30.0)
            try:
                source_connection.backup(destination_connection)
            finally:
                destination_connection.close()
        finally:
            source_connection.close()
        if temporary_db.stat().st_size <= 0:
            raise SmaSanitizerError("SQLite backup produced an empty database")

        clean_connection = _connect_rw(temporary_db)
        try:
            pre_scan = _scan_json_columns(
                clean_connection, decisions_expected=True
            )
            if pre_scan.residue_count:
                raise SmaSanitizerUnsupportedResidueError(
                    "computed SMA residue exists outside decisions.details_json: "
                    + "; ".join(pre_scan.findings[: _MAX_FINDINGS])
                )
            stats, affected_rows = _clean_decisions(clean_connection)
            if stats.removed_total == 0:
                raise SmaSanitizerNoResidueError(
                    "source decisions.details_json contains no approved "
                    "computed SMA members"
                )
            post_scan = _scan_json_columns(
                clean_connection, decisions_expected=False
            )
            if post_scan.residue_count:
                raise SmaSanitizerUnsupportedResidueError(
                    "computed SMA residue remains after sanitization: "
                    + "; ".join(post_scan.findings[: _MAX_FINDINGS])
                )
            integrity = _integrity(clean_connection)
            if integrity["integrity_check"] != ["ok"]:
                raise SmaSanitizerError(
                    "sanitized database integrity check failed"
                )
            if integrity["foreign_key_violations"]:
                raise SmaSanitizerError(
                    "sanitized database has foreign-key violations"
                )
            if integrity["views"]:
                raise SmaSanitizerError(
                    "sanitized database unexpectedly contains views"
                )
            counts = _table_counts(clean_connection)
            indicator_rows, indicator_links, indicator_sha = _indicator_evidence(
                clean_connection
            )
        finally:
            clean_connection.close()

        source_connection = _connect_readonly(source.database_path)
        try:
            source_counts = _table_counts(source_connection)
            source_indicator = _indicator_evidence(source_connection)
        finally:
            source_connection.close()
        if dict(counts) != dict(source_counts):
            raise SmaSanitizerError(
                "table row counts changed outside the approved JSON-member delta"
            )
        if (indicator_rows, indicator_links, indicator_sha) != source_indicator:
            raise SmaSanitizerError(
                "indicator method metadata/fingerprint changed during sanitization"
            )

        delta = _compare_databases(source.database_path, temporary_db)
        if delta.mismatches:
            raise SmaSanitizerError(
                "database differs beyond the approved decisions.details_json "
                "members: " + "; ".join(delta.samples[: _MAX_FINDINGS])
            )

        research_artifacts = _prepare_research_outputs(
            source, temporary_research, temporary_db
        )
        clean_sha = _sha256_file(temporary_db)
        clean_bytes = temporary_db.stat().st_size
        generated_at = _utc_now()
        sanitization = _sanitization_block(
            source=source,
            clean_sha=clean_sha,
            clean_bytes=clean_bytes,
            stats=stats,
            affected_rows=affected_rows,
            scan=post_scan,
            delta=delta,
            indicator_rows=indicator_rows,
            links=indicator_links,
            counts=counts,
            generated_at=generated_at,
        )
        checks = _build_checks(
            source=source,
            clean_sha=clean_sha,
            clean_bytes=clean_bytes,
            stats=stats,
            affected_rows=affected_rows,
            scan=post_scan,
            delta=delta,
            integrity=integrity,
            indicator_rows=indicator_rows,
            indicator_links=indicator_links,
            indicator_sha=indicator_sha,
            source_indicator=source_indicator,
            counts=counts,
            source_counts=source_counts,
            artifacts=research_artifacts,
            source_research_hashes=source.research_hashes,
        )
        verification = _build_verification_document(
            source=source,
            checks=checks,
            sanitization=sanitization,
        )
        verification_path = temporary_research / "verification.json"
        _atomic_write_json(verification_path, verification)
        verification_sha = _sha256_file(verification_path)
        verification_bytes = verification_path.stat().st_size

        manifest = _build_manifest_document(
            source=source,
            clean_sha=clean_sha,
            clean_bytes=clean_bytes,
            counts=counts,
            artifacts=research_artifacts,
            verification_sha=verification_sha,
            verification_bytes=verification_bytes,
            checks=verification["checks"],
            sanitization=sanitization,
        )
        manifest_path = temporary_research / "manifest.json"
        _atomic_write_json(manifest_path, manifest)
        manifest_sha = _sha256_file(manifest_path)
        manifest_bytes = manifest_path.stat().st_size

        marker = _build_staging_marker(
            source=source,
            clean_sha=clean_sha,
            clean_bytes=clean_bytes,
            manifest_sha=manifest_sha,
            manifest_bytes=manifest_bytes,
            verification_sha=verification_sha,
            verification_bytes=verification_bytes,
            counts=counts,
            sanitization=sanitization,
        )
        marker_path = temporary / "staging.json"
        _atomic_write_json(marker_path, marker)
        marker_sha = _sha256_file(marker_path)
        marker_bytes = marker_path.stat().st_size

        artifacts = _candidate_artifacts(
            clean_sha=clean_sha,
            clean_bytes=clean_bytes,
            artifacts=research_artifacts,
            manifest_sha=manifest_sha,
            manifest_bytes=manifest_bytes,
            verification_sha=verification_sha,
            verification_bytes=verification_bytes,
            marker_sha=marker_sha,
            marker_bytes=marker_bytes,
        )
        _verify_written_candidate(
            temporary=temporary,
            marker_sha=marker_sha,
            manifest_sha=manifest_sha,
            verification_sha=verification_sha,
            artifacts=artifacts,
        )

        # The source must still be byte-identical immediately before commit.
        if _sha256_file(source.database_path) != source.database_sha256:
            raise SmaSanitizerConflictError(
                "source database changed during sanitization"
            )
        if _sha256_file(source.staging_path) != source.staging_sha256:
            raise SmaSanitizerConflictError(
                "source staging marker changed during sanitization"
            )
        research_dir = source.root / "research"
        if research_dir.is_dir():
            current = {
                path.name: _sha256_file(path)
                for path in sorted(research_dir.iterdir())
                if path.is_file()
            }
            if current != dict(source.research_hashes):
                raise SmaSanitizerConflictError(
                    "source research files changed during sanitization"
                )
        if destination.exists():
            raise SmaSanitizerConflictError(
                f"output staging appeared concurrently: {destination}"
            )
        try:
            os.rename(temporary, destination)
        except OSError as exc:
            if destination.exists():
                raise SmaSanitizerConflictError(
                    f"output staging appeared concurrently: {destination}"
                ) from exc
            raise
        committed = True

        return SmaSanitizationResult(
            status="verified_sanitized",
            source_staging_dir=str(source.root),
            output_staging_dir=str(destination),
            source_database_sha256=source.database_sha256,
            clean_database_sha256=clean_sha,
            source_database_bytes=source.database_bytes,
            clean_database_bytes=clean_bytes,
            removed_numeric_count=stats.removed_numeric,
            removed_null_count=stats.removed_null,
            removed_total_count=stats.removed_total,
            affected_decision_rows=affected_rows,
            scanned_tables=tuple(sorted(post_scan.scanned_tables)),
            scanned_json_columns=tuple(sorted(post_scan.scanned_columns)),
            residue_count=post_scan.residue_count,
            database_delta_rows_compared=delta.rows_compared,
            database_delta_mismatches=delta.mismatches,
            indicator_series_rows=indicator_rows,
            case_indicator_links=indicator_links,
            case_rows=int(counts.get("cases", 0)),
            decision_rows=int(counts.get("decisions", 0)),
            artifacts=artifacts,
            manifest_sha256=manifest_sha,
            verification_sha256=verification_sha,
            staging_marker_sha256=marker_sha,
            reused_existing=False,
            generated_at_utc=generated_at,
        )
    finally:
        if not committed:
            shutil.rmtree(temporary, ignore_errors=True)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Remove stored computed-SMA JSON values from a copy of a staged "
            "Run. The source is read-only; no strategy is executed."
        )
    )
    parser.add_argument(
        "--source-staging",
        required=True,
        help="Path to the existing .<run_id>.native-staging candidate.",
    )
    parser.add_argument(
        "--output",
        default=None,
        help=(
            "Fresh candidate path. Defaults to the sibling "
            ".<run_id>.native-sanitized-staging; existing identical evidence "
            "is reused, any different evidence is a conflict."
        ),
    )
    parser.add_argument(
        "--no-reuse",
        action="store_true",
        help="Fail if --output already exists, even with matching evidence.",
    )
    args = parser.parse_args(argv)
    try:
        result = sanitize_sma_staging(
            args.source_staging,
            args.output,
            reuse_existing=not args.no_reuse,
        )
    except Exception as exc:  # noqa: BLE001 - bounded CLI error, no raw trace
        print(
            json.dumps(
                {
                    "status": "error",
                    "error_type": type(exc).__name__,
                    "message": str(exc)[:_MAX_EVIDENCE_CHARS],
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return 2
    print(
        json.dumps(
            result.to_dict(),
            indent=2,
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
