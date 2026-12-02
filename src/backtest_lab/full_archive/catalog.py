"""Catalog (Baseline v2 revision 2.1, schema version 2) registration.

The Catalog is a rebuildable index of confirmed Run summaries.  This module owns
two things and nothing else:

* the exact physical schema from ``doc/database/specifications.md`` section 4;
* transactional, idempotent registration of a Run and of legacy summary rows.

New Runs are registered from values supplied by the runner/Run writer.  Legacy
Runs are registered from their manifest plus the manifest's summary CSV; their
equity, holdings, decisions and fill time series are deliberately *not* copied.
Every missing legacy value stays ``NULL`` (or ``unknown`` for status) instead of
being guessed.

Physical references use Catalog-local INTEGER keys.  ``run_pk`` is derived
deterministically from ``run_key`` and ``case_pk`` from the sorted case IDs, so
a rebuilt Catalog assigns the same integers for the same logical rows.  The
logical string IDs remain unique dimensions for readers and reports.
"""

from __future__ import annotations

import csv
import datetime as _dt
import hashlib
import json
import math
import re
import sqlite3
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Mapping, Sequence

SCHEMA_VERSION = 2
RUN_SCHEMA_VERSION = 3

PROFILES = ("LITE", "FULL")
RUN_STATUSES = ("staging", "completed", "failed", "blocked", "unknown")
REGISTRATION_KINDS = ("native", "legacy_summary", "lite_summary")
ROLES = ("signal", "trade", "reference")

# One-off, user-authorized retroactive classifications.  A historical Run whose
# manifest never declared ``profile`` is normally rejected because Catalog.profile
# is mandatory and must not be inferred.  Listing a Run here records an explicit
# per-Run decision instead of a fallback rule; the decision is embedded in
# ``runs.settings_json`` so the stored row carries its own provenance.  LITE/FULL
# describes the standard Run DB management model, not the execution host or data
# volume.
RETROACTIVE_CLASSIFICATIONS: dict[str, dict[str, Any]] = {
    "gold_trend_research/r01/20261129-0005": {
        "decision": "retroactive_profile_classification",
        "scope": "this_run_only",
        "authorized_by": "user",
        "authorized_on": "2026-11-30",
        "profile": "LITE",
        "registration_kind": "legacy_summary",
        "basis": "standard_run_db_management_compliance",
        "not_based_on": ("host", "machine", "research_size", "data_volume"),
        "historical_profile": None,
        "historical_storage": "local_csv_archive_without_per_run_sqlite",
        "resolved": {"status": "unknown", "schema_version": None},
        "note": (
            "One-off retrospective classification for this Run only. It is not "
            "a rule for other undeclared legacy Runs and does not modify the "
            "immutable archive."
        ),
    },
}

