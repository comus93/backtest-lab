"""Shared manifest/verification documents for FULL Run archives (FW-05).

The builders never compute investment results.  They only assemble identity,
environment/input provenance, artifact paths/hashes and verification outcomes
supplied by the caller.  Research-specific metadata is merged through
``extra``.

``write_documents`` is atomic and writes ``verification.json`` first so the
manifest can record its final hash.  ``manifest.json`` is never listed in its
own artifact array.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from datetime import date, datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Any, Mapping, Sequence

__all__ = [
    "CONTRACT_VERSION",
    "SCHEMA_VERSION",
    "MANIFEST_VERSION",
    "build_manifest",
    "build_verification",
    "write_documents",
    "write_research_documents",
    "collect_artifacts",
    "artifact_entry",
]

CONTRACT_VERSION = "2.1"
SCHEMA_VERSION = 3
MANIFEST_VERSION = 1

_PROFILE_VALUES = frozenset({"FULL", "LITE"})
_CHECK_STATUSES = frozenset({"pass", "fail", "not_applicable"})
_MANIFEST_CORE_KEYS = frozenset(
    {
        "manifest_version",
        "contract_version",
        "profile",
        "schema_version",
        "run_id",
        "run_key",
        "strategy_id",
        "revision",
        "mode",
        "status",
        "archived",
        "created_at_utc",
        "artifacts",
        "verification",
    }
)
_VERIFICATION_CORE_KEYS = frozenset(
    {"contract_version", "run_id", "run_key", "status", "checks"}
)


class ManifestError(ValueError):
    """Raised for inconsistent or unsafe manifest/verification input."""


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _csv_rows(path: Path) -> int:
    with path.open("r", encoding="utf-8", newline="") as handle:
        return max(0, sum(1 for _ in handle) - 1)


def _kind_for(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".csv":
        return "research_csv"
    if suffix == ".json":
        return "document"
    return "artifact"


def _artifact_path(value: str | os.PathLike[str], *, allow_absolute: bool) -> Path:
    raw = os.fspath(value)
    path = Path(raw)
    windows = PureWindowsPath(raw)
    if (
        ".." in path.parts
        or ".." in windows.parts
        or (os.name != "nt" and ("\\" in raw or windows.drive))
        or (bool(windows.drive or windows.root) and not path.is_absolute())
        or (
            not allow_absolute
            and (path.is_absolute() or windows.is_absolute() or windows.drive or windows.root)
        )
    ):
        raise ManifestError(f"unsafe artifact path: {raw}")
    return path


def _inside_root(target: Path, root: Path) -> tuple[Path, Path]:
    try:
        resolved = target.resolve()
        relative = resolved.relative_to(root.resolve())
    except (ValueError, OSError, RuntimeError) as exc:
        raise ManifestError(f"artifact is outside the artifact root: {target}") from exc
    return resolved, relative


def artifact_entry(
    path: str | os.PathLike[str],
    root: str | os.PathLike[str] | None = None,
    *,
    kind: str | None = None,
    rows: int | None = None,
    status: str = "completed",
) -> dict[str, Any]:
    """Describe one existing artifact with its relative path, bytes and hash."""

    target = _artifact_path(path, allow_absolute=True)
    base = Path(root) if root is not None else target.absolute().parent
    target, relative = _inside_root(target, base)
    if not target.is_file():
        raise ManifestError(f"artifact does not exist: {target}")
    if rows is None and target.suffix.lower() == ".csv":
        rows = _csv_rows(target)
    return {
        "path": relative.as_posix(),
        "kind": str(kind or _kind_for(target)),
        "rows": rows,
        "bytes": target.stat().st_size,
        "sha256": _sha256_file(target),
        "status": str(status),
    }


def collect_artifacts(
    root: str | os.PathLike[str],
    *,
    names: Sequence[str] | None = None,
    exclude: Sequence[str] = ("manifest.json",),
) -> list[dict[str, Any]]:
    """Hash the files under ``root`` deterministically.

    ``names`` restricts collection to the given relative paths.  ``exclude``
    defaults to the manifest itself so the returned list can be used directly
    as ``manifest["artifacts"]``.
    """

    base = Path(root)
    if not base.is_dir():
        raise ManifestError(f"artifact root does not exist: {base}")
    excluded = {str(name) for name in exclude}
    if names is not None:
        targets = []
        for name in names:
            target = base / _artifact_path(name, allow_absolute=False)
            _inside_root(target, base)
            if not target.is_file():
                raise ManifestError(f"artifact does not exist: {target}")
            targets.append(target)
    else:
        targets = sorted(path for path in base.rglob("*") if path.is_file())
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for target in targets:
        _, relative_path = _inside_root(target, base)
        relative = relative_path.as_posix()
        if relative in excluded or relative in seen:
            continue
        seen.add(relative)
        entries.append(artifact_entry(target, base))
    return entries


def _normalize_artifact(
    path_value: Any,
    entry: Any,
    root: Path | None,
) -> dict[str, Any]:
    if isinstance(entry, (str, os.PathLike)):
        entry = {"path": str(entry)}
    if not isinstance(entry, Mapping):
        raise ManifestError("artifact entries must be mappings")
    raw_path = entry.get("path", path_value)
    if not raw_path:
        raise ManifestError("artifact entries require a path")
    path = _artifact_path(str(raw_path), allow_absolute=root is not None)
    if root is not None:
        target, relative_path = _inside_root(path if path.is_absolute() else root / path, root)
        relative = relative_path.as_posix() if path.is_absolute() else path.as_posix()
    else:
        relative = path.as_posix()
        target = None
    normalized: dict[str, Any] = {
        str(key): copy.deepcopy(value)
        for key, value in entry.items()
        if str(key) not in {"path", "kind", "rows", "bytes", "sha256", "status"}
    }
    normalized.update(
        {
            "path": relative,
            "kind": str(entry.get("kind") or _kind_for(Path(relative))),
            "rows": entry.get("rows"),
            "bytes": entry.get("bytes"),
            "sha256": entry.get("sha256"),
            "status": str(entry.get("status") or "completed"),
        }
    )
    if normalized["rows"] is not None:
        normalized["rows"] = int(normalized["rows"])
    if target is not None:
        if not target.is_file():
            raise ManifestError(f"artifact does not exist: {target}")
        if normalized["sha256"] is None:
            normalized["sha256"] = _sha256_file(target)
        if normalized["bytes"] is None:
            normalized["bytes"] = target.stat().st_size
        if normalized["rows"] is None and target.suffix.lower() == ".csv":
            normalized["rows"] = _csv_rows(target)
    if normalized["bytes"] is not None:
        normalized["bytes"] = int(normalized["bytes"])
    if not normalized["sha256"]:
        raise ManifestError(
            f"artifact hash is unavailable for {relative}; pass artifacts_root"
        )
    return normalized


def _normalize_artifacts(
    artifacts: Mapping[str, Any] | Sequence[Any] | None,
    root: Path | None,
) -> list[dict[str, Any]]:
    if not artifacts:
        return []
    items: list[tuple[Any, Any]] = []
    if isinstance(artifacts, Mapping):
        for name, entry in artifacts.items():
            items.append((name, entry))
    else:
        for entry in artifacts:
            items.append((None, entry))
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for path_value, entry in items:
        item = _normalize_artifact(path_value, entry, root)
        if item["path"] == "manifest.json":
            continue
        if item["path"] in seen:
            raise ManifestError(f"duplicate artifact path: {item['path']}")
        seen.add(item["path"])
        normalized.append(item)
    return normalized


def _verification_summary(verification: Mapping[str, Any]) -> dict[str, Any]:
    checks = verification.get("checks")
    check_list = list(checks) if isinstance(checks, Sequence) and not isinstance(checks, (str, bytes)) else []
    return {
        "path": "verification.json",
        "status": verification.get("status"),
        "checks": len(check_list),
        "run_id": verification.get("run_id"),
        "contract_version": verification.get("contract_version"),
    }


def _merge_extra(document: dict[str, Any], extra: Mapping[str, Any] | None, reserved: frozenset[str]) -> dict[str, Any]:
    if not extra:
        return document
    conflicts = sorted(reserved.intersection(extra))
    if conflicts:
        raise ManifestError(
            "extra cannot override reserved keys: " + ", ".join(conflicts)
        )
    document.update(copy.deepcopy(dict(extra)))
    return document


def build_manifest(
    *,
    run_id: str,
    run_key: str,
    strategy_id: str,
    revision: str,
    profile: str = "FULL",
    status: str = "staging",
    archived: bool = False,
    created_at_utc: str | None = None,
    execution: Mapping[str, Any] | None = None,
    inputs: Mapping[str, Any] | None = None,
    artifacts: Mapping[str, Any] | Sequence[Any] | None = None,
    verification: Mapping[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
    contract_version: str = CONTRACT_VERSION,
    schema_version: int = SCHEMA_VERSION,
    mode: str | None = None,
    lineage: Mapping[str, Any] | None = None,
    cases: Mapping[str, Any] | None = None,
    analysis_rules: Mapping[str, Any] | None = None,
    limitations: Sequence[str] | None = None,
    artifacts_root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Build a Run manifest document without writing it.

    Required identity, execution/input provenance, artifact descriptors and
    verification outcome are supplied by the caller.  ``extra`` is merged at
    the top level for strategy-specific metadata; it cannot override core
    identity fields.  ``artifacts`` may be the exporter's list of entries or a
    mapping keyed by relative filename.
    """

    if not str(run_id or "").strip():
        raise ManifestError("run_id is required")
    if not str(run_key or "").strip():
        raise ManifestError("run_key is required")
    if profile not in _PROFILE_VALUES:
        raise ManifestError(f"profile must be one of {sorted(_PROFILE_VALUES)}")
    root = Path(artifacts_root) if artifacts_root is not None else None
    normalized_artifacts = _normalize_artifacts(artifacts, root)
    verification_document = dict(verification or {})
    document: dict[str, Any] = {
        "manifest_version": MANIFEST_VERSION,
        "contract_version": str(contract_version),
        "profile": profile,
        "schema_version": int(schema_version),
        "run_id": str(run_id),
        "run_key": str(run_key),
        "strategy_id": str(strategy_id),
        "revision": str(revision),
        "mode": str(mode or profile),
        "status": str(status),
        "archived": bool(archived),
        "created_at_utc": created_at_utc or _utc_now(),
        "lineage": copy.deepcopy(dict(lineage or {})),
        "execution": copy.deepcopy(dict(execution or {})),
        "inputs": copy.deepcopy(dict(inputs or {})),
        "cases": copy.deepcopy(dict(cases or {})),
        "analysis_rules": copy.deepcopy(dict(analysis_rules or {})),
        "artifacts": normalized_artifacts,
        "verification": _verification_summary(verification_document),
        "limitations": list(limitations or ()),
    }
    return _merge_extra(document, extra, _MANIFEST_CORE_KEYS)


