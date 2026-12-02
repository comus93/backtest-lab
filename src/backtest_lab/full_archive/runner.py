"""Shared FULL Run lifecycle (FW-02/FW-06/FW-07).

This module is the one default entry point for FULL Runs.  A strategy supplies
its research-specific pieces (market inputs, case execution, and optionally an
exporter/validator/document extension); the Runner owns everything that must
be identical for every FULL Run:

* unique ``YYYYMMDD-NNNN`` Run id allocation and durable staging;
* the stage order ``execute -> export -> validate -> document -> finalize ->
  register`` with per-stage evidence in ``staging.json``;
* stage-level resume: completed stages are hash-verified and skipped, only the
  first incomplete/failed stage is retried;
* an immutable completed archive (the verified staging directory is promoted
  with one atomic rename and is never recomputed);
* verification-gated Catalog registration with the shared registrar, plus an
  explicit recoverable failure state;
* publication/official promotion stay withheld for separate user approval.

Typical use::

    from backtest_lab.full_archive import runner

    request = runner.RunRequest(
        strategy_id="my_strategy",
        revision="r01",
        run_root=Path("runs/my_strategy/r01"),
    )
    result = runner.run_full(
        request,
        runner.RunExecution(
            fingerprint=fingerprint,
            run=execute_cases,          # ctx -> runner.ExecutionResult
            documents=runner.DocumentSpec(execution=..., inputs=...),
        ),
        register=False,                 # development fixture
    )

The composed components (market snapshot reading, RunWriter, the standard
exporter, the shared validator, the manifest builders and the Catalog
registrar) are independently callable; this module only sequences them.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from backtest_lab.full_archive import catalog as catalog_module
from backtest_lab.full_archive import native
from backtest_lab.full_archive import native_pipeline

REPO_ROOT = native_pipeline.REPO_ROOT
BUILDER = "backtest_lab.full_archive.runner"
BUILDER_VERSION = 1
PROFILE = "FULL"
SCHEMA_VERSION = 3
CONTRACT_VERSION = "2.1"
DEFAULT_CATALOG_PATH = REPO_ROOT / "data" / "catalog.sqlite"

STAGE_EXECUTE = "execute"
STAGE_EXPORT = "export"
STAGE_VALIDATE = "validate"
STAGE_DOCUMENT = "document"
STAGE_FINALIZE = "finalize"
STAGE_REGISTER = "register"
STAGE_ORDER = (
    STAGE_EXECUTE,
    STAGE_EXPORT,
    STAGE_VALIDATE,
    STAGE_DOCUMENT,
    STAGE_FINALIZE,
    STAGE_REGISTER,
)

STATUS_BUILDING = "building"
STATUS_STAGED = "staged"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_BLOCKED = "blocked"

_STAGE_COMPLETED = "completed"
_STAGE_RUNNING = "running"
_STAGE_FAILED = "failed"
_STAGE_PENDING = "pending"


class RunError(RuntimeError):
    """Base error for the shared FULL Run lifecycle."""


class RunConflictError(RunError):
    """The requested Run id, staging directory or archive conflicts."""


class RunImmutabilityError(RunError):
    """A completed archive no longer matches its recorded evidence."""


class RunVerificationError(RunError):
    """A stage produced a result that cannot be promoted."""


class RunCatalogError(RunError):
    """Catalog registration failed; the archive stays blocked and recoverable."""


@dataclass(frozen=True)
class RunRequest:
    """Identity of one FULL Run (independent of any strategy payload)."""

    strategy_id: str
    revision: str
    run_root: Path
    requested_run_id: str | None = None
    profile: str = PROFILE
    schema_version: int = SCHEMA_VERSION
    contract_version: str = CONTRACT_VERSION
    execution_kind: str = "full_runner"
    purpose: str | None = None
    spec_path: str | None = None
    strategy_name: str | None = None
    strategy_description: str | None = None
    revision_purpose: str | None = None

    def __post_init__(self) -> None:
        if not self.strategy_id or not self.revision:
            raise RunError("strategy_id and revision are required")
        object.__setattr__(self, "run_root", Path(self.run_root))


@dataclass(frozen=True)
class ExecutionResult:
    """Case ids produced by the strategy-specific execution hook."""

    case_ids: Sequence[str]
    expected_cases: int | None = None
    marker: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DocumentSpec:
    """Manifest sections owned by the research; the Runner writes the document.

    Only identity, artifact hashes and verification are common.  ``extra`` is
    merged at manifest top level (strategy-specific research metadata), while
    ``verification_extra`` extends the verification document.
    """

    execution: Mapping[str, Any] = field(default_factory=dict)
    inputs: Mapping[str, Any] = field(default_factory=dict)
    lineage: Mapping[str, Any] | None = None
    cases: Mapping[str, Any] | None = None
    analysis_rules: Mapping[str, Any] | None = None
    limitations: Sequence[str] = ()
    extra: Mapping[str, Any] = field(default_factory=dict)
    verification_extra: Mapping[str, Any] = field(default_factory=dict)


RunHook = Callable[["RunContext"], Mapping[str, Any]]
ExecuteHook = Callable[["RunContext"], ExecutionResult]
DocumentHook = Callable[["RunContext", Mapping[str, Any], Mapping[str, Any]], Mapping[str, Any]]


@dataclass(frozen=True)
class RunExecution:
    """Everything the Runner needs before strategy code is invoked.

    ``run`` receives an initialized :class:`RunContext` (writer + marker
    helpers).  It must register and finish every Case before returning.
    """

    fingerprint: str
    run: ExecuteHook
    expected_cases: int | None = None
    documents: DocumentSpec = field(default_factory=DocumentSpec)
    marker: Mapping[str, Any] = field(default_factory=dict)
    export: RunHook | None = None
    validate: RunHook | None = None
    document: DocumentHook | None = None


@dataclass
class RunContext:
    """Mutable execution context handed to strategy hooks."""

    request: RunRequest
    run_id: str
    run_key: str
    workspace: Path
    db_path: Path
    research_dir: Path
    writer: native.RunWriter
    marker: dict[str, Any]

    def save_marker(self) -> None:
        native_pipeline._write_marker(self.workspace, self.marker)


@dataclass(frozen=True)
class RunResult:
    """Outcome of :func:`run_full` (or one of its stage helpers)."""

    status: str
    run_id: str
    run_key: str
    staging_dir: Path | None
    final_dir: Path | None
    database: Path
    research_dir: Path
    case_ids: tuple[str, ...]
    artifacts: Mapping[str, Any]
    verification: Mapping[str, Any]
    manifest: Mapping[str, Any]
    archived: bool
    catalog: Mapping[str, Any] | None = None
    resumed: bool = False


# ---------------------------------------------------------------------------
# small shared helpers


def _utc_now() -> str:
    return native_pipeline._utc_now()


def _sha256_file(path: Path) -> str:
    return native_pipeline._sha256_file(path)


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    native_pipeline._atomic_write_json(path, dict(payload))


def _read_json(path: Path, *, label: str) -> dict[str, Any]:
    return native_pipeline._read_json(path, label=label)


def _run_key(request: RunRequest, run_id: str) -> str:
    return f"{request.strategy_id}/{request.revision}/{run_id}"


def _stage(marker: Mapping[str, Any], name: str) -> dict[str, Any]:
    stages = marker.get("stages")
    if not isinstance(stages, Mapping):
        return {}
    value = stages.get(name)
    return dict(value) if isinstance(value, Mapping) else {}


def _set_stage(
    marker: dict[str, Any],
    name: str,
    status: str,
    **values: Any,
) -> None:
    stages = marker.setdefault("stages", {})
    if not isinstance(stages, dict):
        stages = {}
        marker["stages"] = stages
    current = dict(stages.get(name) or {})
    current["status"] = status
    if status == _STAGE_RUNNING:
        current["started_at_utc"] = _utc_now()
    if status in {_STAGE_COMPLETED, _STAGE_FAILED}:
        current["finished_at_utc"] = _utc_now()
    current.update({key: value for key, value in values.items() if value is not None})
    stages[name] = current


def _database_entry(db_path: Path) -> dict[str, Any]:
    return {
        "path": "research.sqlite",
        "kind": "run_database",
        "bytes": db_path.stat().st_size,
        "sha256": _sha256_file(db_path),
    }


def _entry_path(research_dir: Path, entry: Mapping[str, Any]) -> Path:
    raw = entry.get("path")
    if not raw:
        raise RunError("artifact entry is missing its path")
    path = Path(str(raw))
    return path if path.is_absolute() else research_dir / path


def _normalise_artifacts(
    research_dir: Path, payload: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """Return research artifact entries with bytes/sha256 and relative paths."""

    raw = payload.get("artifacts")
    entries: list[Mapping[str, Any]] = []
    if isinstance(raw, Mapping):
        for name, value in sorted(raw.items(), key=lambda item: str(item[0])):
            entry = dict(value) if isinstance(value, Mapping) else {}
            entry.setdefault("path", str(name))
            entries.append(entry)
    elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        entries = [dict(item) for item in raw if isinstance(item, Mapping)]
    elif raw is not None:
        raise RunError("export artifacts must be a mapping or a sequence")

    normalised: list[dict[str, Any]] = []
    for entry in entries:
        path = _entry_path(research_dir, entry)
        if not path.is_file():
            raise RunVerificationError(f"exported artifact is missing: {path}")
        try:
            relative = path.resolve().relative_to(research_dir.resolve()).as_posix()
        except ValueError as exc:
            raise RunError(f"artifact is outside the research directory: {path}") from exc
        item = dict(entry)
        item["path"] = relative
        item["bytes"] = path.stat().st_size
        item["sha256"] = _sha256_file(path)
        item.setdefault("kind", path.stem or "research_artifact")
        normalised.append(item)
    return normalised


def _verify_artifacts(
    research_dir: Path, artifacts: Sequence[Mapping[str, Any]]
) -> list[str]:
    failures: list[str] = []
    for entry in artifacts:
        path = _entry_path(research_dir, entry)
        if not path.is_file():
            failures.append(f"missing:{entry.get('path')}")
            continue
        if entry.get("sha256") and _sha256_file(path) != str(entry["sha256"]):
            failures.append(f"changed:{entry.get('path')}")
    return failures


# ---------------------------------------------------------------------------
# default component hooks (shared exporter / validator / document writer)


def default_export(context: RunContext) -> Mapping[str, Any]:
    """Write the standard Summary/Annual research outputs only."""

    from backtest_lab.full_archive import export as export_module

    return export_module.build_standard_research(
        context.db_path,
        context.research_dir,
        comparison=False,
        periods=False,
    )


def default_validate(context: RunContext) -> Mapping[str, Any]:
    """Run the shared mandatory database/accounting validation."""

    from backtest_lab.full_archive import validation as validation_module

    return validation_module.validate_run_database(
        context.db_path,
        expected_cases=context.marker.get("counts", {}).get("cases"),
    )


def write_research_documents(
    research_dir: str | os.PathLike[str],
    *,
    manifest: Mapping[str, Any],
    verification: Mapping[str, Any],
) -> Mapping[str, Any]:
    """Write manifest/verification through the shared writer.

    Research artifacts live under ``research/`` while the Run database is a
    sibling of that directory.  The common writer normalises relative paths
    against ``research/``, so the database entry is removed for the write and
    re-inserted into the final manifest afterwards.  Catalog resolution already
    accepts the run-root-relative ``research.sqlite`` path.
    """

    from backtest_lab.full_archive import manifest as manifest_module

    base = Path(research_dir)
    document = dict(manifest)
    entries = [
        dict(entry) for entry in document.get("artifacts") or () if isinstance(entry, Mapping)
    ]
    external = [
        entry for entry in entries if str(entry.get("kind")) == "run_database"
    ]
    if external:
        document["artifacts"] = [
            entry for entry in entries if str(entry.get("kind")) != "run_database"
        ]
    written = manifest_module.write_documents(
        base, manifest=document, verification=verification
    )
    if external:
        path = base / "manifest.json"
        final = _read_json(path, label="manifest")
        final["artifacts"] = [*external, *list(final.get("artifacts") or ())]
        _write_json(path, final)
    return written


def default_document(
    context: RunContext,
    export_payload: Mapping[str, Any],
    validation_payload: Mapping[str, Any],
) -> Mapping[str, Any]:
    """Build and atomically write the common manifest/verification pair."""

    from backtest_lab.full_archive import manifest as manifest_module

    spec = context.marker.get("_document_spec") or {}
    documents = DocumentSpec(**spec) if spec else DocumentSpec()
    verification = manifest_module.build_verification(
        run_id=context.run_id,
        run_key=context.run_key,
        status=str(validation_payload.get("status") or "fail"),
        checks=list(validation_payload.get("checks") or ()),
        summary=dict(validation_payload.get("summary") or {}),
        extra=dict(documents.verification_extra),
    )
    artifacts = [
        dict(entry) for entry in context.marker["stages"][STAGE_EXPORT]["artifacts"]
    ]
    artifacts.insert(0, _database_entry(context.db_path))
    manifest = manifest_module.build_manifest(
        run_id=context.run_id,
        run_key=context.run_key,
        strategy_id=context.request.strategy_id,
        revision=context.request.revision,
        profile=context.request.profile,
        status=(
            STATUS_COMPLETED
            if context.marker.get("_finalize")
            else STATUS_STAGED
        ),
        archived=bool(context.marker.get("_finalize")),
        created_at_utc=str(context.marker.get("created_at_utc") or _utc_now()),
        execution=dict(documents.execution),
        inputs=dict(documents.inputs),
        lineage=documents.lineage,
        cases=documents.cases,
        analysis_rules=documents.analysis_rules,
        artifacts=artifacts,
        verification=verification,
        limitations=[
            *documents.limitations,
            *(str(item) for item in export_payload.get("limitations") or ()),
        ],
        extra=dict(documents.extra),
    )
    written = write_research_documents(
        context.research_dir, manifest=manifest, verification=verification
    )
    return {"manifest": manifest, "verification": verification, "written": written}


def _document_hook(execution: RunExecution) -> DocumentHook:
    if execution.document is not None:
        return execution.document
    return default_document


def _export_hook(execution: RunExecution) -> RunHook:
    return execution.export or default_export


def _validate_hook(execution: RunExecution) -> RunHook:
    return execution.validate or default_validate


def _document_spec_payload(spec: DocumentSpec) -> dict[str, Any]:
    return {
        "execution": dict(spec.execution),
        "inputs": dict(spec.inputs),
        "lineage": None if spec.lineage is None else dict(spec.lineage),
        "cases": None if spec.cases is None else dict(spec.cases),
        "analysis_rules": (
            None if spec.analysis_rules is None else dict(spec.analysis_rules)
        ),
        "limitations": [str(item) for item in spec.limitations],
        "extra": dict(spec.extra),
        "verification_extra": dict(spec.verification_extra),
    }


# ---------------------------------------------------------------------------
# staging discovery / creation


def _staging_candidates(run_root: Path, run_id: str) -> list[Path]:
    base = run_root / f".{run_id}.native-staging"
    return [base, *[base.with_name(base.name + f"-r{index}") for index in range(2, 100)]]


def _locate_staging(
    run_root: Path, run_id: str, fingerprint: str
) -> tuple[Path | None, dict[str, Any] | None]:
    """Find a same-fingerprint durable stage; reject same-id/other-input stages."""

    for candidate in _staging_candidates(run_root, run_id):
        if not candidate.exists():
            continue
        if not candidate.is_dir():
            raise RunConflictError(
                f"staging path exists and is not a directory: {candidate}"
            )
        marker = native_pipeline._read_marker(candidate)
        if marker is None:
            if any(candidate.iterdir()):
                continue
            continue
        if marker.get("run_id") != run_id:
            continue
        if marker.get("fingerprint") != fingerprint:
            continue
        return candidate, marker
    return None, None


def _new_staging(run_root: Path, run_id: str) -> Path:
    run_root.mkdir(parents=True, exist_ok=True)
    for candidate in _staging_candidates(run_root, run_id):
        if not candidate.exists():
            candidate.mkdir(parents=True, exist_ok=False)
            return candidate
        if candidate.is_dir() and not any(candidate.iterdir()):
            return candidate
    raise RunConflictError(
        f"no unused durable staging directory remains for {run_id}"
    )


def _initial_marker(
    request: RunRequest,
    *,
    run_id: str,
    run_key: str,
    fingerprint: str,
    final_dir: Path,
    execution: RunExecution,
) -> dict[str, Any]:
    marker: dict[str, Any] = {
        "schema_version": request.schema_version,
        "contract_version": request.contract_version,
        "builder": BUILDER,
        "builder_version": BUILDER_VERSION,
        "job_id": f"backtest-lab-{request.strategy_id}-{request.revision}",
        "run_id": run_id,
        "run_key": run_key,
        "fingerprint": fingerprint,
        "status": STATUS_BUILDING,
        "created_at_utc": _utc_now(),
        "final_dir": str(final_dir),
        "published": False,
        "official": False,
        "archived": False,
        "publication": {"status": "withheld", "pages": False, "deploy": False},
        "integration": {
            "catalog_registration": "pending",
            "report_preview": "not_run",
            "official_promotion": "withheld",
        },
        "stages": {},
        "_finalize": False,
    }
    reserved = {
        "schema_version",
        "contract_version",
        "builder",
        "builder_version",
        "run_id",
        "run_key",
        "fingerprint",
        "status",
        "created_at_utc",
        "final_dir",
        "stages",
        "database",
        "manifest",
        "verification",
        "archived",
        "catalog",
        "integration",
        "published",
        "official",
        "publication",
    }
    marker.update(
        {
            key: value
            for key, value in execution.marker.items()
            if key not in reserved
        }
    )
    return marker


# ---------------------------------------------------------------------------
# stage helpers


def _case_set(execution: RunExecution, result: ExecutionResult) -> tuple[str, ...]:
    case_ids = tuple(str(item) for item in result.case_ids)
    if not case_ids:
        raise RunVerificationError("execution returned no cases")
    if len(set(case_ids)) != len(case_ids):
        raise RunVerificationError("execution returned duplicate case ids")
    expected = result.expected_cases or execution.expected_cases
    if expected is not None and len(case_ids) != expected:
        raise RunVerificationError(
            f"executed {len(case_ids)} cases, expected {expected}"
        )
    return case_ids


def _execute_stage(
    context: RunContext, execution: RunExecution
) -> None:
    writer = context.writer
    result = execution.run(context)
    if not isinstance(result, ExecutionResult):
        raise RunVerificationError(
            "execution hook must return runner.ExecutionResult"
        )
    case_ids = _case_set(execution, result)
    if result.marker:
        context.marker.update(dict(result.marker))
    writer.finish()
    if not context.db_path.is_file():
        raise RunVerificationError("RunWriter did not produce research.sqlite")
    context.marker["case_ids"] = list(case_ids)
    context.marker["counts"] = {"cases": len(case_ids)}


def _export_stage(context: RunContext, hook: RunHook) -> None:
    research = context.research_dir
    if research.exists():
        # A failed export may leave partial files; staging is disposable.
        shutil.rmtree(research)
    research.mkdir(parents=True, exist_ok=False)
    payload = hook(context)
    if not isinstance(payload, Mapping):
        raise RunVerificationError("export hook must return a mapping")
    status = str(payload.get("status") or "completed")
    if status not in {"completed", "partial"}:
        raise RunVerificationError(f"export did not complete: {status}")
    artifacts = _normalise_artifacts(research, payload)
    if not artifacts:
        raise RunVerificationError("export produced no research artifacts")
    context.marker["stages"][STAGE_EXPORT]["artifacts"] = artifacts
    context.marker["stages"][STAGE_EXPORT]["export_status"] = status
    context.marker["stages"][STAGE_EXPORT]["limitations"] = [
        str(item) for item in payload.get("limitations") or ()
    ]


def _validate_stage(context: RunContext, hook: RunHook) -> None:
    common = default_validate(context)
    payload = common if hook is default_validate else hook(context)
    if hook is not default_validate and isinstance(payload, Mapping):
        payload = dict(payload)
        checks = list(common.get("checks") or ()) + list(payload.get("checks") or ())
        payload["checks"] = checks
        payload["status"] = (
            "pass" if common.get("status") == "pass"
            and payload.get("status") == "pass"
            and all(isinstance(check, Mapping) and check.get("status") in ("pass", "not_applicable") for check in checks)
            else "fail"
        )
        payload["counts"] = {"checks": len(checks)}
        payload["counts"].update({
            status: sum(check.get("status") == status for check in checks if isinstance(check, Mapping))
            for status in ("pass", "fail", "not_applicable")
        })
        payload["limitations"] = list(common.get("limitations") or ()) + list(
            payload.get("limitations") or ()
        )
    if not isinstance(payload, Mapping):
        raise RunVerificationError("validator hook must return a mapping")
    status = str(payload.get("status") or "fail")
    context.marker["stages"][STAGE_VALIDATE]["verification_status"] = status
    context.marker["stages"][STAGE_VALIDATE]["checks"] = list(
        payload.get("checks") or ()
    )
    context.marker["stages"][STAGE_VALIDATE]["payload"] = (
        native_pipeline._json_safe(payload)
    )
    if payload.get("summary") is not None:
        context.marker["stages"][STAGE_VALIDATE]["summary"] = dict(
            payload.get("summary") or {}
        )
    if status != "pass":
        failures = [
            str(item.get("check_id"))
            for item in payload.get("checks") or ()
            if isinstance(item, Mapping) and item.get("status") == "fail"
        ]
        context.save_marker()
        raise RunVerificationError(
            "Run verification did not pass: " + ", ".join(failures[:10])
        )


def _document_stage(
    context: RunContext, hook: DocumentHook
) -> dict[str, Any]:
    export_payload = {
        "artifacts": context.marker["stages"][STAGE_EXPORT]["artifacts"],
        "status": context.marker["stages"][STAGE_EXPORT].get("export_status"),
        "limitations": context.marker["stages"][STAGE_EXPORT].get("limitations", ()),
    }
    validation_stage = context.marker["stages"][STAGE_VALIDATE]
    validation_payload = dict(validation_stage.get("payload") or {})
    validation_payload.setdefault(
        "status", validation_stage.get("verification_status")
    )
    validation_payload.setdefault("checks", validation_stage.get("checks", ()))
    if "summary" not in validation_payload:
        validation_payload["summary"] = validation_stage.get("summary", {})
    payload = hook(context, export_payload, validation_payload)
    if not isinstance(payload, Mapping):
        raise RunVerificationError("document hook must return a mapping")
    verification = payload.get("verification")
    manifest = payload.get("manifest")
    if not isinstance(verification, Mapping) or not isinstance(manifest, Mapping):
        raise RunVerificationError(
            "document hook must return manifest and verification mappings"
        )
    manifest_path = context.research_dir / "manifest.json"
    verification_path = context.research_dir / "verification.json"
    for path in (manifest_path, verification_path):
        if not path.is_file():
            raise RunVerificationError(f"document hook did not write {path.name}")
    if str(verification.get("status")) != "pass":
        raise RunVerificationError("documented verification status is not pass")
    context.marker["stages"][STAGE_DOCUMENT].update(
        {
            "manifest": {
                "path": "research/manifest.json",
                "sha256": _sha256_file(manifest_path),
            },
            "verification": {
                "path": "research/verification.json",
                "sha256": _sha256_file(verification_path),
            },
        }
    )
    context.marker["manifest"] = context.marker["stages"][STAGE_DOCUMENT]["manifest"]
    context.marker["verification"] = context.marker["stages"][STAGE_DOCUMENT][
        "verification"
    ]
    context.marker["status"] = STATUS_STAGED
    return {"manifest": manifest, "verification": verification}


def _stage_is_executed(context: RunContext) -> bool:
    stage = _stage(context.marker, STAGE_EXECUTE)
    if stage.get("status") != _STAGE_COMPLETED:
        return False
    database = stage.get("database") or {}
    return (
        context.db_path.is_file()
        and bool(database.get("sha256"))
        and _sha256_file(context.db_path) == str(database["sha256"])
    )


def _invalidate_stages(marker: dict[str, Any], start: str) -> None:
    stages = marker.setdefault("stages", {})
    for name in STAGE_ORDER[STAGE_ORDER.index(start):]:
        stages.pop(name, None)
    for key in ("database", "manifest", "verification", "catalog", "catalog_manifest"):
        marker.pop(key, None)
    marker["status"] = STATUS_BUILDING
    marker["archived"] = False



def _stage_is_exported(context: RunContext) -> bool:
    stage = _stage(context.marker, STAGE_EXPORT)
    if stage.get("status") != _STAGE_COMPLETED:
        return False
    artifacts = stage.get("artifacts") or ()
    return bool(artifacts) and not _verify_artifacts(context.research_dir, artifacts)


def _stage_is_validated(context: RunContext) -> bool:
    stage = _stage(context.marker, STAGE_VALIDATE)
    return (
        stage.get("status") == _STAGE_COMPLETED
        and stage.get("verification_status") == "pass"
    )


def _stage_is_documented(context: RunContext) -> bool:
    stage = _stage(context.marker, STAGE_DOCUMENT)
    if stage.get("status") != _STAGE_COMPLETED:
        return False
    if bool(stage.get("finalize")) != bool(context.marker.get("_finalize")):
        return False
    for key, relative in (
        ("manifest", "research/manifest.json"),
        ("verification", "research/verification.json"),
    ):
        entry = stage.get(key) or {}
        path = context.workspace / relative
        if not path.is_file() or _sha256_file(path) != str(
            entry.get("sha256") or ""
        ):
            return False
    return True


# ---------------------------------------------------------------------------
# public lifecycle entry point


def run_full(
    request: RunRequest,
    execution: RunExecution,
    *,
    export_hook: RunHook | None = None,
    validate_hook: RunHook | None = None,
    document_hook: DocumentHook | None = None,
    catalog_path: str | os.PathLike[str] | None = None,
    register: bool = True,
    finalize: bool = True,
    resume: bool = True,
    settings_overrides: Mapping[str, Any] | None = None,
) -> RunResult:
    """Execute, verify, archive and optionally register one FULL Run.

    Re-invoking with the same request/fingerprint resumes at the first
    incomplete or failed stage; completed stages are hash-verified and never
    recomputed.  A completed final archive is returned unchanged (registration
    is retried only if it previously failed).  ``register=False`` is the
    development/fixture path and leaves the Run staged or archived without a
    Catalog entry.  Promotion/publication is never performed here.
    """

    if not execution.fingerprint:
        raise RunError("execution.fingerprint is required for stage resume")
    if request.requested_run_id is not None and (
        not request.requested_run_id.isascii()
        or not native_pipeline.RUN_ID_PATTERN.fullmatch(request.requested_run_id)
    ):
        raise RunConflictError("run id must match YYYYMMDD-NNNN")
    run_root = request.run_root.resolve()
    run_root.mkdir(parents=True, exist_ok=True)

    # Resolve identity before touching any data: an explicitly requested id
    # must map to exactly one run (new, staging resume, or immutable archive).
    existing_staging: Path | None = None
    existing_marker: dict[str, Any] | None = None
    if request.requested_run_id:
        candidates = [
            run_root / request.requested_run_id,
            *_staging_candidates(run_root, request.requested_run_id),
        ]
        final_candidate = candidates[0]
        if any(candidate.resolve().parent != run_root for candidate in candidates):
            raise RunConflictError("run path escapes the run root")
        if final_candidate.exists():
            result = _resume_completed(
                request,
                execution,
                final_candidate,
                catalog_path=catalog_path,
                register=register,
                resume=resume,
                settings_overrides=settings_overrides,
            )
            if result is not None:
                return result
            raise RunConflictError(
                "existing run directory has no readable Runner lifecycle "
                f"marker; refusing to recompute or overwrite it: {final_candidate}"
            )
        existing_staging, existing_marker = _locate_staging(
            run_root, request.requested_run_id, execution.fingerprint
        )
        if existing_staging is None:
            if any(
                candidate.exists()
                for candidate in _staging_candidates(
                    run_root, request.requested_run_id
                )
            ):
                raise RunConflictError(
                    f"staging for {request.requested_run_id} exists with a "
                    "different input fingerprint; use a new run id"
                )
    else:
        # Auto-resume an interrupted run with the same input fingerprint.
        for candidate in sorted(run_root.iterdir()):
            if not candidate.is_dir() or not candidate.name.startswith("."):
                continue
            marker = native_pipeline._read_marker(candidate)
            if (
                marker
                and marker.get("fingerprint") == execution.fingerprint
                and marker.get("run_key", "").startswith(
                    f"{request.strategy_id}/{request.revision}/"
                )
            ):
                existing_staging, existing_marker = candidate, marker
                break

    if existing_staging is not None and existing_marker is not None:
        run_id = str(existing_marker["run_id"])
        run_key = str(existing_marker["run_key"])
        staging_dir = existing_staging
        marker = existing_marker
    else:
        run_id = native_pipeline.allocate_run_id(
            requested=request.requested_run_id,
            run_root=run_root,
        )
        run_key = _run_key(request, run_id)
        staging_dir = _new_staging(run_root, run_id)
        marker = _initial_marker(
            request,
            run_id=run_id,
            run_key=run_key,
            fingerprint=execution.fingerprint,
            final_dir=run_root / run_id,
            execution=execution,
        )
        native_pipeline._write_marker(staging_dir, marker)

    final_dir = Path(str(marker.get("final_dir") or run_root / run_id))
    if final_dir.exists():
        raise RunConflictError(f"refusing to overwrite existing run: {final_dir}")

    marker["_finalize"] = bool(finalize)
    marker["_document_spec"] = _document_spec_payload(execution.documents)
    if settings_overrides is not None:
        marker["_settings_overrides"] = dict(settings_overrides)
    else:
        marker.setdefault("_settings_overrides", {})
    marker["integration"]["catalog_registration"] = (
        "required" if finalize and register else "skipped"
    )
    marker["status"] = marker.get("status") or STATUS_BUILDING
    native_pipeline._write_marker(staging_dir, marker)

    context = RunContext(
        request=request,
        run_id=run_id,
        run_key=run_key,
        workspace=staging_dir,
        db_path=staging_dir / "research.sqlite",
        research_dir=staging_dir / "research",
        writer=None,  # type: ignore[arg-type] - set in the execute stage
        marker=marker,
    )
    export_hook = export_hook or _export_hook(execution)
    validate_hook = validate_hook or _validate_hook(execution)
    document_hook = document_hook or _document_hook(execution)
    resumed = bool(existing_staging is not None and existing_marker is not None)

    try:
        failed_validation = _stage(marker, STAGE_VALIDATE)
        if failed_validation.get("status") == _STAGE_FAILED and failed_validation.get("verification_status") == "fail":
            raise RunConflictError("verification found an invalid result; use a new run id")
        if not (resume and _stage_is_executed(context)):
            _invalidate_stages(marker, STAGE_EXECUTE)
            context.save_marker()
            _reset_execute_artifacts(staging_dir)
            context.writer = native.RunWriter(context.db_path)
            _set_stage(marker, STAGE_EXECUTE, _STAGE_RUNNING)
            context.save_marker()
            try:
                _execute_stage(context, execution)
            except Exception:
                try:
                    context.writer.abort()
                except Exception:  # noqa: BLE001 - keep the original failure
                    pass
                raise
            _set_stage(
                marker,
                STAGE_EXECUTE,
                _STAGE_COMPLETED,
                database=_database_entry(context.db_path),
                case_ids=list(marker.get("case_ids") or ()),
            )
            context.save_marker()
        else:
            resumed = True
            marker["case_ids"] = list(
                _stage(marker, STAGE_EXECUTE).get("case_ids") or ()
            )
            marker["counts"] = {"cases": len(marker["case_ids"])}
            context.save_marker()

        if not (resume and _stage_is_exported(context)):
            _invalidate_stages(marker, STAGE_EXPORT)
            _set_stage(marker, STAGE_EXPORT, _STAGE_RUNNING)
            context.save_marker()
            _export_stage(context, export_hook)
            _set_stage(marker, STAGE_EXPORT, _STAGE_COMPLETED)
            context.save_marker()
        else:
            resumed = True

        if not (resume and _stage_is_validated(context)):
            _set_stage(marker, STAGE_VALIDATE, _STAGE_RUNNING)
            context.save_marker()
            _validate_stage(context, validate_hook)
            if not _stage_is_executed(context):
                _set_stage(marker, STAGE_VALIDATE, _STAGE_FAILED, verification_status="fail")
                context.save_marker()
                raise RunVerificationError("research.sqlite changed after execution; use a new run id")
            _set_stage(marker, STAGE_VALIDATE, _STAGE_COMPLETED)
            context.save_marker()
        else:
            resumed = True

        if not (resume and _stage_is_documented(context)):
            _set_stage(marker, STAGE_DOCUMENT, _STAGE_RUNNING)
            context.save_marker()
            _document_stage(context, document_hook)
            _set_stage(
                marker,
                STAGE_DOCUMENT,
                _STAGE_COMPLETED,
                finalize=bool(finalize),
            )
            context.save_marker()
        else:
            resumed = True
        if not _stage_is_executed(context):
            _set_stage(marker, STAGE_VALIDATE, _STAGE_FAILED, verification_status="fail")
            context.save_marker()
            raise RunVerificationError("research.sqlite changed after validation; use a new run id")


        if not finalize:
            marker["status"] = STATUS_STAGED
            marker["archived"] = False
            native_pipeline._write_marker(staging_dir, marker)
            return _result(context, marker, archived=False, resumed=resumed)

        if not (resume and _stage(marker, STAGE_FINALIZE).get("status") == _STAGE_COMPLETED):
            _set_stage(marker, STAGE_FINALIZE, _STAGE_RUNNING)
            context.save_marker()
            _finalize_stage(context, final_dir)
            context = _with_workspace(context, final_dir)
            _set_stage(marker, STAGE_FINALIZE, _STAGE_COMPLETED)
            context.save_marker()
        else:
            resumed = True

        if finalize and register:
            if _stage(marker, STAGE_REGISTER).get("status") != _STAGE_COMPLETED:
                _register_stage(
                    request,
                    context,
                    final_dir,
                    catalog_path=catalog_path,
                    settings_overrides=(
                        settings_overrides
                        if settings_overrides is not None
                        else marker.get("_settings_overrides")
                    ),
                    manifest=marker,
                    resumed=resumed,
                )
            else:
                resumed = True

        return _result(
            _with_workspace(context, final_dir),
            native_pipeline._read_marker(final_dir) or marker,
            archived=True,
            resumed=resumed,
        )
    except Exception as exc:
        if isinstance(exc, (RunVerificationError, RunConflictError, RunImmutabilityError)):
            _mark_stage_failure(staging_dir, marker, exc)
        else:
            _mark_stage_failure(staging_dir, marker, exc)
        raise


def _reset_execute_artifacts(staging_dir: Path) -> None:
    (staging_dir / "research.sqlite").unlink(missing_ok=True)
    for temp in staging_dir.glob(".research.sqlite.tmp-*"):
        temp.unlink(missing_ok=True)
    research = staging_dir / "research"
    if research.exists():
        shutil.rmtree(research)
    snapshot = staging_dir / "source_snapshot"
    if snapshot.exists():
        shutil.rmtree(snapshot)


def _mark_stage_failure(
    staging_dir: Path, marker: Mapping[str, Any], error: BaseException
) -> None:
    """Persist a failed stage without touching a completed archive."""

    try:
        current = native_pipeline._read_marker(staging_dir) or dict(marker)
        if current.get("status") == STATUS_COMPLETED:
            return
        stages = current.setdefault("stages", {})
        for name in STAGE_ORDER:
            stage = dict(stages.get(name) or {})
            if stage.get("status") == _STAGE_RUNNING:
                stage["status"] = _STAGE_FAILED
                stage["error"] = str(error)[:700]
                stage["finished_at_utc"] = _utc_now()
                stages[name] = stage
        current["status"] = STATUS_FAILED
        current["failed_at_utc"] = _utc_now()
        current["error"] = f"{type(error).__name__}: {error}"[:700]
        current["published"] = False
        native_pipeline._write_marker(staging_dir, current)
    except Exception:  # pragma: no cover - never mask the original failure
        pass


def _finalize_stage(context: RunContext, final_dir: Path) -> None:
    manifest_path = context.research_dir / "manifest.json"
    manifest = _read_json(manifest_path, label="staged manifest")
    stable = context.workspace / "catalog-manifest.json"
    shutil.copyfile(manifest_path, stable)
    context.marker["catalog_manifest"] = {
        "path": "catalog-manifest.json",
        "sha256": _sha256_file(stable),
    }
    context.marker["manifest"] = {
        "path": "research/manifest.json",
        "sha256": _sha256_file(manifest_path),
    }
    context.marker["status"] = STATUS_COMPLETED
    context.save_marker()
    try:
        native_pipeline._finalize_archive(
            context.workspace, final_dir, context.marker
        )
    except Exception as exc:  # noqa: BLE001 - the rename is required
        _mark_archive_catalog_failed(context.workspace, manifest, exc)
        raise


def _register_stage(
    request: RunRequest,
    context: RunContext,
    run_dir: Path,
    *,
    catalog_path: str | os.PathLike[str] | None,
    settings_overrides: Mapping[str, Any] | None,
    manifest: Mapping[str, Any],
    resumed: bool,
) -> dict[str, Any]:
    manifest_path = run_dir / "research" / "manifest.json"
    current_manifest = _read_json(manifest_path, label="archive manifest")
    target = (
        Path(catalog_path).resolve()
        if catalog_path is not None
        else DEFAULT_CATALOG_PATH.resolve()
    )
    stable_marker = native_pipeline._read_marker(run_dir) or {}
    try:
        registration = catalog_module.register_archive(
            target,
            run_dir,
            strategy_id=request.strategy_id,
            revision=request.revision,
            strategy_name=request.strategy_name,
            strategy_description=request.strategy_description,
            purpose=request.purpose,
            spec_path=request.spec_path,
            revision_purpose=request.revision_purpose,
            settings_overrides=settings_overrides,
            started_at_utc=stable_marker.get("created_at_utc"),
            finished_at_utc=stable_marker.get("completed_at_utc"),
        )
    except Exception as exc:  # noqa: BLE001 - registration is required
        _mark_archive_catalog_failed(run_dir, current_manifest, exc)
        raise RunCatalogError(
            "Catalog registration failed after local finalization; the archive "
            "stays blocked and can be recovered with recover_registration()"
        ) from exc
    _write_catalog_evidence(run_dir, registration)
    marker = native_pipeline._read_marker(run_dir) or dict(manifest)
    marker.update(
        {
            "status": STATUS_COMPLETED,
            "archived": True,
            "catalog": dict(registration),
            "integration": {
                **dict(marker.get("integration") or {}),
                "catalog_registration": "registered",
                "catalog": dict(registration),
            },
        }
    )
    _set_stage(marker, STAGE_REGISTER, _STAGE_COMPLETED, registration=dict(registration))
    marker["stages"][STAGE_FINALIZE] = {
        **_stage(marker, STAGE_FINALIZE),
        "status": _STAGE_COMPLETED,
    }
    marker["manifest"] = {
        "path": "research/manifest.json",
        "sha256": _sha256_file(manifest_path),
    }
    native_pipeline._write_marker(run_dir, marker)
    return dict(registration)


def _with_workspace(context: RunContext, workspace: Path) -> RunContext:
    return RunContext(
        request=context.request,
        run_id=context.run_id,
        run_key=context.run_key,
        workspace=workspace,
        db_path=workspace / "research.sqlite",
        research_dir=workspace / "research",
        writer=context.writer,
        marker=context.marker,
    )


def _result(
    context: RunContext,
    marker: Mapping[str, Any],
    *,
    archived: bool,
    resumed: bool,
) -> RunResult:
    verification = _read_json(
        context.research_dir / "verification.json", label="verification"
    )
    manifest = _read_json(
        context.research_dir / "manifest.json", label="manifest"
    )
    export_stage = _stage(marker, STAGE_EXPORT)
    return RunResult(
        status=str(marker.get("status") or (STATUS_COMPLETED if archived else STATUS_STAGED)),
        run_id=context.run_id,
        run_key=context.run_key,
        staging_dir=None if archived else context.workspace,
        final_dir=context.workspace if archived else None,
        database=context.db_path,
        research_dir=context.research_dir,
        case_ids=tuple(str(item) for item in marker.get("case_ids") or ()),
        artifacts={
            "database": str(context.db_path),
            "research_dir": str(context.research_dir),
            "files": [str(entry.get("path")) for entry in export_stage.get("artifacts") or ()],
        },
        verification=verification,
        manifest=manifest,
        archived=archived,
        catalog=(
            dict(marker.get("catalog") or {})
            if marker.get("catalog")
            else None
        ),
        resumed=resumed,
    )


# ---------------------------------------------------------------------------
# immutable archive / registration recovery


def _verify_archive_evidence(run_dir: Path, marker: Mapping[str, Any]) -> None:
    database = marker.get("database") or _stage(marker, STAGE_EXECUTE).get("database") or {}
    db_path = run_dir / "research.sqlite"
    if not db_path.is_file():
        raise RunImmutabilityError(f"completed archive is missing {db_path}")
    if database.get("sha256") and _sha256_file(db_path) != str(database["sha256"]):
        raise RunImmutabilityError(
            "completed archive research.sqlite differs from its recorded hash"
        )
    manifest = run_dir / "research" / "manifest.json"
    verification = run_dir / "research" / "verification.json"
    for path, key in ((manifest, "manifest"), (verification, "verification")):
        if not path.is_file():
            raise RunImmutabilityError(f"completed archive is missing {path.name}")
        entry = marker.get(key) or _stage(marker, STAGE_DOCUMENT).get(key) or {}
        if entry.get("sha256") and _sha256_file(path) != str(entry["sha256"]):
            raise RunImmutabilityError(
                f"completed archive {path.name} differs from its recorded hash"
            )


def _resume_completed(
    request: RunRequest,
    execution: RunExecution,
    final_dir: Path,
    *,
    catalog_path: str | os.PathLike[str] | None,
    register: bool,
    resume: bool,
    settings_overrides: Mapping[str, Any] | None = None,
) -> RunResult | None:
    marker = native_pipeline._read_marker(final_dir)
    if marker is None:
        return None
    if marker.get("fingerprint") != execution.fingerprint:
        raise RunConflictError(
            f"run id {final_dir.name} already exists with a different input "
            "fingerprint; use a new run id"
        )
    _verify_archive_evidence(final_dir, marker)
    if not resume:
        raise RunConflictError(
            f"completed run already exists and resume is disabled: {final_dir}"
        )
    registration = _stage(marker, STAGE_REGISTER)
    already_registered = (
        registration.get("status") == _STAGE_COMPLETED
        or (
            str(marker.get("status")) == STATUS_COMPLETED
            and str((marker.get("catalog") or {}).get("status")) == "registered"
        )
    )
    if register and not already_registered:
        effective_overrides = (
            settings_overrides
            if settings_overrides is not None
            else marker.get("_settings_overrides")
        )
        context = RunContext(
            request=request,
            run_id=str(marker.get("run_id") or final_dir.name),
            run_key=str(marker.get("run_key") or ""),
            workspace=final_dir,
            db_path=final_dir / "research.sqlite",
            research_dir=final_dir / "research",
            writer=None,  # type: ignore[arg-type]
            marker=marker,
        )
        _register_stage(
            request,
            context,
            final_dir,
            catalog_path=catalog_path,
            settings_overrides=effective_overrides,
            manifest=marker,
            resumed=True,
        )
        marker = native_pipeline._read_marker(final_dir) or marker
    context = RunContext(
        request=request,
        run_id=str(marker.get("run_id") or final_dir.name),
        run_key=str(marker.get("run_key") or ""),
        workspace=final_dir,
        db_path=final_dir / "research.sqlite",
        research_dir=final_dir / "research",
        writer=None,  # type: ignore[arg-type]
        marker=marker,
    )
    return _result(context, marker, archived=True, resumed=True)


def recover_registration(
    run_dir: str | os.PathLike[str],
    catalog_path: str | os.PathLike[str] | None = None,
    *,
    strategy_id: str,
    revision: str,
    purpose: str | None = None,
    spec_path: str | None = None,
    revision_purpose: str | None = None,
    strategy_name: str | None = None,
    strategy_description: str | None = None,
    settings_overrides: Mapping[str, Any] | None = None,
    validator: Callable[[Path], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Re-register one blocked completed archive with the shared registrar.

    The archive evidence is verified before the shared Catalog registrar is
    called. Repeated calls are safe for the same registration.
    """

    final = Path(run_dir).resolve()
    research = final / "research"
    database = final / "research.sqlite"
    manifest_path = research / "manifest.json"
    marker = native_pipeline._read_marker(final) or {}
    if not database.is_file() or not manifest_path.is_file():
        raise RunCatalogError(f"archive is incomplete and cannot be recovered: {final}")
    current = _read_json(manifest_path, label="archive manifest")
    integration = marker.get("integration") or {}
    _verify_archive_evidence(final, marker)
    if (
        str(current.get("status")) != STATUS_COMPLETED
        or str(integration.get("catalog_registration")) not in {"required", "failed", "registered"}
        or _stage(marker, STAGE_FINALIZE).get("status") != _STAGE_COMPLETED
    ):
        raise RunCatalogError(
            "archive is not a recoverable completed Run with a required "
            f"Catalog registration (status={current.get('status')!r}, "
            f"catalog={integration.get('catalog_registration')!r})"
        )
    if validator is not None:
        result = validator(database)
        if str(result.get("status")) != "pass":
            raise RunCatalogError(
                "archive verification did not pass; Catalog recovery is refused"
            )
    request = RunRequest(
        strategy_id=strategy_id,
        revision=revision,
        run_root=final.parent,
        purpose=purpose,
        spec_path=spec_path,
        revision_purpose=revision_purpose,
        strategy_name=strategy_name,
        strategy_description=strategy_description,
    )
    marker.setdefault("run_id", final.name)
    marker.setdefault("run_key", _run_key(request, final.name))
    effective_overrides = (
        settings_overrides
        if settings_overrides is not None
        else marker.get("_settings_overrides")
    )
    context = RunContext(
        request=request,
        run_id=str(marker["run_id"]),
        run_key=str(marker["run_key"]),
        workspace=final,
        db_path=database,
        research_dir=research,
        writer=None,  # type: ignore[arg-type]
        marker=marker,
    )
    return _register_stage(
        request,
        context,
        final,
        catalog_path=catalog_path,
        settings_overrides=effective_overrides,
        manifest=marker,
        resumed=True,
    )