_RUN_ID_RE = re.compile(r"^\d{8}-\d{4}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Section 4 of doc/database/specifications.md (revision 2.1), split at
# statement boundaries.
DDL_STATEMENTS: tuple[str, ...] = (
    """
CREATE TABLE strategies(
 strategy_id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT
) WITHOUT ROWID
""",
    """
CREATE TABLE strategy_revisions(
 strategy_id TEXT NOT NULL, revision TEXT NOT NULL, spec_path TEXT, purpose TEXT,
 PRIMARY KEY(strategy_id,revision),
 FOREIGN KEY(strategy_id) REFERENCES strategies(strategy_id)
) WITHOUT ROWID
""",
    """
CREATE TABLE runs(
 run_pk INTEGER PRIMARY KEY, run_key TEXT NOT NULL UNIQUE, strategy_id TEXT NOT NULL, revision TEXT NOT NULL,
 run_id TEXT NOT NULL, profile TEXT NOT NULL CHECK(profile IN ('LITE','FULL')),
 status TEXT NOT NULL CHECK(status IN ('staging','completed','failed','blocked','unknown')),
 purpose TEXT, execution_kind TEXT NOT NULL, parent_run_pk INTEGER,
 started_at TEXT, finished_at TEXT, start_date TEXT, end_date TEXT,
 git_sha TEXT, input_hash TEXT, schema_version INTEGER, archive_path TEXT,
 manifest_hash TEXT, settings_json TEXT, registration_kind TEXT NOT NULL
 CHECK(registration_kind IN ('native','legacy_summary','lite_summary')),
 UNIQUE(strategy_id,revision,run_id),
 FOREIGN KEY(strategy_id,revision) REFERENCES strategy_revisions(strategy_id,revision),
 FOREIGN KEY(parent_run_pk) REFERENCES runs(run_pk)
);
""",
    """
CREATE TABLE cases(
 run_pk INTEGER NOT NULL, case_pk INTEGER NOT NULL, case_id TEXT NOT NULL, label TEXT NOT NULL, kind TEXT,
 parameters_json TEXT, start_date TEXT, end_date TEXT, currency TEXT,
 metric_basis TEXT, initial_cash REAL, total_return REAL, cagr REAL,
 max_drawdown REAL, sharpe REAL, volatility REAL, calmar REAL,
 avg_exposure REAL, turnover REAL, cost_total REAL, metrics_json TEXT,
 PRIMARY KEY(run_pk,case_pk), UNIQUE(run_pk,case_id), FOREIGN KEY(run_pk) REFERENCES runs(run_pk)
) WITHOUT ROWID
""",
    """
CREATE TABLE case_assets(
 run_pk INTEGER NOT NULL, case_pk INTEGER NOT NULL, asset_key TEXT NOT NULL,
 symbol TEXT NOT NULL, market TEXT, role TEXT NOT NULL
 CHECK(role IN ('signal','trade','reference')),
 PRIMARY KEY(run_pk,case_pk,asset_key,role),
 FOREIGN KEY(run_pk,case_pk) REFERENCES cases(run_pk,case_pk)
) WITHOUT ROWID
""",
    """
CREATE TABLE artifacts(
 run_pk INTEGER NOT NULL, artifact_path TEXT NOT NULL, kind TEXT NOT NULL,
 bytes INTEGER CHECK(bytes>=0), sha256 TEXT,
 PRIMARY KEY(run_pk,artifact_path), FOREIGN KEY(run_pk) REFERENCES runs(run_pk)
) WITHOUT ROWID
""",
    "CREATE INDEX case_assets_lookup ON case_assets(symbol,role)",
)

CATALOG_DDL = (
    "PRAGMA foreign_keys=ON;\nPRAGMA user_version=2;\n" + "\n".join(DDL_STATEMENTS)
)

_EXPECTED_COLUMNS: dict[str, tuple[str, ...]] = {
    "strategies": ("strategy_id", "name", "description"),
    "strategy_revisions": ("strategy_id", "revision", "spec_path", "purpose"),
    "runs": (
        "run_pk",
        "run_key",
        "strategy_id",
        "revision",
        "run_id",
        "profile",
        "status",
        "purpose",
        "execution_kind",
        "parent_run_pk",
        "started_at",
        "finished_at",
        "start_date",
        "end_date",
        "git_sha",
        "input_hash",
        "schema_version",
        "archive_path",
        "manifest_hash",
        "settings_json",
        "registration_kind",
    ),
    "cases": (
        "run_pk",
        "case_pk",
        "case_id",
        "label",
        "kind",
        "parameters_json",
        "start_date",
        "end_date",
        "currency",
        "metric_basis",
        "initial_cash",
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
    "case_assets": (
        "run_pk",
        "case_pk",
        "asset_key",
        "symbol",
        "market",
        "role",
    ),
    "artifacts": ("run_pk", "artifact_path", "kind", "bytes", "sha256"),
}
_EXPECTED_INDEXES = ("case_assets_lookup",)
_EXPECTED_FOREIGN_KEYS: dict[str, tuple[tuple[str, str, str], ...]] = {
    "strategy_revisions": (("strategy_id", "strategies", "strategy_id"),),
    "runs": (
        ("strategy_id", "strategy_revisions", "strategy_id"),
        ("revision", "strategy_revisions", "revision"),
        ("parent_run_pk", "runs", "run_pk"),
    ),
    "cases": (("run_pk", "runs", "run_pk"),),
    "case_assets": (
        ("run_pk", "cases", "run_pk"),
        ("case_pk", "cases", "case_pk"),
    ),
    "artifacts": (("run_pk", "runs", "run_pk"),),
}


class CatalogError(Exception):
    """Base class for Catalog failures."""


class CatalogSchemaError(CatalogError):
    """The file is not a Catalog at schema version 2."""


class CatalogValidationError(CatalogError):
    """A registration value violates the Catalog contract."""


class CatalogClassificationError(CatalogValidationError):
    """A legacy archive lacks evidence required by mandatory Catalog columns."""


class CatalogConflictError(CatalogError):
    """An existing registration disagrees with the requested registration."""


# ---------------------------------------------------------------------------
# Records


@dataclass(frozen=True)
class StrategyRecord:
    strategy_id: str
    name: str
    description: str | None = None


@dataclass(frozen=True)
class RevisionRecord:
    strategy_id: str
    revision: str
    spec_path: str | None = None
    purpose: str | None = None


@dataclass(frozen=True)
class RunRecord:
    run_key: str
    strategy_id: str
    revision: str
    run_id: str
    profile: str
    status: str
    execution_kind: str
    registration_kind: str
    purpose: str | None = None
    parent_run_key: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    git_sha: str | None = None
    input_hash: str | None = None
    schema_version: int | None = RUN_SCHEMA_VERSION
    archive_path: str | None = None
    manifest_hash: str | None = None
    settings_json: str | Mapping[str, Any] | None = None


@dataclass(frozen=True)
class CaseRecord:
    case_id: str
    label: str
    case_pk: int | None = None
    kind: str | None = None
    parameters_json: str | Mapping[str, Any] | None = None
    start_date: str | None = None
    end_date: str | None = None
    currency: str | None = None
    metric_basis: str | None = None
    initial_cash: float | None = None
    total_return: float | None = None
    cagr: float | None = None
    max_drawdown: float | None = None
    sharpe: float | None = None
    volatility: float | None = None
    calmar: float | None = None
    avg_exposure: float | None = None
    turnover: float | None = None
    cost_total: float | None = None
    metrics_json: str | Mapping[str, Any] | None = None


@dataclass(frozen=True)
class CaseAssetRecord:
    run_key: str
    case_id: str
    asset_key: str
    symbol: str
    role: str
    market: str | None = None
    case_pk: int | None = None


@dataclass(frozen=True)
class ArtifactRecord:
    run_key: str
    artifact_path: str
    kind: str
    bytes: int | None = None
    sha256: str | None = None


@dataclass(frozen=True)
class CatalogRegistration:
    strategy: StrategyRecord
    revision: RevisionRecord
    run: RunRecord
    cases: tuple[CaseRecord, ...] = ()
    case_assets: tuple[CaseAssetRecord, ...] = ()
    artifacts: tuple[ArtifactRecord, ...] = ()


@dataclass(frozen=True)
class RegistrationResult:
    run_key: str
    run_pk: int
    created: bool
    noop: bool
    case_count: int
    case_asset_count: int
    artifact_count: int
    case_pks: Mapping[str, int]


# ---------------------------------------------------------------------------
# Validation helpers


def _text(value: Any, field_name: str, *, required: bool = True) -> str | None:
    if value is None:
        if required:
            raise CatalogValidationError(f"{field_name} is required")
        return None
    if not isinstance(value, str):
        raise CatalogValidationError(f"{field_name} must be text")
    if required and not value:
        raise CatalogValidationError(f"{field_name} must not be empty")
    if "\x00" in value:
        raise CatalogValidationError(f"{field_name} contains a NUL character")
    return value


def _optional_text(value: Any, field_name: str) -> str | None:
    return _text(value, field_name, required=False)


def _stable_pk(namespace: str, logical_id: str) -> int:
    """Map a logical identifier to a deterministic positive 63-bit INTEGER."""

    digest = hashlib.sha256(
        f"backtest-lab-catalog\0{namespace}\0{logical_id}".encode("utf-8")
    ).digest()
    value = int.from_bytes(digest[:8], "big") & 0x7FFF_FFFF_FFFF_FFFF
    return value or 1


def _case_pks(cases: Sequence["CaseRecord"]) -> dict[str, int]:
    """Preserve supplied native keys, or assign legacy keys deterministically.

    Native registration must carry the Run's physical ``case_pk`` values.  A
    legacy summary may omit them; then compact keys are assigned in sorted
    ``case_id`` order.  Mixing supplied and absent keys is rejected.
    """

    supplied = {
        case.case_id: case.case_pk
        for case in cases
        if case.case_pk is not None
    }
    if supplied:
        if len(supplied) != len(cases):
            raise CatalogValidationError(
                "case_pk must be supplied for every case or for none"
            )
        if any(value is None or value <= 0 for value in supplied.values()):
            raise CatalogValidationError("case_pk values must be positive integers")
        if len(set(supplied.values())) != len(supplied):
            raise CatalogValidationError("case_pk values must be unique within a Run")
        return {case_id: int(value) for case_id, value in supplied.items()}
    return {
        case_id: index
        for index, case_id in enumerate(sorted(case.case_id for case in cases), start=1)
    }


def _number(value: Any, field_name: str, *, required: bool = False) -> float | None:
    if value is None:
        if required:
            raise CatalogValidationError(f"{field_name} is required")
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CatalogValidationError(f"{field_name} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise CatalogValidationError(f"{field_name} must be finite")
    return number


def _integer(value: Any, field_name: str, *, minimum: int = 0) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise CatalogValidationError(f"{field_name} must be an integer >= {minimum}")
    return value


def _iso_date(value: Any, field_name: str) -> str | None:
    text = _optional_text(value, field_name)
    if text is None:
        return None
    if not _DATE_RE.match(text):
        raise CatalogValidationError(f"{field_name} must be YYYY-MM-DD")
    try:
        _dt.date.fromisoformat(text)
    except ValueError as exc:
        raise CatalogValidationError(f"{field_name} is not a valid date") from exc
    return text


def _iso_timestamp(value: Any, field_name: str) -> str | None:
    text = _optional_text(value, field_name)
    if text is None:
        return None
    candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        _dt.datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise CatalogValidationError(f"{field_name} must be ISO 8601") from exc
    return text


def _sha256(value: Any, field_name: str) -> str | None:
    text = _optional_text(value, field_name)
    if text is None:
        return None
    text = text.lower()
    if not _SHA256_RE.match(text):
        raise CatalogValidationError(f"{field_name} must be a 64-character hex SHA-256")
    return text


def _canonical_json(value: Any, field_name: str, *, required: bool = False) -> str | None:
    if value is None:
        if required:
            raise CatalogValidationError(f"{field_name} is required")
        return None
    if isinstance(value, str):
        if not value.strip():
            if required:
                raise CatalogValidationError(f"{field_name} must not be empty")
            return None
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise CatalogValidationError(f"{field_name} is not valid JSON") from exc
    try:
        text = json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise CatalogValidationError(f"{field_name} is not JSON serialisable") from exc
    return text


def _normalise_json_object(
    value: Any, field_name: str, *, required: bool = False
) -> str | None:
    text = _canonical_json(value, field_name, required=required)
    if text is None:
        return None
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise CatalogValidationError(f"{field_name} must be a JSON object")
    return text


def _validate_sha_or_none(value: Any, field_name: str) -> str | None:
    return _sha256(value, field_name)


def _prepare(registration: CatalogRegistration) -> CatalogRegistration:
    if not isinstance(registration, CatalogRegistration):
        raise CatalogValidationError("registration must be a CatalogRegistration")

    strategy = registration.strategy
    revision = registration.revision
    run = registration.run
    if not isinstance(strategy, StrategyRecord):
        raise CatalogValidationError("registration.strategy must be StrategyRecord")
    if not isinstance(revision, RevisionRecord):
        raise CatalogValidationError("registration.revision must be RevisionRecord")
    if not isinstance(run, RunRecord):
        raise CatalogValidationError("registration.run must be RunRecord")

    strategy_id = _text(strategy.strategy_id, "strategies.strategy_id")
    assert strategy_id is not None
    strategy_name = _text(strategy.name, "strategies.name")
    assert strategy_name is not None
    description = _optional_text(strategy.description, "strategies.description")

    revision_strategy_id = _text(
        revision.strategy_id, "strategy_revisions.strategy_id"
    )
    revision_name = _text(revision.revision, "strategy_revisions.revision")
    assert revision_strategy_id is not None and revision_name is not None
    if revision_strategy_id != strategy_id:
        raise CatalogValidationError(
            "strategy_revisions.strategy_id disagrees with strategies.strategy_id"
        )
    spec_path = _optional_text(revision.spec_path, "strategy_revisions.spec_path")
    revision_purpose = _optional_text(
        revision.purpose, "strategy_revisions.purpose"
    )

    run_key = _text(run.run_key, "runs.run_key")
    run_strategy_id = _text(run.strategy_id, "runs.strategy_id")
    run_revision = _text(run.revision, "runs.revision")
    run_id = _text(run.run_id, "runs.run_id")
    assert None not in (run_key, run_strategy_id, run_revision, run_id)
    if run_strategy_id != strategy_id or run_revision != revision_name:
        raise CatalogValidationError(
            "runs.strategy_id/revision disagree with the registration strategy"
        )
    expected_run_key = f"{run_strategy_id}/{run_revision}/{run_id}"
    if run_key != expected_run_key:
        raise CatalogValidationError(
            f"runs.run_key must equal strategy_id/revision/run_id ({expected_run_key})"
        )
    if not _RUN_ID_RE.match(run_id):
        raise CatalogValidationError("runs.run_id must match YYYYMMDD-NNNN")
    profile = _text(run.profile, "runs.profile")
    if profile not in PROFILES:
        raise CatalogValidationError(f"runs.profile must be one of {PROFILES}")
    status = _text(run.status, "runs.status")
    if status not in RUN_STATUSES:
        raise CatalogValidationError(f"runs.status must be one of {RUN_STATUSES}")
    execution_kind = _text(run.execution_kind, "runs.execution_kind")
    registration_kind = _text(
        run.registration_kind, "runs.registration_kind"
    )
    if registration_kind not in REGISTRATION_KINDS:
        raise CatalogValidationError(
            f"runs.registration_kind must be one of {REGISTRATION_KINDS}"
        )
    purpose = _optional_text(run.purpose, "runs.purpose")
    parent_run_key = _optional_text(run.parent_run_key, "runs.parent_run_key")
    if parent_run_key == run_key:
        raise CatalogValidationError("runs.parent_run_key must not equal runs.run_key")
    started_at = _iso_timestamp(run.started_at, "runs.started_at")
    finished_at = _iso_timestamp(run.finished_at, "runs.finished_at")
    start_date = _iso_date(run.start_date, "runs.start_date")
    end_date = _iso_date(run.end_date, "runs.end_date")
    if start_date and end_date and end_date < start_date:
        raise CatalogValidationError("runs.end_date precedes runs.start_date")
    git_sha = _optional_text(run.git_sha, "runs.git_sha")
    input_hash = _validate_sha_or_none(run.input_hash, "runs.input_hash")
    schema_version = _integer(run.schema_version, "runs.schema_version")
    archive_path = _optional_text(run.archive_path, "runs.archive_path")
    manifest_hash = _validate_sha_or_none(run.manifest_hash, "runs.manifest_hash")
    settings_json = _normalise_json_object(
        run.settings_json,
        "runs.settings_json",
        required=registration_kind == "native",
    )

    prepared_cases: list[CaseRecord] = []
    case_ids: set[str] = set()
    explicit_case_pks: dict[str, int] = {}
    for index, case in enumerate(registration.cases):
        if not isinstance(case, CaseRecord):
            raise CatalogValidationError(f"cases[{index}] must be CaseRecord")
        case_id = _text(case.case_id, f"cases[{index}].case_id")
        label = _text(case.label, f"cases[{index}].label")
        assert case_id is not None and label is not None
        if case_id in case_ids:
            raise CatalogValidationError(f"duplicate case_id {case_id!r}")
        case_ids.add(case_id)
        case_pk = _integer(case.case_pk, f"cases[{index}].case_pk", minimum=1)
        if case_pk is not None:
            if case_pk in explicit_case_pks.values():
                raise CatalogValidationError(
                    f"duplicate case_pk {case_pk} in Run {run_key!r}"
                )
            explicit_case_pks[case_id] = case_pk
        elif registration_kind == "native":
            raise CatalogValidationError(
                f"native case {case_id!r} must supply its Run-local case_pk"
            )
        kind = _optional_text(case.kind, f"cases[{index}].kind")
        parameters_json = _normalise_json_object(
            case.parameters_json, f"cases[{index}].parameters_json"
        )
        case_start = _iso_date(case.start_date, f"cases[{index}].start_date")
        case_end = _iso_date(case.end_date, f"cases[{index}].end_date")
        if case_start and case_end and case_end < case_start:
            raise CatalogValidationError(
                f"cases[{index}].end_date precedes start_date"
            )
        currency = _optional_text(case.currency, f"cases[{index}].currency")
        metric_basis = _optional_text(
            case.metric_basis, f"cases[{index}].metric_basis"
        )
        initial_cash = _number(
            case.initial_cash, f"cases[{index}].initial_cash"
        )
        if initial_cash is not None and initial_cash <= 0:
            raise CatalogValidationError(
                f"cases[{index}].initial_cash must be positive"
            )
        total_return = _number(
            case.total_return, f"cases[{index}].total_return"
        )
        cagr = _number(case.cagr, f"cases[{index}].cagr")
        max_drawdown = _number(
            case.max_drawdown, f"cases[{index}].max_drawdown"
        )
        if max_drawdown is not None and max_drawdown > 0:
            raise CatalogValidationError(
                f"cases[{index}].max_drawdown must be negative or zero"
            )
        sharpe = _number(case.sharpe, f"cases[{index}].sharpe")
        volatility = _number(
            case.volatility, f"cases[{index}].volatility"
        )
        calmar = _number(case.calmar, f"cases[{index}].calmar")
        avg_exposure = _number(
            case.avg_exposure, f"cases[{index}].avg_exposure"
        )
        turnover = _number(case.turnover, f"cases[{index}].turnover")
        cost_total = _number(case.cost_total, f"cases[{index}].cost_total")
        metrics_json = _normalise_json_object(
            case.metrics_json, f"cases[{index}].metrics_json"
        )
        prepared_cases.append(
            CaseRecord(
                case_id=case_id,
                label=label,
                case_pk=case_pk,
                kind=kind,
                parameters_json=parameters_json,
                start_date=case_start,
                end_date=case_end,
                currency=currency,
                metric_basis=metric_basis,
                initial_cash=initial_cash,
                total_return=total_return,
                cagr=cagr,
                max_drawdown=max_drawdown,
                sharpe=sharpe,
                volatility=volatility,
                calmar=calmar,
                avg_exposure=avg_exposure,
                turnover=turnover,
                cost_total=cost_total,
                metrics_json=metrics_json,
            )
        )

    prepared_assets: list[CaseAssetRecord] = []
    asset_keys: set[tuple[str, str, str]] = set()
    for index, asset in enumerate(registration.case_assets):
        if not isinstance(asset, CaseAssetRecord):
            raise CatalogValidationError(
                f"case_assets[{index}] must be CaseAssetRecord"
            )
        asset_run_key = _text(
            asset.run_key, f"case_assets[{index}].run_key"
        )
        if asset_run_key != run_key:
            raise CatalogValidationError(
                f"case_assets[{index}].run_key disagrees with runs.run_key"
            )
        case_id = _text(asset.case_id, f"case_assets[{index}].case_id")
        assert case_id is not None
        if case_id not in case_ids:
            raise CatalogValidationError(
                f"case_assets[{index}] references unknown case {case_id!r}"
            )
        asset_key = _text(
            asset.asset_key, f"case_assets[{index}].asset_key"
        )
        symbol = _text(asset.symbol, f"case_assets[{index}].symbol")
        role = _text(asset.role, f"case_assets[{index}].role")
        assert None not in (asset_key, symbol, role)
        if role not in ROLES:
            raise CatalogValidationError(
                f"case_assets[{index}].role must be one of {ROLES}"
            )
        market = _optional_text(asset.market, f"case_assets[{index}].market")
        asset_case_pk = _integer(
            asset.case_pk, f"case_assets[{index}].case_pk", minimum=1
        )
        expected_case_pk = explicit_case_pks.get(case_id)
        if (
            asset_case_pk is not None
            and expected_case_pk is not None
            and asset_case_pk != expected_case_pk
        ):
            raise CatalogValidationError(
                f"case_assets[{index}].case_pk {asset_case_pk} disagrees with "
                f"case {case_id!r} case_pk {expected_case_pk}"
            )
        if asset_case_pk is None:
            asset_case_pk = expected_case_pk
        identity = (case_id, asset_key, role)
        if identity in asset_keys:
            raise CatalogValidationError(
                f"duplicate case asset ({case_id!r},{asset_key!r},{role!r})"
            )
        asset_keys.add(identity)
        prepared_assets.append(
            CaseAssetRecord(
                run_key=run_key,
                case_id=case_id,
                asset_key=asset_key,
                symbol=symbol,
                role=role,
                market=market,
                case_pk=asset_case_pk,
            )
        )

    prepared_artifacts: list[ArtifactRecord] = []
    artifact_paths: set[str] = set()
    for index, artifact in enumerate(registration.artifacts):
        if not isinstance(artifact, ArtifactRecord):
            raise CatalogValidationError(
                f"artifacts[{index}] must be ArtifactRecord"
            )
        artifact_run_key = _text(
            artifact.run_key, f"artifacts[{index}].run_key"
        )
        if artifact_run_key != run_key:
            raise CatalogValidationError(
                f"artifacts[{index}].run_key disagrees with runs.run_key"
            )
        artifact_path = _text(
            artifact.artifact_path, f"artifacts[{index}].artifact_path"
        )
        kind = _text(artifact.kind, f"artifacts[{index}].kind")
        assert artifact_path is not None and kind is not None
        if artifact_path in artifact_paths:
            raise CatalogValidationError(
                f"duplicate artifact_path {artifact_path!r}"
            )
        artifact_paths.add(artifact_path)
        artifact_bytes = _integer(
            artifact.bytes, f"artifacts[{index}].bytes"
        )
        artifact_sha = _sha256(
            artifact.sha256, f"artifacts[{index}].sha256"
        )
        prepared_artifacts.append(
            ArtifactRecord(
                run_key=run_key,
                artifact_path=artifact_path,
                kind=kind,
                bytes=artifact_bytes,
                sha256=artifact_sha,
            )
        )

    return CatalogRegistration(
        strategy=StrategyRecord(
            strategy_id=strategy_id,
            name=strategy_name,
            description=description,
        ),
        revision=RevisionRecord(
            strategy_id=revision_strategy_id,
            revision=revision_name,
            spec_path=spec_path,
            purpose=revision_purpose,
        ),
        run=RunRecord(
            run_key=run_key,
            strategy_id=run_strategy_id,
            revision=run_revision,
            run_id=run_id,
            profile=profile,
            status=status,
            execution_kind=execution_kind,
            registration_kind=registration_kind,
            purpose=purpose,
            parent_run_key=parent_run_key,
            started_at=started_at,
            finished_at=finished_at,
            start_date=start_date,
            end_date=end_date,
            git_sha=git_sha,
            input_hash=input_hash,
            schema_version=schema_version,
            archive_path=archive_path,
            manifest_hash=manifest_hash,
            settings_json=settings_json,
        ),
        cases=tuple(prepared_cases),
        case_assets=tuple(prepared_assets),
        artifacts=tuple(prepared_artifacts),
    )


# ---------------------------------------------------------------------------
# Schema lifecycle


def _connect(path: Path, *, create: bool) -> sqlite3.Connection:
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path), isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA busy_timeout=5000")
    return connection


def _table_names(connection: sqlite3.Connection) -> set[str]:
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return {str(row[0]) for row in rows}


def _verify_schema(connection: sqlite3.Connection) -> None:
    names = _table_names(connection)
    expected = set(_EXPECTED_COLUMNS)
    missing = sorted(expected - names)
    extra = sorted(names - expected)
    if missing or extra:
        raise CatalogSchemaError(
            f"Catalog table mismatch; missing={missing}, unexpected={extra}"
        )
    for table, columns in _EXPECTED_COLUMNS.items():
        info = list(connection.execute(f"PRAGMA table_info({table})"))
        actual = tuple(str(row[1]) for row in info)
        if actual != columns:
            raise CatalogSchemaError(
                f"Catalog column mismatch in {table}; expected={list(columns)}"
            )
        types = {str(row[1]): str(row[2]).upper() for row in info}
        for key_column in ("run_pk", "case_pk", "parent_run_pk"):
            if key_column in types and types[key_column] != "INTEGER":
                raise CatalogSchemaError(
                    f"{table}.{key_column} must be INTEGER, found {types[key_column]}"
                )

    indexes = {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='index' "
            "AND name NOT LIKE 'sqlite_%'"
        )
    }
    missing_indexes = sorted(set(_EXPECTED_INDEXES) - indexes)
    extra_indexes = sorted(indexes - set(_EXPECTED_INDEXES))
    if missing_indexes or extra_indexes:
        raise CatalogSchemaError(
            f"Catalog index mismatch; missing={missing_indexes}, "
            f"unexpected={extra_indexes}"
        )
    case_asset_index = tuple(
        str(row[2])
        for row in connection.execute("PRAGMA index_xinfo(case_assets_lookup)")
        if int(row[5]) == 1
    )
    if case_asset_index != ("symbol", "role"):
        raise CatalogSchemaError(
            "case_assets_lookup must index exactly (symbol, role); found "
            f"{case_asset_index}"
        )

    for table, expected_keys in _EXPECTED_FOREIGN_KEYS.items():
        actual_keys = {
            (str(row[3]), str(row[2]), str(row[4]))
            for row in connection.execute(f"PRAGMA foreign_key_list({table})")
        }
        if actual_keys != set(expected_keys):
            raise CatalogSchemaError(
                f"Catalog foreign keys mismatch in {table}; expected="
                f"{sorted(expected_keys)}, found={sorted(actual_keys)}"
            )


def _initialize_connection(connection: sqlite3.Connection) -> bool:
    connection.execute("PRAGMA foreign_keys=ON")
    version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    names = _table_names(connection)
    if not names:
        if version != 0:
            raise CatalogSchemaError(
                f"empty Catalog reports unsupported user_version={version}"
            )
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in DDL_STATEMENTS:
                connection.execute(statement)
            connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        return True
    if version != SCHEMA_VERSION:
        raise CatalogSchemaError(
            f"Catalog user_version={version}; expected {SCHEMA_VERSION}"
        )
    _verify_schema(connection)
    return False


def initialize_catalog(target: str | Path | sqlite3.Connection) -> bool:
    """Create the Catalog schema or validate an existing schema.

    Returns ``True`` when the schema was created and ``False`` when an existing
    version-2 Catalog was validated.  A non-empty file with another schema is
    never overwritten.
    """

    if isinstance(target, sqlite3.Connection):
        return _initialize_connection(target)
    path = Path(target)
    connection = _connect(path, create=True)
    try:
        return _initialize_connection(connection)
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# Registration


_RUN_COLUMNS = _EXPECTED_COLUMNS["runs"]
_CASE_COLUMNS = _EXPECTED_COLUMNS["cases"]
_CASE_ASSET_COLUMNS = _EXPECTED_COLUMNS["case_assets"]
_ARTIFACT_COLUMNS = _EXPECTED_COLUMNS["artifacts"]


def _run_values(
    run: RunRecord, *, run_pk: int, parent_run_pk: int | None
) -> tuple[Any, ...]:
    return (
        run_pk,
        run.run_key,
        run.strategy_id,
        run.revision,
        run.run_id,
        run.profile,
        run.status,
        run.purpose,
        run.execution_kind,
        parent_run_pk,
        run.started_at,
        run.finished_at,
        run.start_date,
        run.end_date,
        run.git_sha,
        run.input_hash,
        run.schema_version,
        run.archive_path,
        run.manifest_hash,
        run.settings_json,
        run.registration_kind,
    )


def _case_values(
    case: CaseRecord, *, run_pk: int, case_pk: int
) -> tuple[Any, ...]:
    return (
        run_pk,
        case_pk,
        case.case_id,
        case.label,
        case.kind,
        case.parameters_json,
        case.start_date,
        case.end_date,
        case.currency,
        case.metric_basis,
        case.initial_cash,
        case.total_return,
        case.cagr,
        case.max_drawdown,
        case.sharpe,
        case.volatility,
        case.calmar,
        case.avg_exposure,
        case.turnover,
        case.cost_total,
        case.metrics_json,
    )


def _case_asset_values(
    asset: CaseAssetRecord, *, run_pk: int, case_pk: int
) -> tuple[Any, ...]:
    return (
        run_pk,
        case_pk,
        asset.asset_key,
        asset.symbol,
        asset.market,
        asset.role,
    )


def _artifact_values(artifact: ArtifactRecord, *, run_pk: int) -> tuple[Any, ...]:
    return (
        run_pk,
        artifact.artifact_path,
        artifact.kind,
        artifact.bytes,
        artifact.sha256,
    )


def _diff_fields(
    prefix: str, expected: Mapping[str, Any], actual: Mapping[str, Any]
) -> list[str]:
    fields: list[str] = []
    for key in expected:
        if expected[key] != actual.get(key):
            fields.append(f"{prefix}.{key}")
    return fields


def _parent_run_pk(
    connection: sqlite3.Connection, registration: CatalogRegistration
) -> int | None:
    parent_key = registration.run.parent_run_key
    if parent_key is None:
        return None
    row = connection.execute(
        "SELECT run_pk FROM runs WHERE run_key=?", (parent_key,)
    ).fetchone()
    if row is None:
        raise CatalogValidationError(
            f"parent run {parent_key!r} is not registered in this Catalog"
        )
    return int(row[0])


def _existing_diff(
    connection: sqlite3.Connection,
    registration: CatalogRegistration,
    *,
    run_pk: int,
    case_pks: Mapping[str, int],
    parent_run_pk: int | None,
) -> list[str]:
    run = registration.run
    fields: list[str] = []

    strategy_row = connection.execute(
        "SELECT strategy_id,name,description FROM strategies WHERE strategy_id=?",
        (run.strategy_id,),
    ).fetchone()
    if strategy_row is not None:
        actual = dict(zip(_EXPECTED_COLUMNS["strategies"], tuple(strategy_row)))
        expected = {
            "strategy_id": registration.strategy.strategy_id,
            "name": registration.strategy.name,
            "description": registration.strategy.description,
        }
        fields.extend(_diff_fields("strategies", expected, actual))

    revision_row = connection.execute(
        "SELECT strategy_id,revision,spec_path,purpose FROM strategy_revisions "
        "WHERE strategy_id=? AND revision=?",
        (run.strategy_id, run.revision),
    ).fetchone()
    if revision_row is not None:
        actual = dict(zip(_EXPECTED_COLUMNS["strategy_revisions"], tuple(revision_row)))
        expected = {
            "strategy_id": registration.revision.strategy_id,
            "revision": registration.revision.revision,
            "spec_path": registration.revision.spec_path,
            "purpose": registration.revision.purpose,
        }
        fields.extend(_diff_fields("strategy_revisions", expected, actual))

    run_row = connection.execute(
        f"SELECT {','.join(_RUN_COLUMNS)} FROM runs WHERE run_key=?",
        (run.run_key,),
    ).fetchone()
    if run_row is not None:
        actual = dict(zip(_RUN_COLUMNS, tuple(run_row)))
        expected = dict(
            zip(
                _RUN_COLUMNS,
                _run_values(run, run_pk=run_pk, parent_run_pk=parent_run_pk),
            )
        )
        fields.extend(_diff_fields("runs", expected, actual))

        actual_cases = {
            row["case_id"]: row
            for row in connection.execute(
                f"SELECT {','.join(_CASE_COLUMNS)} FROM cases "
                "WHERE run_pk=? ORDER BY case_id",
                (run_pk,),
            )
        }
        expected_cases = {case.case_id: case for case in registration.cases}
        for case_id in sorted(set(actual_cases) | set(expected_cases)):
            if case_id not in actual_cases:
                fields.append(f"cases[{case_id}]:missing_in_catalog")
            elif case_id not in expected_cases:
                fields.append(f"cases[{case_id}]:extra_in_catalog")
            else:
                actual = dict(zip(_CASE_COLUMNS, tuple(actual_cases[case_id])))
                expected = dict(
                    zip(
                        _CASE_COLUMNS,
                        _case_values(
                            expected_cases[case_id],
                            run_pk=run_pk,
                            case_pk=case_pks[case_id],
                        ),
                    )
                )
                fields.extend(_diff_fields(f"cases[{case_id}]", expected, actual))

        actual_assets = {}
        for row in connection.execute(
            "SELECT ca.run_pk,ca.case_pk,ca.asset_key,ca.symbol,ca.market,"
            "ca.role,c.case_id "
            "FROM case_assets ca JOIN cases c "
            "ON c.run_pk=ca.run_pk AND c.case_pk=ca.case_pk "
            "WHERE ca.run_pk=?",
            (run_pk,),
        ):
            actual_assets[(row["case_id"], row["asset_key"], row["role"])] = row
        expected_assets = {
            (asset.case_id, asset.asset_key, asset.role): asset
            for asset in registration.case_assets
        }
        for identity in sorted(set(actual_assets) | set(expected_assets)):
            if identity not in actual_assets:
                fields.append(f"case_assets{identity}:missing_in_catalog")
            elif identity not in expected_assets:
                fields.append(f"case_assets{identity}:extra_in_catalog")
            else:
                actual = dict(
                    zip(
                        _CASE_ASSET_COLUMNS,
                        tuple(actual_assets[identity][column] for column in _CASE_ASSET_COLUMNS),
                    )
                )
                expected = dict(
                    zip(
                        _CASE_ASSET_COLUMNS,
                        _case_asset_values(
                            expected_assets[identity],
                            run_pk=run_pk,
                            case_pk=case_pks[identity[0]],
                        ),
                    )
                )
                fields.extend(
                    _diff_fields(f"case_assets{identity}", expected, actual)
                )

        actual_artifacts = {
            row["artifact_path"]: row
            for row in connection.execute(
                f"SELECT {','.join(_ARTIFACT_COLUMNS)} FROM artifacts "
                "WHERE run_pk=? ORDER BY artifact_path",
                (run_pk,),
            )
        }
        expected_artifacts = {
            artifact.artifact_path: artifact for artifact in registration.artifacts
        }
        for path in sorted(set(actual_artifacts) | set(expected_artifacts)):
            if path not in actual_artifacts:
                fields.append(f"artifacts[{path}]:missing_in_catalog")
            elif path not in expected_artifacts:
                fields.append(f"artifacts[{path}]:extra_in_catalog")
            else:
                actual = dict(
                    zip(_ARTIFACT_COLUMNS, tuple(actual_artifacts[path]))
                )
                expected = dict(
                    zip(
                        _ARTIFACT_COLUMNS,
                        _artifact_values(expected_artifacts[path], run_pk=run_pk),
                    )
                )
                fields.extend(_diff_fields(f"artifacts[{path}]", expected, actual))
    return fields


def _insert_registration(
    connection: sqlite3.Connection,
    registration: CatalogRegistration,
    *,
    run_pk: int,
    case_pks: Mapping[str, int],
    parent_run_pk: int | None,
) -> None:
    run = registration.run
    connection.execute(
        f"INSERT INTO runs({','.join(_RUN_COLUMNS)}) "
        f"VALUES ({','.join('?' for _ in _RUN_COLUMNS)})",
        _run_values(run, run_pk=run_pk, parent_run_pk=parent_run_pk),
    )
    connection.executemany(
        f"INSERT INTO cases({','.join(_CASE_COLUMNS)}) "
        f"VALUES ({','.join('?' for _ in _CASE_COLUMNS)})",
        [
            _case_values(case, run_pk=run_pk, case_pk=case_pks[case.case_id])
            for case in registration.cases
        ],
    )
    connection.executemany(
        f"INSERT INTO case_assets({','.join(_CASE_ASSET_COLUMNS)}) "
        f"VALUES ({','.join('?' for _ in _CASE_ASSET_COLUMNS)})",
        [
            _case_asset_values(
                asset, run_pk=run_pk, case_pk=case_pks[asset.case_id]
            )
            for asset in registration.case_assets
        ],
    )
    connection.executemany(
        f"INSERT INTO artifacts({','.join(_ARTIFACT_COLUMNS)}) "
        f"VALUES ({','.join('?' for _ in _ARTIFACT_COLUMNS)})",
        [
            _artifact_values(artifact, run_pk=run_pk)
            for artifact in registration.artifacts
        ],
    )


_CASE_FIELDS = {field.name for field in fields(CaseRecord)}
_CASE_ASSET_FIELDS = {field.name for field in fields(CaseAssetRecord)}
_ARTIFACT_FIELDS = {field.name for field in fields(ArtifactRecord)}


def _row_dict(row: sqlite3.Row, columns: Sequence[str]) -> dict[str, Any]:
    return dict(zip(columns, tuple(row)))


def _run_record_from_row(row: Mapping[str, Any]) -> RunRecord:
    return RunRecord(
        run_key=str(row["run_key"]),
        strategy_id=str(row["strategy_id"]),
        revision=str(row["revision"]),
        run_id=str(row["run_id"]),
        profile=str(row["profile"]),
        status=str(row["status"]),
        execution_kind=str(row["execution_kind"]),
        registration_kind=str(row["registration_kind"]),
        purpose=row["purpose"],
        parent_run_key=None,
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        start_date=row["start_date"],
        end_date=row["end_date"],
        git_sha=row["git_sha"],
        input_hash=row["input_hash"],
        schema_version=row["schema_version"],
        archive_path=row["archive_path"],
        manifest_hash=row["manifest_hash"],
        settings_json=row["settings_json"],
    )


def _case_record_from_row(row: Mapping[str, Any]) -> CaseRecord:
    data = {key: row[key] for key in _CASE_FIELDS if key in row}
    return CaseRecord(**data)


def _case_asset_record_from_row(row: Mapping[str, Any]) -> CaseAssetRecord:
    data = {key: row[key] for key in _CASE_ASSET_FIELDS if key in row}
    return CaseAssetRecord(**data)


def _artifact_record_from_row(row: Mapping[str, Any]) -> ArtifactRecord:
    data = {key: row[key] for key in _ARTIFACT_FIELDS if key in row}
    return ArtifactRecord(**data)


def _payload_run_key(payload: Any) -> str:
    if isinstance(payload, CatalogRegistration):
        return payload.run.run_key
    if isinstance(payload, Mapping):
        value = payload.get("run_key")
        if value is None and isinstance(payload.get("run"), Mapping):
            value = payload["run"].get("run_key")
        if isinstance(value, str) and value:
            return value
    raise CatalogValidationError("repair payload has no run_key")


def _payload_run_status(payload: Any) -> str | None:
    if isinstance(payload, CatalogRegistration):
        return payload.run.status
    if isinstance(payload, Mapping) and isinstance(payload.get("run"), Mapping):
        value = payload["run"].get("status")
        if isinstance(value, str):
            return value
    return None


def _payload_items(payload: Mapping[str, Any], key: str) -> list[Any] | None:
    value = payload.get(key)
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        return list(value)
    raise CatalogValidationError(f"repair payload {key} must be a sequence")


def _payload_case_pk_map(payload: Mapping[str, Any]) -> dict[str, int]:
    raw = payload.get("case_pk_by_id")
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise CatalogValidationError("case_pk_by_id must be a mapping")
    result: dict[str, int] = {}
    for key, value in raw.items():
        parsed = _integer(value, f"case_pk_by_id[{key!r}]", minimum=1)
        if parsed is None:
            raise CatalogValidationError(
                f"case_pk_by_id[{key!r}] must be an integer"
            )
        result[str(key)] = parsed
    if len(set(result.values())) != len(result):
        raise CatalogValidationError("case_pk_by_id values must be unique")
    return result


def _merge_payload_item(
    base: Mapping[str, Any], item: Any, allowed: set[str]
) -> dict[str, Any]:
    result = dict(base)
    if isinstance(item, Mapping):
        for key, value in item.items():
            if key in allowed and key not in {"run_key"}:
                result[key] = value
    return result


def _registration_for_repair(
    connection: sqlite3.Connection, payload: Any
) -> CatalogRegistration:
    """Normalise a native candidate payload without inventing Catalog data.

    The existing Run row and strategy/revision dimensions are authoritative;
    the payload supplies only the repaired cases, case_assets and artifacts.
    """

    run_key = _payload_run_key(payload)
    run_row = connection.execute(
        f"SELECT {','.join(_RUN_COLUMNS)} FROM runs WHERE run_key=?",
        (run_key,),
    ).fetchone()
    if run_row is None:
        raise CatalogConflictError(f"repair target run {run_key!r} is absent")
    run_data = _row_dict(run_row, _RUN_COLUMNS)
    if run_data["status"] != "staging":
        raise CatalogConflictError(
            f"repair target run {run_key!r} is not staging "
            f"(status={run_data['status']!r})"
        )
    payload_status = _payload_run_status(payload)
    if payload_status is not None and payload_status != "staging":
        raise CatalogConflictError(
            f"repair payload status must be staging, found {payload_status!r}"
        )

    strategy_row = connection.execute(
        "SELECT strategy_id,name,description FROM strategies WHERE strategy_id=?",
        (run_data["strategy_id"],),
    ).fetchone()
    if strategy_row is None:
        raise CatalogConflictError(
            f"repair target strategy {run_data['strategy_id']!r} is absent"
        )
    revision_row = connection.execute(
        "SELECT strategy_id,revision,spec_path,purpose "
        "FROM strategy_revisions WHERE strategy_id=? AND revision=?",
        (run_data["strategy_id"], run_data["revision"]),
    ).fetchone()
    if revision_row is None:
        raise CatalogConflictError(
            f"repair target revision {run_data['strategy_id']!r}/"
            f"{run_data['revision']!r} is absent"
        )
    strategy = StrategyRecord(*tuple(strategy_row))
    revision = RevisionRecord(*tuple(revision_row))

    existing_cases = {
        row["case_id"]: _row_dict(row, _CASE_COLUMNS)
        for row in connection.execute(
            f"SELECT {','.join(_CASE_COLUMNS)} FROM cases WHERE run_pk=?",
            (int(run_data["run_pk"]),),
        )
    }
    existing_assets = {
        (row["case_id"], row["asset_key"], row["role"]): _row_dict(
            row, _CASE_ASSET_COLUMNS
        )
        for row in connection.execute(
            "SELECT ca.run_pk,ca.case_pk,ca.asset_key,ca.symbol,ca.market,"
            "ca.role,c.case_id "
            "FROM case_assets ca JOIN cases c "
            "ON c.run_pk=ca.run_pk AND c.case_pk=ca.case_pk "
            "WHERE ca.run_pk=?",
            (int(run_data["run_pk"]),),
        )
    }
    existing_artifacts = {
        row["artifact_path"]: _row_dict(row, _ARTIFACT_COLUMNS)
        for row in connection.execute(
            f"SELECT {','.join(_ARTIFACT_COLUMNS)} FROM artifacts WHERE run_pk=?",
            (int(run_data["run_pk"]),),
        )
    }

    payload_map = (
        {}
        if isinstance(payload, CatalogRegistration)
        else _payload_case_pk_map(payload)
    )
    if payload_map:
        missing = sorted(set(existing_cases) - set(payload_map))
        extra = sorted(set(payload_map) - set(existing_cases))
        if missing or extra:
            raise CatalogValidationError(
                f"case_pk_by_id must cover exactly the Run cases; "
                f"missing={missing}, unexpected={extra}"
            )

    payload_cases = (
        list(payload.cases)
        if isinstance(payload, CatalogRegistration)
        else _payload_items(payload, "cases")
    )
    if payload_cases is None:
        case_items = {case_id: None for case_id in existing_cases}
    else:
        case_items = {}
        for item in payload_cases:
            if isinstance(item, CaseRecord):
                case_items[item.case_id] = item
            elif isinstance(item, Mapping):
                case_id = item.get("case_id")
                if not isinstance(case_id, str) or not case_id:
                    raise CatalogValidationError("repair case has no case_id")
                case_items[case_id] = item
            else:
                raise CatalogValidationError("repair cases must be records or mappings")
        if set(case_items) != set(existing_cases):
            raise CatalogValidationError(
                "repair payload must not add or drop cases; "
                f"missing={sorted(set(existing_cases) - set(case_items))}, "
                f"unexpected={sorted(set(case_items) - set(existing_cases))}"
            )

    new_cases: list[CaseRecord] = []
    for case_id, base in existing_cases.items():
        item = case_items[case_id]
        data = dict(base)
        item_pk: Any = None
        if isinstance(item, CaseRecord):
            item_pk = item.case_pk
            supplied = {
                field: getattr(item, field)
                for field in _CASE_FIELDS
                if getattr(item, field) is not None
            }
            data.update(supplied)
        elif isinstance(item, Mapping):
            item_pk = item.get("case_pk")
            data.update(_merge_payload_item(base, item, _CASE_FIELDS))
        mapped_pk = payload_map.get(case_id)
        resolved_pk = _integer(
            item_pk, f"case_pk[{case_id!r}]", minimum=1
        )
        if mapped_pk is not None:
            if resolved_pk is not None and resolved_pk != mapped_pk:
                raise CatalogValidationError(
                    f"case {case_id!r} case_pk {resolved_pk} disagrees with "
                    f"case_pk_by_id {mapped_pk}"
                )
            resolved_pk = mapped_pk
        if resolved_pk is None:
            resolved_pk = _integer(
                base.get("case_pk"), f"case_pk[{case_id!r}]", minimum=1
            )
        if resolved_pk is None:
            raise CatalogValidationError(
                f"case {case_id!r} has no native case_pk"
            )
        data["case_pk"] = resolved_pk
        data["run_key"] = run_key
        new_cases.append(_case_record_from_row(data))

    payload_assets = (
        list(payload.case_assets)
        if isinstance(payload, CatalogRegistration)
        else _payload_items(payload, "case_assets")
    )
    if payload_assets is None:
        asset_items = {
            identity: None for identity in existing_assets
        }
    else:
        asset_items = {}
        for item in payload_assets:
            if isinstance(item, CaseAssetRecord):
                identity = (item.case_id, item.asset_key, item.role)
            elif isinstance(item, Mapping):
                identity = (
                    str(item.get("case_id")),
                    str(item.get("asset_key")),
                    str(item.get("role")),
                )
            else:
                raise CatalogValidationError(
                    "repair case_assets must be records or mappings"
                )
            asset_items[identity] = item
        if set(asset_items) != set(existing_assets):
            raise CatalogValidationError(
                "repair payload must not add or drop case_assets"
            )

    new_assets: list[CaseAssetRecord] = []
    for identity, base in existing_assets.items():
        case_id = identity[0]
        item = asset_items[identity]
        data = dict(base)
        item_pk: Any = None
        if isinstance(item, CaseAssetRecord):
            item_pk = item.case_pk
            supplied = {
                field: getattr(item, field)
                for field in _CASE_ASSET_FIELDS
                if getattr(item, field) is not None
            }
            data.update(supplied)
        elif isinstance(item, Mapping):
            item_pk = item.get("case_pk")
            data.update(_merge_payload_item(base, item, _CASE_ASSET_FIELDS))
        expected_pk = next(
            case.case_pk for case in new_cases if case.case_id == case_id
        )
        if item_pk is not None and int(item_pk) != int(expected_pk):
            raise CatalogValidationError(
                f"case_assets {identity} case_pk disagrees with case {case_id!r}"
            )
        data["case_pk"] = expected_pk
        data["run_key"] = run_key
        data["case_id"] = case_id
        new_assets.append(_case_asset_record_from_row(data))

    payload_artifacts = (
        list(payload.artifacts)
        if isinstance(payload, CatalogRegistration)
        else _payload_items(payload, "artifacts")
    )
    new_artifacts: list[ArtifactRecord] = []
    if payload_artifacts is None:
        new_artifacts = [
            _artifact_record_from_row(row) for row in existing_artifacts.values()
        ]
    else:
        seen_paths: set[str] = set()
        for item in payload_artifacts:
            if isinstance(item, ArtifactRecord):
                record = item
            elif isinstance(item, Mapping):
                path = item.get("artifact_path") or item.get("path")
                if not isinstance(path, str) or not path:
                    raise CatalogValidationError("repair artifact has no path")
                base = existing_artifacts.get(path, {})
                data = dict(base)
                data.update(_merge_payload_item(base, item, _ARTIFACT_FIELDS))
                data["artifact_path"] = path
                data["run_key"] = run_key
                record = _artifact_record_from_row(data)
            else:
                raise CatalogValidationError(
                    "repair artifacts must be records or mappings"
                )
            if record.artifact_path in seen_paths:
                raise CatalogValidationError(
                    f"duplicate repair artifact {record.artifact_path!r}"
                )
            seen_paths.add(record.artifact_path)
            new_artifacts.append(
                ArtifactRecord(
                    run_key=run_key,
                    artifact_path=record.artifact_path,
                    kind=record.kind,
                    bytes=record.bytes,
                    sha256=record.sha256,
                )
            )

    return CatalogRegistration(
        strategy=strategy,
        revision=revision,
        run=_run_record_from_row(run_data),
        cases=tuple(new_cases),
        case_assets=tuple(new_assets),
        artifacts=tuple(new_artifacts),
    )


def _verify_artifacts_on_disk(
    root: str | Path, artifacts: Sequence[ArtifactRecord]
) -> None:
    """Verify declared artifact bytes/sha256 against the archived files.

    Called inside the registration transaction; a mismatch aborts the
    registration before COMMIT, so the Catalog never records a completed Run
    whose artifacts are missing or changed.
    """

    base = Path(root)
    for artifact in artifacts:
        relative = Path(str(artifact.artifact_path))
        if relative.is_absolute() or ".." in relative.parts:
            raise CatalogValidationError(
                f"artifact path escapes the run directory: {artifact.artifact_path!r}"
            )
        path = base / relative
        if not path.is_file():
            raise CatalogValidationError(
                f"artifact is missing for registration: {artifact.artifact_path!r}"
            )
        actual_bytes = path.stat().st_size
        if artifact.bytes is not None and int(artifact.bytes) != actual_bytes:
            raise CatalogValidationError(
                f"artifact bytes differ for {artifact.artifact_path!r}: "
                f"registered={artifact.bytes}, actual={actual_bytes}"
            )
        actual_sha = _sha256_file(path)
        if artifact.sha256 is not None and str(artifact.sha256) != actual_sha:
            raise CatalogValidationError(
                f"artifact sha256 differs for {artifact.artifact_path!r}"
            )


class CatalogStore:
    """Connection-scoped Catalog registrar.

    The store sets ``PRAGMA foreign_keys=ON`` on every connection and registers
    a whole Run (strategy, revision, run, cases, case_assets, artifacts) inside
    one ``BEGIN IMMEDIATE`` transaction.
    """

    def __init__(self, path: str | Path, *, create: bool = True) -> None:
        self.path = Path(path)
        if not create and not self.path.exists():
            raise CatalogSchemaError(f"Catalog does not exist: {self.path}")
        self._connection = _connect(self.path, create=create)
        try:
            _initialize_connection(self._connection)
        except BaseException:
            self._connection.close()
            raise

    @property
    def connection(self) -> sqlite3.Connection:
        return self._connection

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> "CatalogStore":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

    def register(
        self,
        registration: CatalogRegistration,
        *,
        verify_artifacts_root: str | Path | None = None,
    ) -> RegistrationResult:
        prepared = _prepare(registration)
        run_pk = _stable_pk("run", prepared.run.run_key)
        case_pks = _case_pks(prepared.cases)
        connection = self._connection
        try:
            connection.execute("BEGIN IMMEDIATE")
            collision = connection.execute(
                "SELECT run_key FROM runs WHERE run_pk=?", (run_pk,)
            ).fetchone()
            if collision is not None and str(collision[0]) != prepared.run.run_key:
                raise CatalogConflictError(
                    f"deterministic Catalog run_pk {run_pk} collides with run "
                    f"{str(collision[0])!r}"
                )
            parent_run_pk = _parent_run_pk(connection, prepared)
            existing = connection.execute(
                "SELECT 1 FROM runs WHERE run_key=?",
                (prepared.run.run_key,),
            ).fetchone()
            if existing is not None:
                differences = _existing_diff(
                    connection,
                    prepared,
                    run_pk=run_pk,
                    case_pks=case_pks,
                    parent_run_pk=parent_run_pk,
                )
                if differences:
                    shown = differences[:20]
                    suffix = (
                        f" (+{len(differences) - len(shown)} more)"
                        if len(differences) > len(shown)
                        else ""
                    )
                    raise CatalogConflictError(
                        f"run {prepared.run.run_key!r} conflicts with the Catalog: "
                        f"{', '.join(shown)}{suffix}"
                    )
                if verify_artifacts_root is not None:
                    _verify_artifacts_on_disk(
                        verify_artifacts_root, prepared.artifacts
                    )
                connection.execute("COMMIT")
                return RegistrationResult(
                    run_key=prepared.run.run_key,
                    run_pk=run_pk,
                    created=False,
                    noop=True,
                    case_count=len(prepared.cases),
                    case_asset_count=len(prepared.case_assets),
                    artifact_count=len(prepared.artifacts),
                    case_pks=dict(case_pks),
                )

            strategy_exists = connection.execute(
                "SELECT 1 FROM strategies WHERE strategy_id=?",
                (prepared.strategy.strategy_id,),
            ).fetchone()
            if strategy_exists is not None:
                row = connection.execute(
                    "SELECT strategy_id,name,description FROM strategies "
                    "WHERE strategy_id=?",
                    (prepared.strategy.strategy_id,),
                ).fetchone()
                actual = dict(zip(_EXPECTED_COLUMNS["strategies"], tuple(row)))
                expected = {
                    "strategy_id": prepared.strategy.strategy_id,
                    "name": prepared.strategy.name,
                    "description": prepared.strategy.description,
                }
                differences = _diff_fields("strategies", expected, actual)
                if differences:
                    raise CatalogConflictError(
                        f"strategy {prepared.strategy.strategy_id!r} conflicts with "
                        f"the Catalog: {', '.join(differences)}"
                    )
            revision_exists = connection.execute(
                "SELECT 1 FROM strategy_revisions WHERE strategy_id=? AND revision=?",
                (prepared.revision.strategy_id, prepared.revision.revision),
            ).fetchone()
            if revision_exists is not None:
                row = connection.execute(
                    "SELECT strategy_id,revision,spec_path,purpose "
                    "FROM strategy_revisions WHERE strategy_id=? AND revision=?",
                    (prepared.revision.strategy_id, prepared.revision.revision),
                ).fetchone()
                actual = dict(
                    zip(_EXPECTED_COLUMNS["strategy_revisions"], tuple(row))
                )
                expected = {
                    "strategy_id": prepared.revision.strategy_id,
                    "revision": prepared.revision.revision,
                    "spec_path": prepared.revision.spec_path,
                    "purpose": prepared.revision.purpose,
                }
                differences = _diff_fields("strategy_revisions", expected, actual)
                if differences:
                    raise CatalogConflictError(
                        f"revision {prepared.revision.strategy_id!r}/"
                        f"{prepared.revision.revision!r} conflicts with the Catalog: "
                        f"{', '.join(differences)}"
                    )

            if strategy_exists is None:
                connection.execute(
                    "INSERT INTO strategies(strategy_id,name,description) "
                    "VALUES (?,?,?)",
                    (
                        prepared.strategy.strategy_id,
                        prepared.strategy.name,
                        prepared.strategy.description,
                    ),
                )
            if revision_exists is None:
                connection.execute(
                    "INSERT INTO strategy_revisions"
                    "(strategy_id,revision,spec_path,purpose) VALUES (?,?,?,?)",
                    (
                        prepared.revision.strategy_id,
                        prepared.revision.revision,
                        prepared.revision.spec_path,
                        prepared.revision.purpose,
                    ),
                )
            _insert_registration(
                connection,
                prepared,
                run_pk=run_pk,
                case_pks=case_pks,
                parent_run_pk=parent_run_pk,
            )
            # Pre-commit readback of this transaction and of the archived
            # files; any mismatch rolls the whole registration back.
            inserted_differences = _existing_diff(
                connection,
                prepared,
                run_pk=run_pk,
                case_pks=case_pks,
                parent_run_pk=parent_run_pk,
            )
            if inserted_differences:
                shown = inserted_differences[:20]
                raise CatalogValidationError(
                    "pre-commit Catalog readback differs from the registration: "
                    + ", ".join(shown)
                )
            if verify_artifacts_root is not None:
                _verify_artifacts_on_disk(
                    verify_artifacts_root, prepared.artifacts
                )
            connection.execute("COMMIT")
            return RegistrationResult(
                run_key=prepared.run.run_key,
                run_pk=run_pk,
                created=True,
                noop=False,
                case_count=len(prepared.cases),
                case_asset_count=len(prepared.case_assets),
                artifact_count=len(prepared.artifacts),
                case_pks=dict(case_pks),
            )
        except (CatalogConflictError, CatalogValidationError):
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        except sqlite3.IntegrityError as exc:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise CatalogConflictError(
                f"Catalog integrity failure for run {prepared.run.run_key!r}: "
                f"{str(exc)[:300]}"
            ) from exc
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise


    def repair_native_case_pks(self, payload: Any) -> dict[str, Any]:
        """Atomically replace one staging Run's children with native case_pks.

        The payload may be a mapping as produced by the native pipeline (run,
        cases, case_assets, artifacts, case_pk_by_id) or a CatalogRegistration.
        Only the payload run_key is touched; strategy/revision rows and every
        other Run remain unchanged.
        """

        connection = self._connection
        try:
            connection.execute("BEGIN IMMEDIATE")
            registration = _registration_for_repair(connection, payload)
            prepared = _prepare(registration)
            run_key = prepared.run.run_key
            row = connection.execute(
                "SELECT run_pk,parent_run_pk,status FROM runs WHERE run_key=?",
                (run_key,),
            ).fetchone()
            if row is None:
                raise CatalogConflictError(f"repair target run {run_key!r} is absent")
            if str(row["status"]) != "staging":
                raise CatalogConflictError(
                    f"repair target run {run_key!r} is not staging"
                )
            run_pk = int(row["run_pk"])
            parent_run_pk = (
                int(row["parent_run_pk"]) if row["parent_run_pk"] is not None else None
            )
            case_pks = _case_pks(prepared.cases)
            differences = _existing_diff(
                connection,
                prepared,
                run_pk=run_pk,
                case_pks=case_pks,
                parent_run_pk=parent_run_pk,
            )
            changed = bool(differences)
            if changed:
                connection.execute(
                    "DELETE FROM case_assets WHERE run_pk=?", (run_pk,)
                )
                connection.execute("DELETE FROM cases WHERE run_pk=?", (run_pk,))
                connection.execute(
                    "DELETE FROM artifacts WHERE run_pk=?", (run_pk,)
                )
                connection.execute("DELETE FROM runs WHERE run_pk=?", (run_pk,))
                _insert_registration(
                    connection,
                    prepared,
                    run_pk=run_pk,
                    case_pks=case_pks,
                    parent_run_pk=parent_run_pk,
                )
            stored = dict(
                connection.execute(
                    "SELECT case_id,case_pk FROM cases WHERE run_pk=?", (run_pk,)
                )
            )
            pks_match = stored == dict(case_pks)
            connection.execute("COMMIT")
            return {
                "run_key": run_key,
                "run_pk": run_pk,
                "case_count": len(prepared.cases),
                "changed": changed,
                "pks_match": pks_match,
            }
        except (CatalogConflictError, CatalogValidationError):
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        except sqlite3.IntegrityError as exc:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise CatalogConflictError(
                f"Catalog repair integrity failure for repair payload: "
                f"{str(exc)[:300]}"
            ) from exc
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise


def register_run(
    target: str | Path | CatalogStore,
    registration: CatalogRegistration,
    *,
    verify_artifacts_root: str | Path | None = None,
) -> RegistrationResult:
    """Register one Run; the convenience wrapper accepts a path or a store."""

    if isinstance(target, CatalogStore):
        return target.register(
            registration, verify_artifacts_root=verify_artifacts_root
        )
    with CatalogStore(target) as store:
        return store.register(
            registration, verify_artifacts_root=verify_artifacts_root
        )


def repair_native_case_pks(
    target: str | Path | CatalogStore, payload: Any
) -> dict[str, Any]:
    """Repair one staging native Run's Catalog case_pks atomically.

    ``payload`` is the native pipeline mapping (run/cases/case_assets/artifacts/
    case_pk_by_id) or a CatalogRegistration.  Only the payload run_key may be
    staging; strategy/revision dimensions and all other Runs are untouched.
    """

    if isinstance(target, CatalogStore):
        return target.repair_native_case_pks(payload)
    with CatalogStore(target) as store:
        return store.repair_native_case_pks(payload)


# ---------------------------------------------------------------------------
# Legacy summary registration


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _load_json(path: Path, *, field_name: str) -> dict[str, Any]:
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise CatalogValidationError(f"{field_name} does not exist: {path}") from exc
    if size > 50_000_000:
        raise CatalogValidationError(f"{field_name} is unexpectedly large: {size} bytes")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CatalogValidationError(f"{field_name} is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise CatalogValidationError(f"{field_name} must be a JSON object")
    return payload


def _first_text(mapping: Mapping[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _deep(mapping: Mapping[str, Any], *path: str) -> Any:
    current: Any = mapping
    for key in path:
        if not isinstance(current, Mapping):
            return None
        current = current.get(key)
    return current


def _parse_float(value: Any, field_name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise CatalogValidationError(f"{field_name} must be numeric, not a boolean")
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = float(text)
        except ValueError as exc:
            raise CatalogValidationError(f"{field_name} is not numeric: {text[:80]!r}") from exc
    else:
        raise CatalogValidationError(f"{field_name} is not numeric")
    if not math.isfinite(number):
        raise CatalogValidationError(f"{field_name} is not finite")
    return number


def _parse_scalar(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (bool, int, float)):
        return value
    text = str(value).strip()
    if not text:
        return None
    lowered = text.lower()
    if lowered in {"true", "false"}:
        return lowered == "true"
    if lowered in {"none", "null", "nan"}:
        return None
    try:
        number = float(text)
    except ValueError:
        return text
    if not math.isfinite(number):
        raise CatalogValidationError(f"summary value is not finite: {text[:80]!r}")
    return number


def _manifest_inputs(manifest: Mapping[str, Any]) -> list[dict[str, Any]]:
    inputs = manifest.get("inputs")
    if isinstance(inputs, list):
        return [dict(item) for item in inputs if isinstance(item, Mapping)]
    if isinstance(inputs, Mapping):
        files = inputs.get("files")
        if isinstance(files, list):
            return [dict(item) for item in files if isinstance(item, Mapping)]
    return []


def _resolve_existing(
    value: str | Path, *, run_dir: Path, manifest_dir: Path
) -> Path | None:
    candidate = Path(value)
    candidates: list[Path] = []
    if candidate.is_absolute():
        candidates.append(candidate)
    else:
        candidates.extend(
            [
                run_dir / candidate,
                manifest_dir / candidate,
                run_dir / candidate.name,
                manifest_dir / candidate.name,
                Path.cwd() / candidate,
            ]
        )
    for item in candidates:
        if item.is_file():
            return item
    return None


def _relative_artifact(path: Path, run_dir: Path) -> str:
    try:
        return path.resolve().relative_to(run_dir.resolve()).as_posix()
    except (ValueError, OSError):
        return path.resolve().as_posix()


def _summary_path_from_manifest(
    manifest: Mapping[str, Any], run_dir: Path, manifest_dir: Path
) -> Path | None:
    for key in ("outputs", "analysis_outputs", "artifacts"):
        entries = manifest.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            raw = entry.get("path") or entry.get("locator")
            if not isinstance(raw, str):
                continue
            name = Path(raw).name
            if name not in {"performance_summary.csv", "summary.csv"}:
                continue
            resolved = _resolve_existing(raw, run_dir=run_dir, manifest_dir=manifest_dir)
            if resolved is not None:
                return resolved
    for name in ("performance_summary.csv", "summary.csv"):
        candidate = run_dir / name
        if candidate.is_file():
            return candidate
    return None


def _catalog_path_from_manifest(
    manifest: Mapping[str, Any], run_dir: Path, manifest_dir: Path
) -> Path | None:
    for key in ("outputs", "analysis_outputs", "artifacts"):
        entries = manifest.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            raw = entry.get("path") or entry.get("locator")
            if isinstance(raw, str) and Path(raw).name == "case_catalog.csv":
                resolved = _resolve_existing(
                    raw, run_dir=run_dir, manifest_dir=manifest_dir
                )
                if resolved is not None:
                    return resolved
    candidate = run_dir / "case_catalog.csv"
    return candidate if candidate.is_file() else None


def _read_csv_rows(path: Path) -> list[dict[str, str]]:
    try:
        with path.open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            if not reader.fieldnames:
                raise CatalogValidationError(f"{path} has no header")
            return [dict(row) for row in reader]
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise CatalogValidationError(f"cannot read summary {path}: {exc}") from exc


def _merge_case_rows(
    performance_rows: list[dict[str, str]],
    catalog_rows: list[dict[str, str]],
) -> list[dict[str, str]]:
    if not performance_rows:
        return catalog_rows
    catalog_by_id: dict[str, dict[str, str]] = {}
    for row in catalog_rows:
        case_id = row.get("case_id")
        if case_id:
            if case_id in catalog_by_id:
                raise CatalogValidationError(f"duplicate case_catalog case_id {case_id!r}")
            catalog_by_id[case_id] = row
    merged: list[dict[str, str]] = []
    seen: set[str] = set()
    for row in performance_rows:
        case_id = row.get("case_id")
        if not case_id:
            raise CatalogValidationError("summary row has no case_id")
        if case_id in seen:
            raise CatalogValidationError(f"duplicate summary case_id {case_id!r}")
        seen.add(case_id)
        base = dict(catalog_by_id.get(case_id, {}))
        for key, value in row.items():
            if value not in (None, "") or key not in base:
                base[key] = value
        merged.append(base)
    for case_id, row in catalog_by_id.items():
        if case_id not in seen:
            merged.append(dict(row))
    return merged


_CASE_PARAMETER_KEYS = (
    "fixed_target",
    "base_case_id",
    "match_for",
    "is_calibrated_match",
    "ex_post_full_sample_match",
    "desired_exposure",
    "calibration_target",
    "calibration_achieved",
    "calibration_difference",
    "calibration_achieved_run",
    "achieved_exposure_gap_vs_desired",
    "case_index",
    "asset_label",
    "turnover_includes_initial_trade",
)

_CASE_CORE_KEYS = {
    "case_id",
    "label",
    "case_label",
    "kind",
    "case_kind",
    "start_date",
    "end_date",
    "currency",
    "metric_basis",
    "initial_cash",
    "total_return",
    "cagr",
    "max_drawdown",
    "sharpe",
    "volatility",
    "calmar",
    "avg_exposure",
    "avg_actual_exposure",
    "turnover",
    "annualized_turnover",
    "cost_total",
    "metrics_json",
    "parameters_json",
    "asset",
    "asset_id",
    "symbol",
    "asset_label",
    "strategy_label",
    "strategy",
    "asset_role",
    "role",
}

_CASE_PARAMETER_KEYS_SET = set(_CASE_PARAMETER_KEYS)


def _normalise_currency(value: Any, field_name: str) -> str | None:
    text = _optional_text(value, field_name)
    if text is None:
        return None
    if len(text) != 3 or not text.isalpha():
        raise CatalogValidationError(f"{field_name} must be a 3-letter currency code")
    return text.upper()


def _manifest_currency(
    manifest: Mapping[str, Any], explicit: str | None
) -> str | None:
    if explicit is not None:
        return _normalise_currency(explicit, "currency")
    candidates = (
        _deep(manifest, "execution", "currency"),
        _deep(manifest, "config", "currency"),
        manifest.get("currency"),
    )
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return _normalise_currency(candidate, "currency")
    config = manifest.get("config")
    if isinstance(config, Mapping) and "initial_cash_usd" in config:
        return "USD"
    execution = manifest.get("execution")
    if isinstance(execution, Mapping) and "initial_nav" in execution:
        return "USD" if _first_text(manifest, "profile") == "FULL" else None
    return None


def _manifest_dates(manifest: Mapping[str, Any]) -> tuple[str | None, str | None]:
    config = manifest.get("config")
    execution = manifest.get("execution")
    inputs = manifest.get("inputs")
    start = end = None
    if isinstance(config, Mapping):
        start = _first_text(config, "start_date", "start")
        end = _first_text(config, "end_date", "end")
    if isinstance(execution, Mapping):
        start = start or _first_text(execution, "start_date", "start")
        end = end or _first_text(execution, "end_date", "end")
    if isinstance(inputs, Mapping):
        coverage = inputs.get("coverage")
        if isinstance(coverage, Mapping):
            start = start or _first_text(coverage, "start")
            end = end or _first_text(coverage, "end")
    if isinstance(inputs, list) and inputs:
        starts = [
            item.get("coverage_start")
            for item in inputs
            if isinstance(item, Mapping) and isinstance(item.get("coverage_start"), str)
        ]
        ends = [
            item.get("coverage_end")
            for item in inputs
            if isinstance(item, Mapping) and isinstance(item.get("coverage_end"), str)
        ]
        if starts:
            start = start or min(starts)
        if ends:
            end = end or max(ends)
    return start, end


def _manifest_metric_basis(manifest: Mapping[str, Any]) -> str | None:
    execution = manifest.get("execution")
    if isinstance(execution, Mapping):
        basis = execution.get("metric_basis")
        if isinstance(basis, str) and basis.strip():
            return basis.strip()
    conventions = manifest.get("conventions")
    if isinstance(conventions, Mapping):
        ffn = conventions.get("ffn")
        if isinstance(ffn, str) and ffn.strip():
            return ffn.strip()
    return None


def _normalised_status(manifest: Mapping[str, Any], explicit: str | None) -> str:
    if explicit is not None:
        return _text(explicit, "status")  # type: ignore[return-value]
    candidate = manifest.get("status")
    if isinstance(candidate, str):
        mapped = {
            "passed": "completed",
            "pass": "completed",
            "success": "completed",
            "succeeded": "completed",
            "completed": "completed",
            "failed": "failed",
            "failure": "failed",
            "blocked": "blocked",
            "staging": "staging",
            "unknown": "unknown",
        }.get(candidate.strip().lower())
        if mapped is not None:
            return mapped
    verification = _deep(manifest, "verification", "status")
    if isinstance(verification, str):
        mapped = {
            "passed": "completed",
            "completed": "completed",
            "failed": "failed",
            "blocked": "blocked",
        }.get(verification.strip().lower())
        if mapped is not None:
            return mapped
    return "unknown"


def _artifact_kind(entry: Mapping[str, Any], name: str) -> str:
    role = entry.get("role") or entry.get("kind")
    if isinstance(role, str) and role.strip():
        return role.strip()
    lowered = name.lower()
    if lowered.endswith(".sqlite") or lowered.endswith(".db"):
        return "run_database"
    if lowered.endswith(".json"):
        return "metadata"
    if lowered.endswith(".csv"):
        if lowered in {"summary.csv", "performance_summary.csv"}:
            return "case_summary"
        return "research_output"
    if lowered.endswith(".html"):
        return "publication"
    if lowered.endswith(".png") or lowered.endswith(".svg"):
        return "figure"
    return "file"


def _artifact_kind_rank(kind: str) -> int:
    return {
        "manifest": 5,
        "verification": 5,
        "case_summary": 4,
        "run_database": 4,
        "publication": 3,
        "figure": 3,
        "raw_sqlite": 2,
        "research_output": 1,
        "metadata": 1,
        "file": 0,
    }.get(kind, 2)


def _artifact_entry(
    entry: Mapping[str, Any],
    *,
    run_dir: Path,
    manifest_dir: Path,
    allow_missing: bool,
) -> ArtifactRecord | None:
    raw = None
    for key in ("locator", "path"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            raw = value.strip()
            break
    if raw is None:
        return None
    resolved = _resolve_existing(raw, run_dir=run_dir, manifest_dir=manifest_dir)
    if resolved is None:
        if allow_missing:
            return None
        raise CatalogValidationError(f"artifact is missing: {raw}")
    artifact_path = _relative_artifact(resolved, run_dir)
    actual_bytes = resolved.stat().st_size
    actual_sha = _sha256_file(resolved)
    expected_bytes = entry.get("bytes")
    expected_sha = entry.get("sha256")
    if expected_bytes is not None and int(expected_bytes) != actual_bytes:
        raise CatalogValidationError(
            f"artifact byte count mismatch for {artifact_path}: "
            f"manifest={expected_bytes}, actual={actual_bytes}"
        )
    if isinstance(expected_sha, str) and expected_sha.strip():
        if expected_sha.strip().lower() != actual_sha:
            raise CatalogValidationError(
                f"artifact SHA-256 mismatch for {artifact_path}"
            )
    return ArtifactRecord(
        run_key="",
        artifact_path=artifact_path,
        kind=_artifact_kind(entry, resolved.name),
        bytes=actual_bytes,
        sha256=actual_sha,
    )


def _collect_artifacts(
    manifest: Mapping[str, Any],
    *,
    run_dir: Path,
    manifest_dir: Path,
    manifest_path: Path,
    summary_path: Path | None,
    allow_missing: bool,
) -> tuple[ArtifactRecord, ...]:
    by_path: dict[str, ArtifactRecord] = {}

    def add(record: ArtifactRecord | None) -> None:
        if record is None:
            return
        previous = by_path.get(record.artifact_path)
        if previous is not None:
            if previous.bytes != record.bytes or previous.sha256 != record.sha256:
                raise CatalogValidationError(
                    f"conflicting artifact metadata for {record.artifact_path}"
                )
            if previous.kind == record.kind:
                return
            previous_rank = _artifact_kind_rank(previous.kind)
            record_rank = _artifact_kind_rank(record.kind)
            if previous_rank == record_rank:
                raise CatalogValidationError(
                    f"conflicting artifact kind for {record.artifact_path}: "
                    f"{previous.kind!r} vs {record.kind!r}"
                )
            chosen = record if record_rank > previous_rank else previous
            by_path[record.artifact_path] = ArtifactRecord(
                run_key="",
                artifact_path=chosen.artifact_path,
                kind=chosen.kind,
                bytes=chosen.bytes,
                sha256=chosen.sha256,
            )
            return
        by_path[record.artifact_path] = record

    for key in ("outputs", "analysis_outputs", "artifacts"):
        entries = manifest.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, Mapping):
                add(
                    _artifact_entry(
                        entry,
                        run_dir=run_dir,
                        manifest_dir=manifest_dir,
                        allow_missing=allow_missing,
                    )
                )

    manifest_artifact = ArtifactRecord(
        run_key="",
        artifact_path=_relative_artifact(manifest_path, run_dir),
        kind="manifest",
        bytes=manifest_path.stat().st_size,
        sha256=_sha256_file(manifest_path),
    )
    add(manifest_artifact)

    verification_raw = manifest.get("verification_record")
    if not (isinstance(verification_raw, str) and verification_raw.strip()):
        nested = _deep(manifest, "research", "verification") or _deep(
            manifest, "verification", "path"
        )
        verification_raw = nested if isinstance(nested, str) and nested.strip() else None
    verification: Path | None = None
    if isinstance(verification_raw, str) and verification_raw.strip():
        verification = _resolve_existing(
            verification_raw, run_dir=run_dir, manifest_dir=manifest_dir
        )
        if verification is None and not allow_missing:
            raise CatalogValidationError(
                f"verification record is missing: {verification_raw}"
            )
    else:
        for candidate in (
            run_dir / "verification.json",
            run_dir / "research" / "verification.json",
        ):
            if candidate.is_file():
                verification = candidate
                break
    if verification is not None:
        add(
            ArtifactRecord(
                run_key="",
                artifact_path=_relative_artifact(verification, run_dir),
                kind="verification",
                bytes=verification.stat().st_size,
                sha256=_sha256_file(verification),
            )
        )

    if summary_path is not None:
        add(
            ArtifactRecord(
                run_key="",
                artifact_path=_relative_artifact(summary_path, run_dir),
                kind="case_summary",
                bytes=summary_path.stat().st_size,
                sha256=_sha256_file(summary_path),
            )
        )

    database = run_dir / "research.sqlite"
    if database.is_file():
        add(
            ArtifactRecord(
                run_key="",
                artifact_path=_relative_artifact(database, run_dir),
                kind="run_database",
                bytes=database.stat().st_size,
                sha256=_sha256_file(database),
            )
        )
    return tuple(by_path[path] for path in sorted(by_path))


def _settings_json(
    manifest: Mapping[str, Any],
    *,
    retroactive_classification: Mapping[str, Any] | None = None,
) -> str:
    inputs = _manifest_inputs(manifest)
    input_records = []
    for item in inputs:
        symbol = _first_text(item, "symbol", "asset")
        input_records.append(
            {
                "symbol": symbol,
                "path": item.get("path") or item.get("source_path"),
                "sha256": item.get("sha256"),
                "bytes": item.get("bytes"),
                "rows": item.get("rows"),
                "coverage_start": item.get("coverage_start"),
                "coverage_end": item.get("coverage_end"),
            }
        )
    execution = manifest.get("execution")
    execution_summary: dict[str, Any] = {}
    if isinstance(execution, Mapping):
        for key in (
            "costs",
            "cash_yield",
            "fill_timing",
            "leverage",
            "external_cash_flows",
            "metric_basis",
        ):
            if key in execution:
                execution_summary[key] = execution[key]
    config = manifest.get("config")
    config_summary: dict[str, Any] = {}
    if isinstance(config, Mapping):
        for key in (
            "active_dates",
            "warmup",
            "warmup_days",
            "decision_calendar",
            "same_close_signal_execution",
            "next_open_execution",
        ):
            if key in config:
                config_summary[key] = config[key]
    warmup = (
        config_summary.get("warmup")
        or config_summary.get("warmup_days")
        or (execution.get("warmup") if isinstance(execution, Mapping) else None)
    )
    if warmup is not None:
        config_summary["warmup"] = warmup
    source_snapshot = manifest.get("source_snapshot")
    snapshot_summary: dict[str, Any] | None = None
    if isinstance(source_snapshot, Mapping):
        snapshot_summary = {
            "byte_for_byte": source_snapshot.get("byte_for_byte"),
        }
    counts = manifest.get("counts")
    settings = {
        "contract_version": manifest.get("contract_version"),
        "inputs": input_records,
        "execution": execution_summary,
        "config": config_summary,
        "counts": counts if isinstance(counts, Mapping) else {},
        "source_snapshot": snapshot_summary,
    }
    if retroactive_classification is not None:
        settings["retroactive_classification"] = dict(retroactive_classification)
    return json.dumps(
        settings,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def build_legacy_summary_registration(
    manifest_path: str | Path,
    *,
    summary_path: str | Path | None = None,
    case_catalog_path: str | Path | None = None,
    profile: str | None = None,
    status: str | None = None,
    run_schema_version: int | None = None,
    execution_kind: str | None = None,
    purpose: str | None = None,
    parent_run_key: str | None = None,
    currency: str | None = None,
    market: str | None = None,
    asset_markets: Mapping[str, str] | None = None,
    asset_keys: Mapping[str, str] | None = None,
    case_roles: Mapping[str, str | Sequence[str]] | None = None,
    archive_path: str | None = None,
    spec_path: str | None = None,
    revision_purpose: str | None = None,
    allow_missing_artifacts: bool = True,
) -> CatalogRegistration:
    """Build a summary-only registration for a legacy Run.

    Only ``manifest.json`` plus its (optional) case summary CSV is read.  Equity,
    holdings, decisions and fills are never loaded.  ``profile`` must come from
    the manifest, an explicit caller argument, or a user-authorized
    :data:`RETROACTIVE_CLASSIFICATIONS` entry for exactly this Run; because
    Catalog.profile cannot be NULL, any other manifest without profile raises
    :class:`CatalogClassificationError` instead of being guessed as FULL.  A
    missing status becomes ``unknown``.  ``schema_version`` is never inherited
    from the manifest's own schema field; pass ``run_schema_version`` only when
    an actual Run SQLite database proves it.
    """

    manifest_file = Path(manifest_path)
    manifest = _load_json(manifest_file, field_name="manifest")
    manifest_dir = manifest_file.parent
    run_directory = _first_text(manifest, "run_directory")
    if run_directory:
        possible = Path(run_directory)
        if possible.is_dir():
            run_dir = possible
        elif (manifest_dir.parent / possible.name).is_dir():
            run_dir = manifest_dir.parent / possible.name
        else:
            run_dir = manifest_dir.parent if manifest_dir.name == "research" else manifest_dir
    else:
        run_dir = manifest_dir.parent if manifest_dir.name == "research" else manifest_dir

    strategy_id = _text(
        manifest.get("strategy_id") or _deep(manifest, "job", "strategy_id"),
        "manifest.strategy_id",
    )
    revision = _text(manifest.get("revision"), "manifest.revision")
    run_id = _text(manifest.get("run_id"), "manifest.run_id")
    assert strategy_id is not None and revision is not None and run_id is not None
    run_key = f"{strategy_id}/{revision}/{run_id}"
    retroactive = RETROACTIVE_CLASSIFICATIONS.get(run_key)

    resolved_profile = (
        profile
        or _first_text(manifest, "profile")
        or (retroactive["profile"] if retroactive is not None else None)
    )
    if resolved_profile is None:
        raise CatalogClassificationError(
            f"manifest {manifest_file} has no profile; Catalog runs.profile is "
            "mandatory LITE|FULL and must not be fabricated from an implicit "
            "archive shape"
        )
    if resolved_profile not in PROFILES:
        raise CatalogValidationError(f"profile must be one of {PROFILES}")

    if retroactive is not None:
        authorized_profile = retroactive["profile"]
        declared_profile = _first_text(manifest, "profile")
        if declared_profile is not None and declared_profile != authorized_profile:
            raise CatalogConflictError(
                f"manifest {manifest_file} declares profile {declared_profile!r} "
                f"but the authorized retroactive classification for {run_key} "
                f"is {authorized_profile!r}"
            )
        if resolved_profile != authorized_profile:
            raise CatalogValidationError(
                f"authorized retroactive classification fixes {run_key} to "
                f"profile {authorized_profile!r}; got {resolved_profile!r}"
            )

    resolved_status = _normalised_status(manifest, status)
    if resolved_status not in RUN_STATUSES:
        raise CatalogValidationError(f"status must be one of {RUN_STATUSES}")

    if retroactive is not None:
        resolved = retroactive.get("resolved", {})
        expected_status = resolved.get("status")
        if expected_status is not None and resolved_status != expected_status:
            raise CatalogValidationError(
                f"authorized retroactive classification fixes {run_key} status "
                f"to {expected_status!r}; got {resolved_status!r}"
            )
        expected_schema_version = resolved.get("schema_version")
        if run_schema_version != expected_schema_version:
            raise CatalogValidationError(
                f"authorized retroactive classification fixes {run_key} "
                f"run_schema_version to {expected_schema_version!r}; got "
                f"{run_schema_version!r}. Pass a Run schema version only when "
                "an actual Run SQLite proves it."
            )

    resolved_execution_kind = (
        execution_kind
        or _first_text(manifest, "execution_kind")
        or _first_text(manifest, "mode")
        or ("python" if manifest.get("actual_invocation") or manifest.get("executed_command") else "legacy_manifest")
    )
    resolved_purpose = purpose or _first_text(
        manifest, "purpose", "job_id"
    ) or _first_text(_deep(manifest, "job") or {}, "id", "job_id")

    if summary_path is not None:
        summary_file: Path | None = Path(summary_path)
    else:
        summary_file = _summary_path_from_manifest(
            manifest, run_dir, manifest_dir
        )
    if case_catalog_path is not None:
        catalog_file: Path | None = Path(case_catalog_path)
    else:
        catalog_file = _catalog_path_from_manifest(manifest, run_dir, manifest_dir)

    performance_rows = _read_csv_rows(summary_file) if summary_file else []
    catalog_rows = _read_csv_rows(catalog_file) if catalog_file else []
    summary_rows = _merge_case_rows(performance_rows, catalog_rows)

    resolved_currency = _manifest_currency(manifest, currency)
    run_start, run_end = _manifest_dates(manifest)
    config = manifest.get("config")
    execution = manifest.get("execution")
    initial_cash = None
    for candidate in (
        config.get("initial_cash_usd") if isinstance(config, Mapping) else None,
        config.get("initial_cash") if isinstance(config, Mapping) else None,
        execution.get("initial_nav") if isinstance(execution, Mapping) else None,
        manifest.get("initial_cash"),
    ):
        if candidate is not None:
            initial_cash = _parse_float(candidate, "initial_cash")
            break

    inputs = _manifest_inputs(manifest)
    input_by_symbol: dict[str, dict[str, Any]] = {}
    input_markets: dict[str, str] = {}
    for item in inputs:
        symbol = _first_text(item, "symbol", "asset")
        if not symbol:
            continue
        input_by_symbol[symbol] = item
        item_market = _first_text(item, "market", "country")
        if item_market:
            input_markets[symbol] = item_market
    for symbol, item_market in (asset_markets or {}).items():
        input_markets[symbol] = item_market

    metric_basis = _manifest_metric_basis(manifest)
    roles_override = {
        row.get("case_id"): row.get("asset_role") or row.get("role")
        for row in summary_rows
        if row.get("case_id") and (row.get("asset_role") or row.get("role"))
    }
    for case_id, roles_value in (case_roles or {}).items():
        roles_override[case_id] = roles_value

    cases: list[CaseRecord] = []
    case_assets: list[CaseAssetRecord] = []
    for row in summary_rows:
        case_id = _text(row.get("case_id"), "summary.case_id")
        assert case_id is not None
        label = (
            _first_text(row, "case_label", "strategy_label", "label")
            or case_id
        )
        kind = _first_text(row, "case_kind", "kind")
        start_date = _iso_date(row.get("start_date") or run_start, f"{case_id}.start_date")
        end_date = _iso_date(row.get("end_date") or run_end, f"{case_id}.end_date")
        case_currency = _normalise_currency(
            row.get("currency") or resolved_currency, f"{case_id}.currency"
        )
        case_basis = _first_text(row, "metric_basis") or metric_basis
        case_initial = _parse_float(
            row.get("initial_cash") or initial_cash, f"{case_id}.initial_cash"
        )
        metrics: dict[str, Any] = {}
        parameters: dict[str, Any] = {}
        for key, value in row.items():
            if key in _CASE_PARAMETER_KEYS_SET:
                parameters[key] = _parse_scalar(value)
            elif key not in _CASE_CORE_KEYS:
                metrics[key] = _parse_scalar(value)

        core = {
            "total_return": _parse_float(row.get("total_return"), f"{case_id}.total_return"),
            "cagr": _parse_float(row.get("cagr"), f"{case_id}.cagr"),
            "max_drawdown": _parse_float(
                row.get("max_drawdown"), f"{case_id}.max_drawdown"
            ),
            "sharpe": _parse_float(row.get("sharpe"), f"{case_id}.sharpe"),
            "volatility": _parse_float(row.get("volatility"), f"{case_id}.volatility"),
            "calmar": _parse_float(row.get("calmar"), f"{case_id}.calmar"),
            "avg_exposure": _parse_float(
                row.get("avg_exposure") or row.get("avg_actual_exposure"),
                f"{case_id}.avg_exposure",
            ),
            "turnover": _parse_float(
                row.get("turnover") or row.get("annualized_turnover"),
                f"{case_id}.turnover",
            ),
            "cost_total": _parse_float(
                row.get("cost_total"), f"{case_id}.cost_total"
            ),
            "metrics_json": _normalise_json_object(
                metrics, f"{case_id}.metrics_json"
            ),
            "parameters_json": _normalise_json_object(
                parameters, f"{case_id}.parameters_json"
            ),
        }
        cases.append(
            CaseRecord(
                case_id=case_id,
                label=label,
                kind=kind,
                start_date=start_date,
                end_date=end_date,
                currency=case_currency,
                metric_basis=case_basis,
                initial_cash=case_initial,
                **core,
            )
        )

        symbol = _first_text(row, "symbol", "asset", "asset_id") or ""
        if not symbol:
            raise CatalogValidationError(f"{case_id} has no asset symbol")
        inferred_market = (
            input_markets.get(symbol)
            or _first_text(input_by_symbol.get(symbol, {}), "market", "country")
            or market
        )
        resolved_asset_key = (asset_keys or {}).get(symbol)
        if resolved_asset_key is None:
            resolved_asset_key = (
                f"{inferred_market}:{symbol}" if inferred_market else symbol
            )
        role_value = roles_override.get(case_id) or "trade"
        if isinstance(role_value, str):
            roles = [
                item.strip()
                for item in role_value.split(",")
                if item.strip()
            ]
        elif isinstance(role_value, Sequence):
            roles = [str(item).strip() for item in role_value if str(item).strip()]
        else:
            raise CatalogValidationError(
                f"{case_id}: case roles must be text or a sequence"
            )
        if not roles:
            roles = ["trade"]
        for role in roles:
            case_assets.append(
                CaseAssetRecord(
                    run_key=f"{strategy_id}/{revision}/{run_id}",
                    case_id=case_id,
                    asset_key=resolved_asset_key,
                    symbol=symbol,
                    role=role,
                    market=inferred_market,
                )
            )

    artifacts = _collect_artifacts(
        manifest,
        run_dir=run_dir,
        manifest_dir=manifest_dir,
        manifest_path=manifest_file,
        summary_path=summary_file,
        allow_missing=allow_missing_artifacts,
    )
    artifacts = tuple(
        ArtifactRecord(
            run_key=run_key,
            artifact_path=artifact.artifact_path,
            kind=artifact.kind,
            bytes=artifact.bytes,
            sha256=artifact.sha256,
        )
        for artifact in artifacts
    )

    started_at = _first_text(manifest, "started_at_utc", "created_at_utc")
    finished_at = _first_text(
        manifest, "finished_at_utc", "completed_at_utc"
    )
    git_sha = (
        _deep(manifest, "git", "git_sha")
        or _deep(manifest, "execution", "git_sha")
        or manifest.get("git_sha")
    )
    resolved_archive_path = archive_path or _first_text(
        manifest, "run_directory"
    ) or _relative_artifact(run_dir, Path.cwd())

    run = RunRecord(
        run_key=run_key,
        strategy_id=strategy_id,
        revision=revision,
        run_id=run_id,
        profile=resolved_profile,
        status=resolved_status,
        execution_kind=resolved_execution_kind,
        registration_kind="legacy_summary",
        purpose=resolved_purpose,
        parent_run_key=parent_run_key,
        started_at=started_at,
        finished_at=finished_at,
        start_date=run_start,
        end_date=run_end,
        git_sha=git_sha,
        input_hash=None,
        schema_version=run_schema_version,
        archive_path=resolved_archive_path,
        manifest_hash=_sha256_file(manifest_file),
        settings_json=_settings_json(
            manifest, retroactive_classification=retroactive
        ),
    )

    return CatalogRegistration(
        strategy=StrategyRecord(
            strategy_id=strategy_id,
            name=_first_text(manifest, "strategy_name", "name") or strategy_id,
            description=_first_text(manifest, "description"),
        ),
        revision=RevisionRecord(
            strategy_id=strategy_id,
            revision=revision,
            spec_path=spec_path,
            purpose=revision_purpose,
        ),
        run=run,
        cases=tuple(cases),
        case_assets=tuple(case_assets),
        artifacts=artifacts,
    )


def register_legacy_summary(
    target: str | Path | CatalogStore,
    manifest_path: str | Path,
    **kwargs: Any,
) -> RegistrationResult:
    """Register a legacy Run summary from its manifest and summary CSV."""

    registration = build_legacy_summary_registration(manifest_path, **kwargs)
    return register_run(target, registration)


# ---------------------------------------------------------------------------
# Standard full archive registration (FW-01)
#
# A standard FULL archive owns an immutable ``research.sqlite`` (Run schema 3),
# ``research/manifest.json``, ``research/verification.json`` and the files under
# ``research/``/``source_snapshot/``.  The builder below derives the complete
# Catalog payload from those sources.  Only information that is not part of the
# archive (strategy display text, revision spec/purpose, run purpose) comes from
# explicit caller arguments.  No strategy-specific case-PK mapping or
# registration SQL exists here; the schema-2 registrar above is reused as is.

_STANDARD_DATABASE_NAME = "research.sqlite"
_STANDARD_MANIFEST_RELATIVE = "research/manifest.json"
_STANDARD_VERIFICATION_RELATIVE = "research/verification.json"
_STANDARD_MUTABLE_RELATIVE = frozenset(
    {"catalog-registration.json", "staging.json"}
)


def _standard_source_path(root: Path, relative: str, *, label: str) -> Path:
    path = root / relative
    if path.is_symlink():
        raise CatalogValidationError(f"standard archive {label} must not be a symlink")
    if not path.is_file():
        raise CatalogValidationError(
            f"standard archive {label} is missing: {relative}"
        )
    return path


def _read_standard_run_database(
    path: Path,
) -> tuple[
    dict[str, Any],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, str]],
]:
    """Read the parts of a schema-3 Run database needed by the Catalog.

    Only ``run_metadata``, ``cases``, ``assets`` and ``case_assets`` are read.
    Time-series, accounting and verification tables are untouched; the Run
    database is opened read-only.
    """

    if path.is_symlink():
        raise CatalogValidationError("Run database must not be a symlink")
    if not path.is_file():
        raise CatalogValidationError(
            f"standard archive Run database is missing: {_STANDARD_DATABASE_NAME}"
        )
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro", uri=True
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if version != RUN_SCHEMA_VERSION:
            raise CatalogValidationError(
                f"Run database user_version is {version}, expected "
                f"{RUN_SCHEMA_VERSION}"
            )
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        missing = {"run_metadata", "cases", "assets", "case_assets"} - tables
        if missing:
            raise CatalogValidationError(
                "Run database is missing standard tables: "
                + ", ".join(sorted(missing))
            )
        metadata: dict[str, Any] = {}
        for row in connection.execute(
            "SELECT key,value_json FROM run_metadata ORDER BY key"
        ):
            key = _text(row["key"], "run_metadata.key")
            assert key is not None
            try:
                value = json.loads(str(row["value_json"]))
            except json.JSONDecodeError as exc:
                raise CatalogValidationError(
                    f"run_metadata[{key!r}] is not valid JSON"
                ) from exc
            metadata[key] = value
        case_rows = [
            dict(row)
            for row in connection.execute(
                "SELECT case_pk,case_id,label,kind,parameters_json,start_date,"
                "end_date,currency,metric_basis,initial_cash,total_return,cagr,"
                "max_drawdown,sharpe,volatility,calmar,avg_exposure,turnover,"
                "cost_total,metrics_json FROM cases ORDER BY case_pk"
            )
        ]
        if not case_rows:
            raise CatalogValidationError(
                "standard archive Run database has no cases"
            )
        asset_rows = [
            dict(row)
            for row in connection.execute(
                "SELECT c.case_id, c.case_pk, a.asset_key, a.symbol, a.market, "
                "ca.role FROM case_assets ca "
                "JOIN cases c ON c.case_pk=ca.case_pk "
                "JOIN assets a ON a.asset_pk=ca.asset_pk "
                "ORDER BY c.case_id, ca.role, a.symbol"
            )
        ]
        identities = [
            {"strategy_id": str(row["strategy_id"]), "revision": str(row["revision"])}
            for row in connection.execute(
                "SELECT DISTINCT strategy_id,revision FROM cases ORDER BY 1,2"
            )
        ]
        return metadata, case_rows, asset_rows, identities
    except sqlite3.Error as exc:
        raise CatalogValidationError(
            f"Run database is not readable: {_STANDARD_DATABASE_NAME}: {exc}"
        ) from exc
    finally:
        if connection is not None:
            connection.close()


def _standard_metadata_text(
    metadata: Mapping[str, Any], key: str
) -> str | None:
    value = metadata.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise CatalogValidationError(f"run_metadata[{key!r}] must be text")
    value = value.strip()
    return value or None


def _agreed_archive_value(
    label: str,
    explicit: Any,
    declared: Any,
) -> str:
    """Use an explicit value only when it agrees with the archive."""

    resolved = _text(explicit, label) if explicit is not None else declared
    if resolved is None or not isinstance(resolved, str) or not resolved:
        raise CatalogValidationError(f"{label} is required")
    if declared is not None and resolved != declared:
        raise CatalogValidationError(
            f"{label} {resolved!r} disagrees with the archive value {declared!r}"
        )
    return resolved


def _merge_setting(
    settings: dict[str, Any], key: str, value: Any
) -> None:
    if key in settings and settings[key] != value:
        raise CatalogValidationError(
            f"standard archive metadata disagrees with initial_settings[{key!r}]"
        )
    settings[key] = value


def _standard_verification(
    path: Path,
    *,
    run_id: str,
    run_key: str,
    contract_version: str | None,
    require_passed: bool,
) -> dict[str, Any]:
    payload = _load_json(path, field_name="verification.json")
    status = _text(payload.get("status"), "verification.status")
    assert status is not None
    if status not in {"pass", "fail", "blocked"}:
        raise CatalogValidationError(
            "verification.status must be pass, fail or blocked"
        )
    if require_passed and status != "pass":
        raise CatalogValidationError(
            f"verification status is {status!r}; standard FULL registration "
            "requires a passing verification"
        )
    declared_run_id = _optional_text(payload.get("run_id"), "verification.run_id")
    if declared_run_id is not None and declared_run_id != run_id:
        raise CatalogValidationError(
            f"verification run_id {declared_run_id!r} disagrees with manifest "
            f"run_id {run_id!r}"
        )
    declared_run_key = _optional_text(
        payload.get("run_key"), "verification.run_key"
    )
    if declared_run_key is not None and declared_run_key != run_key:
        raise CatalogValidationError(
            f"verification run_key {declared_run_key!r} disagrees with "
            f"{run_key!r}"
        )
    declared_contract = _optional_text(
        payload.get("contract_version"), "verification.contract_version"
    )
    if (
        declared_contract is not None
        and contract_version is not None
        and declared_contract != contract_version
    ):
        raise CatalogValidationError(
            f"verification contract_version {declared_contract!r} disagrees "
            f"with manifest {contract_version!r}"
        )
    counts = {"pass": 0, "fail": 0, "not_applicable": 0}
    checks = payload.get("checks")
    if checks is not None:
        if not isinstance(checks, list):
            raise CatalogValidationError("verification.checks must be a list")
        for index, check in enumerate(checks):
            if not isinstance(check, Mapping):
                raise CatalogValidationError(
                    f"verification.checks[{index}] must be an object"
                )
            check_status = check.get("status")
            if check_status not in counts:
                raise CatalogValidationError(
                    f"verification.checks[{index}].status must be pass, fail "
                    "or not_applicable"
                )
            counts[str(check_status)] += 1
    if require_passed and counts["fail"]:
        raise CatalogValidationError(
            "verification.status is pass but it contains failing checks"
        )
    return {
        "status": status,
        "path": _STANDARD_VERIFICATION_RELATIVE,
        "sha256": _sha256_file(path),
        "run_id": run_id,
        "contract_version": declared_contract or contract_version,
        "checks": {**counts, "total": sum(counts.values())},
    }


def _standard_artifact_kind(
    relative_path: str, declared_kind: Any
) -> str:
    if isinstance(declared_kind, str) and declared_kind.strip():
        return declared_kind.strip()
    if relative_path == _STANDARD_DATABASE_NAME:
        return "run_database"
    if relative_path.startswith("source_snapshot/calendar/"):
        return "calendar_artifact"
    if relative_path.startswith("research/"):
        return Path(relative_path).stem or "artifact"
    return "artifact"


def _standard_archive_artifacts(
    root: Path,
    manifest: Mapping[str, Any],
    manifest_dir: Path,
    *,
    run_key: str,
    verify_manifest_artifacts: bool,
    allow_missing_manifest_artifacts: bool,
) -> tuple[ArtifactRecord, ...]:
    relative_paths: dict[str, Path] = {}

    def add(path: Path, *, label: str) -> str:
        if path.is_symlink():
            raise CatalogValidationError(f"{label} must not be a symlink")
        try:
            relative = path.resolve().relative_to(root.resolve()).as_posix()
        except (OSError, ValueError) as exc:
            raise CatalogValidationError(
                f"{label} is outside the standard archive: {path}"
            ) from exc
        if relative in _STANDARD_MUTABLE_RELATIVE:
            raise CatalogValidationError(
                f"{label} is mutable registration evidence and must not be an "
                "artifact"
            )
        relative_paths[relative] = path
        return relative

    add(root / _STANDARD_DATABASE_NAME, label="Run database")
    for directory in ("research", "source_snapshot"):
        base = root / directory
        if not base.exists():
            continue
        if base.is_symlink() or not base.is_dir():
            raise CatalogValidationError(
                f"standard archive {directory} must be a directory"
            )
        for path in sorted(base.rglob("*")):
            if path.is_file() or path.is_symlink():
                add(path, label=f"archive artifact {path}")

    declared: dict[str, Mapping[str, Any]] = {}
    entries = manifest.get("artifacts")
    if entries is not None:
        if not isinstance(entries, list):
            raise CatalogValidationError("manifest.artifacts must be a list")
        for index, entry in enumerate(entries):
            if not isinstance(entry, Mapping):
                raise CatalogValidationError(
                    f"manifest.artifacts[{index}] must be an object"
                )
            path_text = _first_text(entry, "path")
            if path_text is None:
                raise CatalogValidationError(
                    f"manifest.artifacts[{index}].path is required"
                )
            resolved = _resolve_existing(
                path_text, run_dir=root, manifest_dir=manifest_dir
            )
            if resolved is None:
                if allow_missing_manifest_artifacts:
                    continue
                raise CatalogValidationError(
                    f"manifest artifact is missing from the archive: {path_text}"
                )
            relative = add(
                resolved, label=f"manifest artifact {path_text!r}"
            )
            if relative in declared:
                raise CatalogValidationError(
                    f"manifest.artifacts declares {relative!r} more than once"
                )
            declared[relative] = entry

    records: list[ArtifactRecord] = []
    for relative in sorted(relative_paths):
        path = relative_paths[relative]
        if not path.is_file():
            raise CatalogValidationError(
                f"archive artifact is not a regular file: {relative}"
            )
        size = path.stat().st_size
        digest = _sha256_file(path)
        entry = declared.get(relative)
        declared_kind = entry.get("kind") if entry is not None else None
        if entry is not None and verify_manifest_artifacts:
            declared_bytes = _integer(
                entry.get("bytes"),
                f"manifest artifact {relative!r} bytes",
                minimum=0,
            )
            if declared_bytes is not None and declared_bytes != size:
                raise CatalogValidationError(
                    f"manifest artifact {relative!r} declares {declared_bytes} "
                    f"bytes but the archive has {size}"
                )
            declared_sha = _sha256(
                entry.get("sha256"), f"manifest artifact {relative!r} sha256"
            )
            if declared_sha is not None and declared_sha != digest:
                raise CatalogValidationError(
                    f"manifest artifact {relative!r} sha256 disagrees with the "
                    "archive"
                )
        records.append(
            ArtifactRecord(
                run_key=run_key,
                artifact_path=relative,
                kind=_standard_artifact_kind(relative, declared_kind),
                bytes=size,
                sha256=digest,
            )
        )
    return tuple(records)


def _standard_staging_marker(root: Path) -> dict[str, Any]:
    path = root / "staging.json"
    if not path.is_file():
        return {}
    if path.is_symlink():
        raise CatalogValidationError("staging.json must not be a symlink")
    return _load_json(path, field_name="staging.json")


def build_standard_registration(
    archive_dir: str | Path,
    *,
    strategy_id: str | None = None,
    revision: str | None = None,
    strategy_name: str | None = None,
    strategy_description: str | None = None,
    purpose: str | None = None,
    spec_path: str | None = None,
    revision_purpose: str | None = None,
    settings_overrides: Mapping[str, Any] | None = None,
    finished_at_utc: str | None = None,
    started_at_utc: str | None = None,
    profile: str | None = None,
    status: str | None = None,
    execution_kind: str | None = None,
    require_verification_passed: bool = True,
    verify_manifest_artifacts: bool = True,
    allow_missing_manifest_artifacts: bool = False,
) -> CatalogRegistration:
    """Build the complete Catalog payload for one standard FULL archive.

    Sources, in order of authority: the schema-3 Run database
    (``research.sqlite``), ``research/manifest.json``, ``research/
    verification.json`` and the actual artifact bytes.  The builder is
    deterministic: identical archive bytes and arguments produce an identical
    :class:`CatalogRegistration`, so re-registration is a verified no-op.

    Caller-supplied values cover only metadata that is not part of the standard
    archive.  An explicit ``strategy_id``, ``revision``, ``profile``, ``status``
    or ``execution_kind`` must agree with the archive.  Verification must be
    ``pass`` unless ``require_verification_passed`` is false.  Nothing is
    written to a Catalog by this function.
    """

    root = Path(archive_dir)
    if not root.is_dir():
        raise CatalogValidationError(
            f"standard archive directory does not exist: {archive_dir}"
        )
    root = root.resolve()
    manifest_path = _standard_source_path(
        root, _STANDARD_MANIFEST_RELATIVE, label="manifest"
    )
    manifest = _load_json(manifest_path, field_name="manifest.json")
    manifest_dir = manifest_path.parent

    declared_strategy = _first_text(manifest, "strategy_id")
    declared_revision = _first_text(manifest, "revision")
    declared_run_id = _first_text(manifest, "run_id")
    resolved_strategy = _agreed_archive_value(
        "manifest.strategy_id", strategy_id, declared_strategy
    )
    resolved_revision = _agreed_archive_value(
        "manifest.revision", revision, declared_revision
    )
    if declared_run_id is None:
        raise CatalogValidationError("manifest.run_id is required")
    run_id = declared_run_id
    run_key = f"{resolved_strategy}/{resolved_revision}/{run_id}"
    declared_run_key = _first_text(manifest, "run_key")
    if declared_run_key is not None and declared_run_key != run_key:
        raise CatalogValidationError(
            f"manifest.run_key {declared_run_key!r} disagrees with "
            f"strategy_id/revision/run_id {run_key!r}"
        )

    declared_profile = _optional_text(manifest.get("profile"), "manifest.profile")
    resolved_profile = _agreed_archive_value(
        "manifest.profile", profile, declared_profile
    )
    if resolved_profile not in PROFILES:
        raise CatalogValidationError(f"profile must be one of {PROFILES}")
    declared_status = _optional_text(manifest.get("status"), "manifest.status")
    resolved_status = _agreed_archive_value(
        "manifest.status", status, declared_status
    )
    if resolved_status not in RUN_STATUSES:
        raise CatalogValidationError(f"status must be one of {RUN_STATUSES}")

    declared_schema = manifest.get("schema_version")
    if declared_schema is not None and declared_schema != RUN_SCHEMA_VERSION:
        raise CatalogValidationError(
            f"manifest.schema_version is {declared_schema!r}, expected "
            f"{RUN_SCHEMA_VERSION}"
        )

    database_path = root / _STANDARD_DATABASE_NAME
    metadata, case_rows, asset_rows, identities = _read_standard_run_database(
        database_path
    )
    for identity in identities:
        if (
            identity["strategy_id"] != resolved_strategy
            or identity["revision"] != resolved_revision
        ):
            raise CatalogValidationError(
                "Run database cases disagree with the manifest "
                f"strategy/revision ({identity['strategy_id']}/"
                f"{identity['revision']})"
            )
    metadata_run_key = _standard_metadata_text(metadata, "run_key")
    if metadata_run_key is not None and metadata_run_key != run_key:
        raise CatalogValidationError(
            f"run_metadata.run_key {metadata_run_key!r} disagrees with "
            f"{run_key!r}"
        )
    for key, expected in (
        ("strategy_id", resolved_strategy),
        ("revision", resolved_revision),
    ):
        value = _standard_metadata_text(metadata, key)
        if value is not None and value != expected:
            raise CatalogValidationError(
                f"run_metadata[{key!r}] {value!r} disagrees with {expected!r}"
            )
    metadata_schema = metadata.get("schema_version")
    if metadata_schema is not None and metadata_schema != RUN_SCHEMA_VERSION:
        raise CatalogValidationError(
            f"run_metadata.schema_version is {metadata_schema!r}, expected "
            f"{RUN_SCHEMA_VERSION}"
        )
    execution_status = _standard_metadata_text(metadata, "execution_status")
    if execution_status is not None and execution_status != resolved_status:
        raise CatalogValidationError(
            f"run_metadata.execution_status {execution_status!r} disagrees "
            f"with manifest.status {resolved_status!r}"
        )
    resolved_execution_kind = _agreed_archive_value(
        "execution_kind",
        execution_kind,
        _standard_metadata_text(metadata, "execution_kind"),
    )

    contract_version = _optional_text(
        manifest.get("contract_version"), "manifest.contract_version"
    )
    if contract_version is None:
        contract_version = _standard_metadata_text(metadata, "contract_version")

    verification_path = _standard_source_path(
        root, _STANDARD_VERIFICATION_RELATIVE, label="verification"
    )
    verification = _standard_verification(
        verification_path,
        run_id=run_id,
        run_key=run_key,
        contract_version=contract_version,
        require_passed=require_verification_passed,
    )

    initial_settings = metadata.get("initial_settings")
    if initial_settings is not None and not isinstance(initial_settings, Mapping):
        raise CatalogValidationError(
            "run_metadata.initial_settings must be a JSON object"
        )
    if isinstance(initial_settings, Mapping):
        settings: dict[str, Any] = dict(initial_settings)
    else:
        settings = json.loads(_settings_json(manifest))
    scope_marker = manifest.get("scope_marker")
    if scope_marker is not None:
        if not isinstance(scope_marker, Mapping):
            raise CatalogValidationError("manifest.scope_marker must be an object")
        _merge_setting(settings, "scope_marker", dict(scope_marker))
    baseline_key = _deep(manifest, "baseline_reuse", "framework_run_key")
    if isinstance(baseline_key, str) and baseline_key.strip():
        _merge_setting(
            settings, "framework_baseline_run_key", baseline_key.strip()
        )
    _merge_setting(settings, "verification", verification)
    if settings_overrides is not None:
        if not isinstance(settings_overrides, Mapping):
            raise CatalogValidationError("settings_overrides must be a mapping")
        for key, value in settings_overrides.items():
            if not isinstance(key, str) or not key:
                raise CatalogValidationError(
                    "settings_overrides keys must be non-empty text"
                )
            if key == "verification":
                raise CatalogValidationError(
                    "settings_overrides must not replace archive verification"
                )
            settings[key] = value

    execution = manifest.get("execution")
    if execution is not None and not isinstance(execution, Mapping):
        raise CatalogValidationError("manifest.execution must be an object")
    start_date = _iso_date(
        _first_text(execution, "requested_start", "actual_start")
        if isinstance(execution, Mapping)
        else None,
        "manifest.execution.requested_start",
    )
    end_date = _iso_date(
        _first_text(execution, "requested_end", "actual_end")
        if isinstance(execution, Mapping)
        else None,
        "manifest.execution.requested_end",
    )
    if start_date is None:
        start_date = _iso_date(
            str(min(row["start_date"] for row in case_rows)),
            "cases.start_date",
        )
    if end_date is None:
        end_date = _iso_date(
            str(max(row["end_date"] for row in case_rows)),
            "cases.end_date",
        )

    marker = _standard_staging_marker(root)
    # A finalized standard archive owns stable lifecycle timestamps in
    # ``staging.json``.  Prefer them over caller "now" values so recovery and
    # idempotent re-registration cannot disagree with an already committed Row.
    resolved_started_at = (
        _first_text(marker, "created_at_utc") or started_at_utc
    )
    resolved_finished_at = (
        _first_text(marker, "completed_at_utc") or finished_at_utc
    )
    parent_run_key = _standard_metadata_text(metadata, "parent_run_key")

    artifacts = _standard_archive_artifacts(
        root,
        manifest,
        manifest_dir,
        run_key=run_key,
        verify_manifest_artifacts=verify_manifest_artifacts,
        allow_missing_manifest_artifacts=allow_missing_manifest_artifacts,
    )

    cases = tuple(
        CaseRecord(
            case_id=str(row["case_id"]),
            case_pk=int(row["case_pk"]),
            label=str(row["label"]),
            kind=row["kind"],
            parameters_json=row["parameters_json"],
            start_date=row["start_date"],
            end_date=row["end_date"],
            currency=row["currency"],
            metric_basis=row["metric_basis"],
            initial_cash=row["initial_cash"],
            total_return=row["total_return"],
            cagr=row["cagr"],
            max_drawdown=row["max_drawdown"],
            sharpe=row["sharpe"],
            volatility=row["volatility"],
            calmar=row["calmar"],
            avg_exposure=row["avg_exposure"],
            turnover=row["turnover"],
            cost_total=row["cost_total"],
            metrics_json=row["metrics_json"],
        )
        for row in case_rows
    )
    case_assets = tuple(
        CaseAssetRecord(
            run_key=run_key,
            case_id=str(row["case_id"]),
            case_pk=int(row["case_pk"]),
            asset_key=str(row["asset_key"]),
            symbol=str(row["symbol"]),
            market=row["market"],
            role=str(row["role"]),
        )
        for row in asset_rows
    )

    resolved_name = (
        strategy_name
        or _first_text(manifest, "strategy_name", "name")
        or resolved_strategy
    )
    resolved_description = strategy_description or _first_text(
        manifest, "description"
    )
    resolved_purpose = purpose or _first_text(manifest, "purpose")
    resolved_spec_path = spec_path or _first_text(manifest, "spec_path")
    resolved_revision_purpose = revision_purpose or _first_text(
        manifest, "revision_purpose"
    )

    run = RunRecord(
        run_key=run_key,
        strategy_id=resolved_strategy,
        revision=resolved_revision,
        run_id=run_id,
        profile=resolved_profile,
        status=resolved_status,
        execution_kind=resolved_execution_kind,
        registration_kind="native",
        purpose=resolved_purpose,
        parent_run_key=parent_run_key,
        started_at=resolved_started_at,
        finished_at=resolved_finished_at,
        start_date=start_date,
        end_date=end_date,
        git_sha=_standard_metadata_text(metadata, "code_sha"),
        input_hash=_standard_metadata_text(metadata, "input_fingerprint"),
        schema_version=RUN_SCHEMA_VERSION,
        archive_path=str(root),
        manifest_hash=_sha256_file(manifest_path),
        settings_json=settings,
    )
    return CatalogRegistration(
        strategy=StrategyRecord(
            strategy_id=resolved_strategy,
            name=resolved_name,
            description=resolved_description,
        ),
        revision=RevisionRecord(
            strategy_id=resolved_strategy,
            revision=resolved_revision,
            spec_path=resolved_spec_path,
            purpose=resolved_revision_purpose,
        ),
        run=run,
        cases=cases,
        case_assets=case_assets,
        artifacts=artifacts,
    )


def register_archive(
    catalog_path: str | Path | CatalogStore,
    archive_dir: str | Path,
    *,
    strategy_id: str | None = None,
    revision: str | None = None,
    strategy_name: str | None = None,
    strategy_description: str | None = None,
    purpose: str | None = None,
    spec_path: str | None = None,
    revision_purpose: str | None = None,
    settings_overrides: Mapping[str, Any] | None = None,
    finished_at_utc: str | None = None,
    started_at_utc: str | None = None,
    profile: str | None = None,
    status: str | None = None,
    execution_kind: str | None = None,
    require_verification_passed: bool = True,
    verify_manifest_artifacts: bool = True,
    allow_missing_manifest_artifacts: bool = False,
) -> dict[str, Any]:
    """Register one standard FULL archive and return JSON-safe evidence.

    This is the framework-level entry point.  It builds the registration from
    the archive only and delegates to :func:`register_run`, which performs the
    single schema-2 transaction, artifact-byte verification and idempotent
    conflict check.  Re-running it for the same archive is a verified no-op.
    """

    registration = build_standard_registration(
        archive_dir,
        strategy_id=strategy_id,
        revision=revision,
        strategy_name=strategy_name,
        strategy_description=strategy_description,
        purpose=purpose,
        spec_path=spec_path,
        revision_purpose=revision_purpose,
        settings_overrides=settings_overrides,
        finished_at_utc=finished_at_utc,
        started_at_utc=started_at_utc,
        profile=profile,
        status=status,
        execution_kind=execution_kind,
        require_verification_passed=require_verification_passed,
        verify_manifest_artifacts=verify_manifest_artifacts,
        allow_missing_manifest_artifacts=allow_missing_manifest_artifacts,
    )
    root = Path(archive_dir).resolve()
    result = register_run(
        catalog_path,
        registration,
        verify_artifacts_root=root,
    )
    settings_value = registration.run.settings_json
    settings = (
        json.loads(settings_value)
        if isinstance(settings_value, str)
        else dict(settings_value or {})
    )
    verification = settings.get("verification")
    return {
        "status": "registered",
        "schema_version": SCHEMA_VERSION,
        "run_key": registration.run.run_key,
        "run_id": registration.run.run_id,
        "run_pk": int(result.run_pk),
        "created": bool(result.created),
        "noop": bool(result.noop),
        "cases": int(result.case_count),
        "case_assets": int(result.case_asset_count),
        "artifacts": int(result.artifact_count),
        "manifest_hash": registration.run.manifest_hash,
        "archive_path": str(root),
        "verification": (
            dict(verification) if isinstance(verification, Mapping) else None
        ),
    }