def _normalize_check(entry: Mapping[str, Any], index: int) -> dict[str, Any]:
    if not isinstance(entry, Mapping):
        raise ManifestError("verification checks must be mappings")
    check_id = entry.get("check_id") or entry.get("id")
    if not check_id:
        raise ManifestError(f"verification check {index + 1} has no check_id")
    status = entry.get("status")
    if status not in _CHECK_STATUSES:
        passed = entry.get("passed")
        if isinstance(passed, bool):
            status = "pass" if passed else "fail"
        else:
            raise ManifestError(
                f"verification check {check_id!r} has invalid status {status!r}"
            )
    evidence = entry.get("evidence", entry.get("message", entry.get("reason", "")))
    return {
        "check_id": str(check_id),
        "status": str(status),
        "expected": copy.deepcopy(entry.get("expected")),
        "actual": copy.deepcopy(entry.get("actual")),
        "evidence": str(evidence),
    }


def build_verification(
    *,
    run_id: str,
    run_key: str,
    status: str | None = None,
    checks: Sequence[Mapping[str, Any]] = (),
    summary: Mapping[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a verification document from validated/strategy check mappings.

    When any check fails the document status is forced to ``fail`` even if the
    caller passed ``pass``; passing no checks is also a ``fail``.
    """

    normalized = [_normalize_check(entry, index) for index, entry in enumerate(checks)]
    seen: dict[str, int] = {}
    deduplicated: list[dict[str, Any]] = []
    for entry in normalized:
        check_id = entry["check_id"]
        seen[check_id] = seen.get(check_id, 0) + 1
        if seen[check_id] > 1:
            entry = {**entry, "check_id": f"{check_id}#{seen[check_id]}"}
        deduplicated.append(entry)
    normalized = deduplicated
    statuses = [entry["status"] for entry in normalized]
    effective = "fail" if "fail" in statuses or not normalized else "pass"
    if status is not None:
        if status not in _CHECK_STATUSES:
            raise ManifestError(f"invalid verification status: {status!r}")
        if status == "fail":
            effective = "fail"
        elif status == "pass" and effective != "fail":
            effective = "pass"
        else:
            effective = status if not normalized else effective
    counts = {
        "checks": len(normalized),
        "pass": statuses.count("pass"),
        "fail": statuses.count("fail"),
        "not_applicable": statuses.count("not_applicable"),
    }
    document: dict[str, Any] = {
        "contract_version": CONTRACT_VERSION,
        "run_id": str(run_id),
        "run_key": str(run_key),
        "status": effective,
        "checks": normalized,
        "summary": copy.deepcopy(dict(summary or counts)),
        "limitations": [],
    }
    return _merge_extra(document, extra, _VERIFICATION_CORE_KEYS)


def _json_bytes(document: Mapping[str, Any]) -> bytes:
    return (
        json.dumps(
            document,
            ensure_ascii=False,
            indent=2,
            sort_keys=False,
            default=_json_default,
        )
        + "\n"
    ).encode("utf-8")


def _json_default(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    item = getattr(value, "item", None)
    if callable(item):
        try:
            return item()
        except (TypeError, ValueError):
            pass
    return str(value)


def _write_atomic(path: Path, data: bytes) -> None:
    temp = path.with_name(path.name + ".tmp")
    try:
        with temp.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def write_documents(
    research_dir: str | os.PathLike[str],
    *,
    manifest: Mapping[str, Any],
    verification: Mapping[str, Any],
) -> dict[str, Any]:
    """Atomically write ``verification.json`` then ``manifest.json``.

    The manifest artifact list is copied and patched with the final
    verification file entry; ``manifest.json`` itself is never listed.  The
    caller keeps ownership of both documents and of any later archive step.
    """

    base = Path(research_dir)
    base.mkdir(parents=True, exist_ok=True)
    manifestation = copy.deepcopy(dict(manifest))
    verification_document = copy.deepcopy(dict(verification))

    verification_path = base / "verification.json"
    manifest_path = base / "manifest.json"
    verification_bytes = _json_bytes(verification_document)

    # Remove stale entries for the two documents, then record the new
    # verification hash.  Manifest is excluded by contract.
    existing = manifestation.get("artifacts") or []
    if isinstance(existing, Mapping):
        existing = list(existing.values())
    kept = [
        copy.deepcopy(entry)
        for entry in existing
        if isinstance(entry, Mapping)
        and str(entry.get("path")) not in {"verification.json", "manifest.json"}
    ]
    manifestation["artifacts"] = kept
    _write_atomic(verification_path, verification_bytes)
    verification_entry = artifact_entry(verification_path, base, kind="verification_document")
    kept.append(verification_entry)

    verification_for_summary = verification_document
    manifestation["verification"] = _verification_summary(verification_for_summary)
    manifestation["artifacts"] = kept
    manifestation["artifacts"] = _normalize_artifacts(kept, base)
    manifest_bytes = _json_bytes(manifestation)
    _write_atomic(manifest_path, manifest_bytes)
    return {
        "manifest": artifact_entry(manifest_path, base, kind="manifest_document"),
        "verification": verification_entry,
    }


# Public alias used in the earlier framework API proposal.
write_research_documents = write_documents