def _write_catalog_evidence(
    run_dir: str | os.PathLike[str], registration: Mapping[str, Any]
) -> Path:
    path = Path(run_dir) / "catalog-registration.json"
    _write_json(path, registration)
    return path


def _mark_archive_catalog_failed(
    run_dir: str | os.PathLike[str],
    manifest: Mapping[str, Any],
    error: BaseException,
) -> None:
    """Mark an archived Run blocked when finalization/registration failed."""

    target = Path(run_dir)
    manifest_path = target / "research" / "manifest.json"
    _write_json(
        target / "catalog-registration.json",
        {
            "status": "failed",
            "error": f"{type(error).__name__}: {error}"[:700],
            "archive": str(target.resolve()),
            "recovery": {
                "function": (
                    "backtest_lab.full_archive.runner.recover_registration"
                ),
                "instruction": "verify the archive and retry Catalog registration",
            },
            "recorded_at_utc": _utc_now(),
        },
    )
    marker = native_pipeline._read_marker(target) or {}
    marker.update(
        {
            "status": STATUS_FAILED,
            "archived": target.name == str(marker.get("run_id")),
            "catalog": {
                "status": "failed",
                "error": f"{type(error).__name__}: {error}"[:700],
            },
            "integration": {
                **dict(marker.get("integration") or {}),
                "catalog_registration": "failed",
                "error": f"{type(error).__name__}: {error}"[:700],
            },
        }
    )
    native_pipeline._write_marker(target, marker)


def read_stage_state(run_dir: str | os.PathLike[str]) -> dict[str, Any] | None:
    """Return the persisted lifecycle marker for one Run/staging directory."""

    return native_pipeline._read_marker(Path(run_dir))


__all__ = [
    "BUILDER",
    "DEFAULT_CATALOG_PATH",
    "DocumentSpec",
    "ExecutionResult",
    "PROFILE",
    "RunCatalogError",
    "RunConflictError",
    "RunContext",
    "RunError",
    "RunExecution",
    "RunImmutabilityError",
    "RunRequest",
    "RunResult",
    "RunVerificationError",
    "STAGE_ORDER",
    "default_document",
    "default_export",
    "default_validate",
    "read_stage_state",
    "recover_registration",
    "run_full",
    "write_research_documents",
]
