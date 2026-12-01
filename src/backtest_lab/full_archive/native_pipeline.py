"""Native FULL run pipeline for the Baseline v2 revision 2.1 schema (Run v3).

The pipeline executes the *real* concept study on the frozen
``20261129-0005/source_snapshot`` inputs.  It never copies historical result
rows: every case is rerun through :mod:`concept_engine`, each Runtime state is
streamed directly to :class:`backtest_lab.full_archive.native.RunWriter`, and
research outputs are derived from the new SQLite database only.

Responsibilities
----------------
* allocate a unique ``YYYYMMDD-NNNN`` run id from local run directories,
  durable staging directories, and git remote refs (no hardcoded serial);
* verify the immutable 0005 source manifest and snapshot hashes;
* stage durably beside the final run directory and never overwrite a stage;
* register each case before its observer starts, then finish it with the
  original runner ``CaseRun.result`` and ``CaseRun.summary`` (FFN unchanged);
* verify the finished DB (integrity, FKs, views, one prestart, accounting,
  counts) and the independent native verifier;
* export fresh ``summary.csv``/``comparison.csv``/``annual.csv`` from v2 and
  the approved period exports, requiring exactly the seven published files;
* finalize the local archive by atomic directory rename only after every
  check passes; never publish, deploy Pages, or mark official.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass, field, fields as dataclass_fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import pandas as pd

from backtest_lab.strategies.gold_trend_research import carryover, concept_engine, concept_run

REPO_ROOT = Path(__file__).resolve().parents[3]
BUILDER = "backtest_lab.full_archive.native_pipeline"
BUILDER_VERSION = 1
PROFILE = "FULL"
SCHEMA_VERSION = 3
CONTRACT_VERSION = "2.1"
STRATEGY_ID = "gold_trend_research"
REVISION = "r01"
JOB_ID = "backtest-lab-mcsvr-20261129-baseline-refinement-05"
SOURCE_RUN_ID = "20261129-0005"
COMPARATOR_RUN_ID = "20261129-0007"
EXPECTED_CASES = 72
EXPECTED_ASSETS = 8
CARRYOVER_FUTURE_CASES_PER_ASSET = carryover.FUTURE_EXPECTED_CASES_PER_ASSET
CARRYOVER_FUTURE_EXPECTED_CASES = carryover.FUTURE_EXPECTED_CASES
# Historic identity kept for explicit 72-case replays and legacy verification.
CARRYOVER_EXPECTED_CASES_PER_ASSET = carryover.CARRYOVER_EXPECTED_CASES_PER_ASSET
CARRYOVER_EXPECTED_CASES = carryover.CARRYOVER_EXPECTED_CASES
CARRYOVER_EXECUTION_KIND = "native_carryover_c_frozen_snapshot"
CARRYOVER_CALIBRATION_BASIS = (
    "ex-post fixed monthly target calibrated to the full active-window mean "
    "actual exposure of the same asset's base case (TREND2 or CONTRA2)"
)

LIKE_FOR_LIKE_BENCHMARK = {
    "workload_id": "full_series_performance_index_72_cases",
    "description": (
        "All 72 logical IDs, old equity_curves versus v3 case_state "
        "timestamp + performance_index"
    ),
    "pairs_compared": 360_360,
    "tolerance": "abs 1e-9 + rel 1e-9",
    "warm_repetitions": 3,
    "old_median_seconds": 0.670012,
    "new_median_seconds": 0.473780,
    "same_host": True,
    "separate_from": "verifier 72-summary-row workload",
}

PUBLISHED_CSVS = (
    "summary.csv",
    "comparison.csv",
    "annual.csv",
    "regime.csv",
    "underperformance_periods.csv",
)
PUBLISHED_DOCUMENTS = ("manifest.json", "verification.json")
PUBLISHED_ARTIFACTS = (*PUBLISHED_DOCUMENTS, *PUBLISHED_CSVS)

RUN_ID_PATTERN = re.compile(r"^\d{8}-\d{4}$")
_RUN_ID_IN_NAME = re.compile(r"(\d{8}-\d{4})")

STATUS_COMPLETED = "completed"
STATUS_STAGED = "staged"
STATUS_FAILED = "failed"
STATUS_BLOCKED = "blocked"

_STAGE_VERIFIED = "verified_for_promotion"
_PASS_STATUSES = {"pass", "passed", "ok", "completed", "complete", "verified"}
_FAIL_STATUSES = {"fail", "failed", "error", "blocked", "partial"}

_MAX_ERROR_CHARS = 700
_MAX_EVIDENCE_CHARS = 900

# Catalog settings keys that recorded the former 0005 profile blocker.  The
# blocker is resolved by the user-authorized LITE/legacy_summary classification
# in :mod:`backtest_lab.full_archive.catalog`; new payloads must not recreate it.
OBSOLETE_CANDIDATE_SETTINGS_KEYS = ("legacy_0005_profile_blocker",)


def source_run_classification() -> dict[str, Any]:
    """Return the authorized Catalog classification of the frozen source Run.

    The decision lives once in ``catalog.RETROACTIVE_CLASSIFICATIONS``; the
    candidate payload and evidence copy only the relevant fields.  A missing
    entry is a hard error rather than an implicit classification.
    """

    from . import catalog as catalog_module

    run_key = f"{STRATEGY_ID}/{REVISION}/{SOURCE_RUN_ID}"
    entry = catalog_module.RETROACTIVE_CLASSIFICATIONS.get(run_key)
    if entry is None:
        raise NativePipelineConflictError(
            f"frozen source Run {run_key} has no authorized Catalog classification"
        )
    resolved = entry.get("resolved") or {}
    return {
        "run_key": run_key,
        "profile": entry.get("profile"),
        "registration_kind": entry.get("registration_kind"),
        "status": resolved.get("status"),
        "schema_version": resolved.get("schema_version"),
        "decision": entry.get("decision"),
        "scope": entry.get("scope"),
        "basis": entry.get("basis"),
        "not_based_on": list(entry.get("not_based_on") or ()),
        "authorized_by": entry.get("authorized_by"),
        "authorized_on": entry.get("authorized_on"),
    }


def _canonical_settings_json(value: Any, label: str) -> str:
    try:
        return json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise NativePipelineValueError(f"{label} is not JSON serialisable") from exc

REQUIRED_TABLES = (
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
)

CODE_FILES = (
    "src/backtest_lab/core.py",
    "src/backtest_lab/strategies/gold_trend_research/concept_run.py",
    "src/backtest_lab/strategies/gold_trend_research/concept_engine.py",
    "src/backtest_lab/strategies/gold_trend_research/concept_analysis.py",
    "src/backtest_lab/full_archive/native.py",
    "src/backtest_lab/full_archive/native_pipeline.py",
    "src/backtest_lab/full_archive/native_export.py",
    "src/backtest_lab/full_archive/native_verify.py",
    "src/backtest_lab/full_archive/periods.py",
)
CARRYOVER_CODE_FILES = (
    *CODE_FILES,
    "src/backtest_lab/strategies/gold_trend_research/carryover.py",
    "src/backtest_lab/strategies/gold_trend_research/indicator_methods.py",
    "src/backtest_lab/strategies/multi_asset_weekly_sma/r01.py",
    "src/backtest_lab/strategies/multi_asset_weekly_sma/line_break.py",
)


class NativePipelineError(RuntimeError):
    """Base class for a refused native pipeline build."""


class NativePipelineConflictError(NativePipelineError):
    """A run id, staging directory, or final directory conflicts."""


class NativePipelineBuildError(NativePipelineError):
    """A required stage could not produce a valid archive."""


class NativePipelineVerificationError(NativePipelineError):
    """A verification check failed; promotion is refused."""


@dataclass(frozen=True)
class NativePipelineResult:
    status: str
    run_id: str
    run_key: str
    run_dir: Path
    final_dir: Path
    staging_dir: Path
    archived: bool
    published: bool
    official: bool
    db_path: Path | None
    manifest_path: Path | None
    verification_path: Path | None
    research_dir: Path | None
    checks: tuple[dict[str, Any], ...] = ()
    message: str | None = None

    def summary(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "job_id": JOB_ID,
            "run_id": self.run_id,
            "run_key": self.run_key,
            "run_dir": str(self.run_dir),
            "final_dir": str(self.final_dir),
            "staging_dir": str(self.staging_dir),
            "published": self.published,
            "official": self.official,
            "archived": self.archived,
            "db_path": None if self.db_path is None else str(self.db_path),
            "manifest_path": (
                None if self.manifest_path is None else str(self.manifest_path)
            ),
            "verification_path": (
                None if self.verification_path is None else str(self.verification_path)
            ),
            "research_dir": (
                None if self.research_dir is None else str(self.research_dir)
            ),
            "checks": _json_safe(self.checks),
            "message": self.message,
        }


@dataclass
class ReverifyDependencies:
    verify_native: Callable[..., Mapping[str, Any]]
    export_native: Callable[..., Mapping[str, Any]]
    build_analysis: Callable[..., Mapping[str, Any]]


def default_reverify_dependencies() -> ReverifyDependencies:
    try:
        from backtest_lab.full_archive import native_export, native_verify, periods
    except ImportError as exc:  # pragma: no cover - rollout guard
        raise NativePipelineBuildError(
            "native reverify dependencies are not importable yet: "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    return ReverifyDependencies(
        verify_native=native_verify.verify,
        export_native=native_export.export_native_research,
        build_analysis=periods.build_analysis,
    )


@dataclass(frozen=True)
class NativeReverifyResult:
    status: str
    directory: Path
    db_path: Path
    run_id: str | None
    run_key: str | None
    verification_status: str
    export_dir: Path | None
    evidence_path: Path | None
    checks: tuple[dict[str, Any], ...] = ()
    message: str | None = None

    def summary(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "job_id": JOB_ID,
            "directory": str(self.directory),
            "db_path": str(self.db_path),
            "run_id": self.run_id,
            "run_key": self.run_key,
            "verification_status": self.verification_status,
            "export_dir": None if self.export_dir is None else str(self.export_dir),
            "evidence_path": (
                None if self.evidence_path is None else str(self.evidence_path)
            ),
            "failed": _failed(self.checks),
            "message": self.message,
        }


@dataclass
class NativeDependencies:
    """Injectable seams for tests and for parallel module rollout."""

    writer_class: Any
    load_inputs: Callable[[Path], list[Any]]
    execute_inputs: Callable[..., list[Any]]
    export_native: Callable[..., Mapping[str, Any]]
    build_analysis: Callable[..., Mapping[str, Any]]
    verify_native: Callable[..., Mapping[str, Any]]
    verify_carryover: Callable[..., Mapping[str, Any]] | None = None


def default_dependencies() -> NativeDependencies:
    try:
        from backtest_lab.full_archive import (
            native,
            native_export,
            native_verify,
            periods,
        )
    except ImportError as exc:  # pragma: no cover - rollout guard
        raise NativePipelineBuildError(
            "native pipeline dependencies are not importable yet: "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    return NativeDependencies(
        writer_class=native.RunWriter,
        load_inputs=concept_run.load_study_inputs,
        execute_inputs=concept_run.execute_inputs,
        export_native=native_export.export_native_research,
        build_analysis=periods.build_analysis,
        verify_native=native_verify.verify,
    )


# ---------------------------------------------------------------------------
# small deterministic helpers
# ---------------------------------------------------------------------------


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path, chunk_size: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_text(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8"))


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )


def _clip(value: Any, limit: int = _MAX_ERROR_CHARS) -> str:
    text = str(value)
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[:limit].decode("utf-8", errors="ignore") + "..."


def _json_safe(value: Any, *, depth: int = 0) -> Any:
    if depth > 8:
        return _clip(value)
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (pd.Timestamp, datetime)):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item, depth=depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item, depth=depth + 1) for item in value]
    if hasattr(value, "item"):
        try:
            return _json_safe(value.item(), depth=depth + 1)
        except (TypeError, ValueError):
            pass
    return _clip(value)


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".tmp-{os.getpid()}")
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


def _read_json(path: Path, *, label: str) -> dict[str, Any]:
    if not path.is_file():
        raise NativePipelineBuildError(f"{label} is missing: {path}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise NativePipelineBuildError(f"{label} is unreadable: {path}: {exc}") from exc
    if not isinstance(value, Mapping):
        raise NativePipelineBuildError(f"{label} is not a JSON object: {path}")
    return dict(value)


def _relative(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.resolve().as_posix()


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
        "evidence": _clip(evidence, _MAX_EVIDENCE_CHARS),
    }


def _failed(checks: Sequence[Mapping[str, Any]]) -> list[str]:
    return [
        str(item.get("check_id"))
        for item in checks
        if str(item.get("status", "")).lower() in _FAIL_STATUSES
    ]


def _git_output(args: Sequence[str], repo_root: Path, *, timeout: int = 30) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )
    if completed.returncode != 0:
        raise NativePipelineBuildError(
            f"git {' '.join(args)} failed: "
            f"{_clip(completed.stderr.strip() or completed.returncode)}"
        )
    return completed.stdout


def _git_metadata() -> dict[str, Any]:
    try:
        sha = _git_output(["rev-parse", "HEAD"], REPO_ROOT).strip()
        branch = _git_output(["rev-parse", "--abbrev-ref", "HEAD"], REPO_ROOT).strip()
        status = _git_output(["status", "--porcelain"], REPO_ROOT)
    except (OSError, subprocess.SubprocessError) as exc:
        raise NativePipelineBuildError(
            f"git metadata is unavailable: {type(exc).__name__}: {exc}"
        ) from exc
    dirty_code: dict[str, str] = {}
    for line in status.splitlines():
        if len(line) < 4:
            continue
        path_text = line[3:].strip()
        if " -> " in path_text:
            path_text = path_text.split(" -> ", 1)[1]
        if not path_text.endswith(".py"):
            continue
        path = REPO_ROOT / path_text
        if path.is_file():
            dirty_code[path_text] = _sha256_file(path)
    return {
        "git_sha": sha or None,
        "git_branch": branch or None,
        "git_dirty": bool(status.strip()),
        "dirty_code_sha256": dirty_code,
    }


def _code_hashes() -> dict[str, dict[str, Any]]:
    hashes: dict[str, dict[str, Any]] = {}
    for relative in CODE_FILES:
        path = REPO_ROOT / relative
        if path.is_file():
            hashes[relative] = {
                "present": True,
                "sha256": _sha256_file(path),
                "bytes": path.stat().st_size,
            }
        else:
            hashes[relative] = {"present": False, "sha256": None, "bytes": None}
    return hashes


def _carryover_code_hashes() -> dict[str, dict[str, Any]]:
    hashes: dict[str, dict[str, Any]] = {}
    for relative in CARRYOVER_CODE_FILES:
        path = REPO_ROOT / relative
        if path.is_file():
            hashes[relative] = {
                "present": True,
                "sha256": _sha256_file(path),
                "bytes": path.stat().st_size,
            }
        else:
            hashes[relative] = {"present": False, "sha256": None, "bytes": None}
    return hashes


def _versions() -> dict[str, str]:
    from importlib.metadata import PackageNotFoundError, version

    versions = {"python": platform.python_version()}
    for package in ("pandas", "numpy", "ffn", "scipy"):
        try:
            versions[package] = version(package)
        except PackageNotFoundError:
            versions[package] = "not-installed"
    return versions


def _datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


# ---------------------------------------------------------------------------
# run id discovery and allocation
# ---------------------------------------------------------------------------


def default_run_root() -> Path:
    return REPO_ROOT / "runs" / STRATEGY_ID / REVISION


def default_source_run_dir() -> Path:
    return default_run_root() / SOURCE_RUN_ID


def default_comparator_run_dir() -> Path:
    return default_run_root() / COMPARATOR_RUN_ID


def _ids_from_names(names: Sequence[str]) -> set[str]:
    found: set[str] = set()
    for name in names:
        found.update(_RUN_ID_IN_NAME.findall(str(name)))
    return found


def local_run_ids(root: Path | None = None) -> set[str]:
    root = Path(root or default_run_root())
    if not root.is_dir():
        return set()
    return _ids_from_names([entry.name for entry in root.iterdir()])


def _remote_refs(repo_root: Path) -> list[str]:
    output = _git_output(["for-each-ref", "--format=%(refname)", "refs/remotes"], repo_root)
    return [line.strip() for line in output.splitlines() if line.strip()]


def remote_run_ids(
    repo_root: Path | None = None, run_root: Path | None = None
) -> set[str]:
    repo_root = Path(repo_root or REPO_ROOT)
    run_root = Path(run_root or default_run_root())
    try:
        relative = run_root.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return set()
    refs = _remote_refs(repo_root)
    found: set[str] = set()
    for ref in refs:
        output = _git_output(
            ["ls-tree", "-r", "--name-only", ref, "--", relative],
            repo_root,
        )
        for line in output.splitlines():
            relative_path = line.strip()
            if not relative_path:
                continue
            parts = relative_path.split("/")
            try:
                index = parts.index(Path(relative).name)
            except ValueError:
                continue
            if len(parts) > index + 1:
                found.update(_ids_from_names([parts[index + 1]]))
    return found


def discover_run_ids(
    *,
    run_root: Path | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    run_root = Path(run_root or default_run_root())
    repo_root = Path(repo_root or REPO_ROOT)
    local = local_run_ids(run_root)
    remote = remote_run_ids(repo_root, run_root)
    return {
        "run_root": run_root,
        "local": sorted(local),
        "remote": sorted(remote),
        "used": sorted(local | remote),
        "local_count": len(local),
        "remote_count": len(remote),
    }


def allocate_run_id(
    *,
    requested: str | None = None,
    run_root: Path | None = None,
    repo_root: Path | None = None,
    today: datetime | None = None,
) -> str:
    evidence = discover_run_ids(run_root=run_root, repo_root=repo_root)
    used = set(evidence["used"])
    if requested is not None:
        candidate = str(requested).strip()
        if not RUN_ID_PATTERN.fullmatch(candidate):
            raise NativePipelineConflictError(
                f"run id must match YYYYMMDD-NNNN: {candidate!r}"
            )
        if candidate in used:
            raise NativePipelineConflictError(
                f"run id already exists locally, in staging, or on a remote ref: {candidate}"
            )
        return candidate
    date_token = (today or datetime.now()).strftime("%Y%m%d")
    serials = [
        int(run_id.split("-", 1)[1])
        for run_id in used
        if run_id.startswith(date_token + "-")
    ]
    serial = max(serials, default=0) + 1
    candidate = f"{date_token}-{serial:04d}"
    while candidate in used:
        serial += 1
        candidate = f"{date_token}-{serial:04d}"
    return candidate


# ---------------------------------------------------------------------------
# frozen source verification
# ---------------------------------------------------------------------------


def snapshot_tree_checksum(entries: Sequence[tuple[str, str]]) -> str:
    """Checksum sorted ``relative path NUL individual SHA newline`` records."""

    payload = "".join(f"{relative}\0{sha}\n" for relative, sha in sorted(entries))
    return _sha256_text(payload)


def verify_source_snapshot(source_run_dir: Path | None = None) -> dict[str, Any]:
    source_run_dir = Path(source_run_dir or default_source_run_dir()).resolve()
    manifest_path = source_run_dir / "manifest.json"
    manifest = _read_json(manifest_path, label="source manifest")
    if manifest.get("strategy_id") != STRATEGY_ID:
        raise NativePipelineBuildError(
            f"source strategy mismatch: {manifest.get('strategy_id')!r}"
        )
    if manifest.get("revision") != REVISION:
        raise NativePipelineBuildError(
            f"source revision mismatch: {manifest.get('revision')!r}"
        )
    if manifest.get("run_id") != SOURCE_RUN_ID:
        raise NativePipelineBuildError(
            f"source run id mismatch: {manifest.get('run_id')!r}"
        )

    snapshot_dir = source_run_dir / "source_snapshot"
    if not snapshot_dir.is_dir():
        raise NativePipelineBuildError(f"source snapshot is missing: {snapshot_dir}")
    snapshot = manifest.get("source_snapshot") or {}
    expected_files = snapshot.get("files") or []
    expected: dict[str, dict[str, Any]] = {}
    for item in expected_files:
        relative = str(item.get("path") or "")
        if not relative:
            raise NativePipelineBuildError("source snapshot entry lacks a path")
        expected[relative] = {
            "sha256": str(item.get("sha256") or ""),
            "bytes": int(item.get("bytes") or 0),
        }
    actual_paths = sorted(
        path.relative_to(snapshot_dir).as_posix()
        for path in snapshot_dir.rglob("*")
        if path.is_file()
    )
    if set(actual_paths) != set(expected):
        raise NativePipelineBuildError(
            "source snapshot file set differs from the manifest: "
            f"missing={sorted(set(expected) - set(actual_paths))}, "
            f"extra={sorted(set(actual_paths) - set(expected))}"
        )
    entries: list[tuple[str, str]] = []
    files: list[dict[str, Any]] = []
    input_hashes: dict[str, str] = {}
    input_rows: dict[str, int] = {}
    for relative in actual_paths:
        path = snapshot_dir / relative
        digest = _sha256_file(path)
        size = path.stat().st_size
        if digest != expected[relative]["sha256"]:
            raise NativePipelineBuildError(
                f"source snapshot hash mismatch for {relative}: {digest}"
            )
        if size != expected[relative]["bytes"]:
            raise NativePipelineBuildError(
                f"source snapshot size mismatch for {relative}: {size}"
            )
        entries.append((relative, digest))
        symbol = Path(relative).stem.upper()
        if symbol in concept_run.SYMBOLS and relative.endswith(".csv"):
            input_hashes[symbol] = digest
        files.append(
            {"path": relative, "sha256": digest, "bytes": size}
        )

    inputs = manifest.get("inputs") or []
    input_calendars: dict[str, str] = {}
    for item in inputs:
        symbol = str(item.get("symbol") or "").upper()
        if symbol not in input_hashes:
            raise NativePipelineBuildError(
                f"source manifest input is absent from the snapshot: {symbol!r}"
            )
        if str(item.get("sha256")) != input_hashes[symbol]:
            raise NativePipelineBuildError(
                f"source manifest input hash differs from the snapshot: {symbol}"
            )
        input_rows[symbol] = int(item.get("rows") or 0)
        input_calendars[symbol] = str(item.get("calendar_sha256") or "")
    if set(input_hashes) != set(concept_run.SYMBOLS):
        raise NativePipelineBuildError(
            f"source snapshot must contain exactly {EXPECTED_ASSETS} symbol CSVs"
        )

    provenance_expected = next(
        (
            item
            for item in manifest.get("source_metadata") or []
            if str(item.get("path")) == "provenance.json"
        ),
        None,
    )
    if provenance_expected is not None:
        actual = _sha256_file(snapshot_dir / "provenance.json")
        if actual != str(provenance_expected.get("sha256")):
            raise NativePipelineBuildError("source provenance.json hash mismatch")

    tree_sha = snapshot_tree_checksum(entries)
    config = manifest.get("config") or {}
    counts = manifest.get("counts") or {}
    return {
        "source_run_dir": source_run_dir,
        "source_run_key": f"{STRATEGY_ID}/{REVISION}/{SOURCE_RUN_ID}",
        "source_run_id": SOURCE_RUN_ID,
        "source_manifest_path": manifest_path,
        "source_manifest_sha256": _sha256_file(manifest_path),
        "snapshot_dir": snapshot_dir,
        "snapshot_tree_sha256": tree_sha,
        "snapshot_file_count": len(files),
        "snapshot_files": files,
        "input_sha256": input_hashes,
        "input_rows": input_rows,
        "input_calendars": input_calendars,
        "config": config,
        "counts": counts,
        "calibration": manifest.get("calibration") or [],
        "git": manifest.get("git") or {},
        "environment": manifest.get("environment") or {},
        "manifest": manifest,
    }


# ---------------------------------------------------------------------------
# metadata, assets and input prices for the native writer
# ---------------------------------------------------------------------------


def _metric_definition() -> dict[str, Any]:
    return {
        "library": "ffn",
        "function": "calc_stats",
        "series": "Runtime performance index (initial_performance=100)",
        "risk_free_rate": 0.0,
        "annualization": "ffn default on daily observations",
        "core_fields": {
            "total_return": "ffn total_return",
            "cagr": "ffn cagr",
            "volatility": "ffn daily_vol",
            "sharpe": "ffn daily_sharpe",
            "max_drawdown": "ffn max_drawdown (negative or zero)",
            "calmar": "ffn calmar",
        },
        "extra_metrics": (
            "additional runner metrics in cases.metrics_json; core, identity and "
            "parameter values are stored once in their typed columns/parameters_json"
        ),
    }


def _initial_settings() -> dict[str, Any]:
    config = concept_run.RUNTIME_CONFIG
    return {
        "initial_cash_usd": concept_run.INITIAL_CASH,
        "initial_performance": config.initial_performance,
        "fee_rate_per_side": concept_run.FEE_RATE,
        "slippage_bps_per_side": concept_run.SLIPPAGE_BPS,
        "slippage_price_rate_per_side": concept_run.SLIPPAGE_RATE,
        "constrain_buys_to_cash": config.constrain_buys_to_cash,
        "start_date": str(concept_run.START.date()),
        "end_date": str(concept_run.END.date()),
        "dates_inclusive": True,
        "currency": "USD",
        "calendar": "XNYS",
        "timezone": "America/New_York",
        "fractional_shares": True,
        "cash_yield": 0.0,
        "external_cash_flows": None,
        "leverage": False,
        "continuous_full_paths": True,
        "segments_restarted": False,
        "same_close_signal_execution": True,
        "next_open_execution": False,
        "decision_calendar": "first active Close of each calendar month",
        "target_nav": "pretrade portfolio NAV at the same decision Close",
        "matched_fixed_targets": "ex-post full-sample exposure calibation",
        "cases_per_asset": concept_run.CASES_PER_ASSET,
        "expected_total_cases": concept_run.EXPECTED_TOTAL_CASES,
        "base_cases": [
            {"label": label, "kind": kind, "fixed_target": fixed_target}
            for label, kind, fixed_target in concept_run.BASE_CASES
        ],
        "calibration_bases": [
            {"label": label, "kind": kind}
            for label, kind in concept_run.CALIBRATION_BASES
        ],
    }


def _asset_id(symbol: str) -> str:
    return f"US.{symbol}.YAHOO.ADJUSTED_OHLC"


def _asset_rows() -> list[dict[str, Any]]:
    return [
        {
            "asset_id": _asset_id(symbol),
            "asset_key": f"US:{symbol}",
            "symbol": symbol,
            "market": "US",
            "currency": "USD",
            "source": "yahoo_finance",
            "source_symbol": symbol,
            "price_basis": "yahoo_auto_adjusted_ohlc",
            "calendar": "XNYS",
        }
        for symbol in concept_run.SYMBOLS
    ]


def _finite(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _input_price_frame(inputs: Sequence[Any]) -> pd.DataFrame:
    frames: list[pd.DataFrame] = []
    for spec in inputs:
        frame = spec.prices
        required = {"Open", "High", "Low", "Close"}
        missing = sorted(required - set(frame.columns))
        if missing:
            raise NativePipelineBuildError(
                f"{spec.symbol} lacks source columns for input_prices: {missing}"
            )
        data = pd.DataFrame(
            {
                "asset_id": _asset_id(spec.symbol),
                "timestamp": frame.index.strftime("%Y-%m-%d"),
                "close": [_finite(value) for value in frame["Close"]],
                "open": [_finite(value) for value in frame["Open"]],
                "high": [_finite(value) for value in frame["High"]],
                "low": [_finite(value) for value in frame["Low"]],
                "volume": [
                    _finite(value) for value in frame.get("Volume", pd.Series(index=frame.index))
                ],
                "adj_close": None,
                "dividends": [
                    _finite(value)
                    for value in frame.get("Dividends", pd.Series(index=frame.index))
                ],
                "stock_splits": [
                    _finite(value)
                    for value in frame.get("Stock Splits", pd.Series(index=frame.index))
                ],
                "capital_gains": [
                    _finite(value)
                    for value in frame.get("Capital Gains", pd.Series(index=frame.index))
                ],
                "extras_json": None,
            }
        )
        if data["close"].isna().any():
            raise NativePipelineBuildError(f"{spec.symbol} has a non-finite close")
        frames.append(data)
    if not frames:
        raise NativePipelineBuildError("no inputs were loaded")
    return pd.concat(frames, ignore_index=True)


def _source_file_rows(lineage: Mapping[str, Any]) -> list[dict[str, Any]]:
    snapshot_dir = Path(lineage["snapshot_dir"]).resolve()
    rows: list[dict[str, Any]] = []
    for item in lineage["snapshot_files"]:
        relative = str(item["path"])
        symbol = Path(relative).stem.upper()
        role = "input_ohlcv" if symbol in concept_run.SYMBOLS else "provenance"
        rows.append(
            {
                "source_id": f"{SOURCE_RUN_ID}:source_snapshot/{relative}",
                "locator": _relative(snapshot_dir / relative, REPO_ROOT),
                "role": role,
                "sha256": item["sha256"],
                "bytes": item["bytes"],
                "rows": (
                    lineage["input_rows"].get(symbol)
                    if role == "input_ohlcv"
                    else None
                ),
                "details_json": {},
            }
        )
    manifest_path = Path(lineage["source_manifest_path"])
    rows.append(
        {
            "source_id": f"{SOURCE_RUN_ID}:manifest.json",
            "locator": _relative(manifest_path, REPO_ROOT),
            "role": "source_manifest",
            "sha256": lineage["source_manifest_sha256"],
            "bytes": manifest_path.stat().st_size,
            "rows": None,
            "details_json": {},
        }
    )
    return rows


def _input_fingerprint(
    lineage: Mapping[str, Any],
    inputs: Sequence[Any],
    code_hashes: Mapping[str, Any],
) -> str:
    payload = {
        "strategy_id": STRATEGY_ID,
        "revision": REVISION,
        "source_run_key": lineage["source_run_key"],
        "source_manifest_sha256": lineage["source_manifest_sha256"],
        "source_snapshot_tree_sha256": lineage["snapshot_tree_sha256"],
        "inputs": [
            {
                "symbol": spec.symbol,
                "sha256": spec.sha256,
                "rows": int(spec.rows),
                "calendar_sha256": concept_run._calendar_sha256(spec.calendar),
            }
            for spec in inputs
        ],
        "settings": _initial_settings(),
        "code_sha256": code_hashes,
    }
    return _sha256_text(_canonical_json(payload))


def _writer_metadata(
    *,
    run_id: str,
    lineage: Mapping[str, Any],
    fingerprint: str,
    code_hashes: Mapping[str, Any],
    git: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "run_key": f"{STRATEGY_ID}/{REVISION}/{run_id}",
        "strategy_id": STRATEGY_ID,
        "revision": REVISION,
        "execution_kind": "native_rerun_frozen_snapshot",
        "schema_version": SCHEMA_VERSION,
        "contract_version": CONTRACT_VERSION,
        "input_fingerprint": fingerprint,
        "metric_definition": _metric_definition(),
        "execution_status": "completed",
        "initial_settings": _initial_settings(),
        "parent_run_key": lineage["source_run_key"],
        "code_sha": git.get("git_sha") or "unknown",
        "dirty_source_hash": _sha256_text(
            _canonical_json(git.get("dirty_code_sha256") or {})
        ),
        "dependency_versions": _versions(),
        "source_basis": "frozen 20261129-0005/source_snapshot (Yahoo auto-adjusted OHLC)",
        "price_basis": "yahoo_auto_adjusted_ohlc close used for signal and execution",
        "calendar": "XNYS",
        "timezone": "America/New_York",
        "fee_slippage_flow_timing": {
            "fees": "Runtime fee_rate on actual notional",
            "slippage": "Runtime slippage_bps per side on actual notional",
            "external_flow": "applied after fills and before post-flow valuation",
            "observer": "called prestart then after each post-fill/post-flow valuation",
        },
        "source_run_key": lineage["source_run_key"],
        "source_snapshot_tree_sha256": lineage["snapshot_tree_sha256"],
        "source_manifest_sha256": lineage["source_manifest_sha256"],
        "comparator_run_key": f"{STRATEGY_ID}/{REVISION}/{COMPARATOR_RUN_ID}",
        "builder": BUILDER,
        "builder_version": BUILDER_VERSION,
        "job_id": JOB_ID,
        "code_files_sha256": code_hashes,
    }


# ---------------------------------------------------------------------------
# case registration / metrics
# ---------------------------------------------------------------------------


_BASE_DEFINITIONS = {
    label: (kind, fixed_target)
    for label, kind, fixed_target in concept_run.BASE_CASES
}
_MATCH_DEFINITIONS = {
    f"FIXMATCH_{label}": label for label, _kind in concept_run.CALIBRATION_BASES
}
_METRIC_BASIS = (
    "USD total return from the Runtime performance index; daily observations; "
    "FFN calc_stats; calibrated fixed matches are ex-post full-sample comparators"
)


def _case_token(case_id: str) -> tuple[str, str]:
    symbol, separator, token = str(case_id).partition("__")
    if not separator or not symbol or not token:
        raise NativePipelineBuildError(f"invalid concept case id: {case_id!r}")
    if symbol not in concept_run.SYMBOLS:
        raise NativePipelineBuildError(f"unknown concept symbol in {case_id!r}")
    return symbol, token


def _case_index(symbol: str, token: str) -> int:
    labels = [
        *(label for label, _kind, _fixed in concept_run.BASE_CASES),
        *(f"FIXMATCH_{label}" for label, _kind in concept_run.CALIBRATION_BASES),
    ]
    return (
        concept_run.SYMBOLS.index(symbol) * concept_run.CASES_PER_ASSET
        + labels.index(token)
        + 1
    )


def _case_definition(
    case_id: str,
    symbol: str,
    kind: str,
    strategy: Any,
) -> dict[str, Any]:
    parsed_symbol, token = _case_token(case_id)
    if parsed_symbol != symbol:
        raise NativePipelineBuildError(
            f"case symbol mismatch for {case_id}: {symbol!r}"
        )
    if token in _BASE_DEFINITIONS:
        expected_kind, fixed_target = _BASE_DEFINITIONS[token]
        base_case_id = None
        is_match = False
        if kind != expected_kind:
            raise NativePipelineBuildError(
                f"{case_id}: kind {kind!r} does not match {expected_kind!r}"
            )
        if kind == "FIX":
            parameters: dict[str, Any] = {"fixed_target": fixed_target}
        elif kind == "BH":
            parameters = {"target": concept_engine.BUY_AND_HOLD_TARGET}
        else:
            k_up, k_down = concept_engine._TREND_MULTIPLIERS[kind]
            parameters = {
                "k_up": float(k_up),
                "k_down": float(k_down),
                "initial_target": concept_engine.TREND_INITIAL_TARGET,
            }
    elif token in _MATCH_DEFINITIONS:
        base_label = _MATCH_DEFINITIONS[token]
        expected_kind = "FIX"
        if kind != expected_kind:
            raise NativePipelineBuildError(
                f"{case_id}: calibrated match must run as FIX, got {kind!r}"
            )
        if not hasattr(strategy, "target"):
            raise NativePipelineBuildError(
                f"{case_id}: FIX strategy does not expose its calibrated target"
            )
        fixed_target = float(strategy.target)
        base_case_id = f"{symbol}__{base_label}"
        is_match = True
        # Only the actual rerun target is stored; the benchmark edge carries
        # the ex-post relationship, so no duplicate flag/target keys (OPT05).
        parameters = {"fixed_target": fixed_target}
    else:
        raise NativePipelineBuildError(f"unknown concept case token: {token!r}")

    parameters.update(
        {
            "case_index": _case_index(symbol, token),
            "fixed_target": fixed_target,
        }
    )

    return {
        "case": {
            "case_id": case_id,
            "label": concept_run.CASE_LABELS[token],
            "kind": kind,
            "strategy_id": STRATEGY_ID,
            "revision": REVISION,
            "parameters_json": parameters,
            "start_date": str(concept_run.START.date()),
            "end_date": str(concept_run.END.date()),
            "currency": "USD",
            "initial_cash": float(concept_run.INITIAL_CASH),
            "initial_performance": float(
                concept_run.RUNTIME_CONFIG.initial_performance
            ),
            "metric_basis": _METRIC_BASIS,
        },
        "case_assets": [
            {
                "case_id": case_id,
                "asset_id": _asset_id(symbol),
                "role": "trade",
            }
        ],
        "benchmarks": [
            *(
                [
                    {
                        "case_id": base_case_id,
                        "benchmark_case_id": case_id,
                        "benchmark_type": "matched_exposure",
                        "is_ex_post": 1,
                    }
                ]
                if is_match
                else []
            ),
            *(
                [
                    {
                        "case_id": case_id,
                        "benchmark_case_id": f"{symbol}__BH",
                        "benchmark_type": "buy_and_hold",
                        "is_ex_post": 0,
                    }
                ]
                if token != "BH"
                else []
            ),
        ],
        "is_match": is_match,
        "base_case_id": base_case_id,
    }


def _case_metrics(summary: Mapping[str, Any]) -> dict[str, Any]:
    # The writer maps the typed core columns from this mapping and filters
    # structured/parameter duplicates out of metrics_json itself (OPT05).
    # fixed_target/calibration_target are parameters, not performance metrics;
    # the authoritative value lives only in parameters_json.  FIX/matches carry
    # it there, while every other case has no target at all, so the blank value
    # must not leak into metrics_json as a duplicate identity key.
    metrics = _json_safe(dict(summary))
    metrics.pop("fixed_target", None)
    metrics.pop("calibration_target", None)
    return metrics


# ---------------------------------------------------------------------------
# staging marker and promotion
# ---------------------------------------------------------------------------


def _marker_path(directory: Path) -> Path:
    return directory / "staging.json"


def _read_marker(directory: Path) -> dict[str, Any] | None:
    path = _marker_path(directory)
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise NativePipelineConflictError(
            f"staging marker is unreadable: {path}"
        ) from exc
    if not isinstance(value, Mapping):
        raise NativePipelineConflictError(f"staging marker is not an object: {path}")
    return dict(value)


def _write_marker(directory: Path, payload: Mapping[str, Any]) -> None:
    _atomic_write_json(_marker_path(directory), payload)


def _verified_stage_state(
    directory: Path, *, run_id: str, fingerprint: str
) -> str | None:
    marker = _read_marker(directory)
    if marker is None:
        return None
    if marker.get("run_id") != run_id or marker.get("fingerprint") != fingerprint:
        return None
    if marker.get("status") not in {
        _STAGE_VERIFIED,
        STATUS_STAGED,
        STATUS_COMPLETED,
    }:
        return None
    db_path = directory / "research.sqlite"
    manifest_path = directory / "research" / "manifest.json"
    verification_path = directory / "research" / "verification.json"
    for path in (db_path, manifest_path, verification_path):
        if not path.is_file():
            return None
    verification = _read_json(verification_path, label="staged verification")
    if str(verification.get("status")) != "pass":
        return None
    database = marker.get("database")
    if not isinstance(database, Mapping) or not database.get("sha256"):
        return None
    if _sha256_file(db_path) != database["sha256"]:
        return None
    manifest = _read_json(manifest_path, label="staged manifest")
    if str(manifest.get("run_id")) != run_id:
        return None
    if manifest.get("published") or manifest.get("official"):
        return None
    if str(manifest.get("status")) == STATUS_COMPLETED and not bool(
        manifest.get("archived")
    ):
        return None
    return str(marker.get("status"))


def _prepare_staging(
    run_root: Path, *, run_id: str, fingerprint: str
) -> tuple[Path, str | None]:
    base = run_root / f".{run_id}.native-staging"
    candidates = [base, *[base.with_name(base.name + f"-r{index}") for index in range(2, 100)]]
    for candidate in candidates:
        if not candidate.exists():
            return candidate, None
        if not candidate.is_dir():
            raise NativePipelineConflictError(
                f"staging path exists and is not a directory: {candidate}"
            )
        marker = _read_marker(candidate)
        if marker is None:
            if any(candidate.iterdir()):
                continue  # never overwrite an unmarked directory
            return candidate, None
        if marker.get("run_id") != run_id:
            raise NativePipelineConflictError(
                f"staging directory belongs to another run id: {candidate}"
            )
        if marker.get("fingerprint") != fingerprint:
            continue
        state = _verified_stage_state(
            candidate, run_id=run_id, fingerprint=fingerprint
        )
        if state is not None:
            return candidate, state
    raise NativePipelineConflictError(
        f"no unused durable staging directory remains beside {base}"
    )


def _finalize_archive(staging_dir: Path, final_dir: Path, marker: Mapping[str, Any]) -> None:
    if final_dir.exists():
        raise NativePipelineConflictError(
            f"refusing to overwrite an existing run directory: {final_dir}"
        )
    payload = dict(marker)
    payload.update(
        {
            "status": STATUS_COMPLETED,
            "archived": True,
            "published": False,
            "official": False,
            "publication": {
                "status": "withheld",
                "pages": False,
                "deploy": False,
                "reason": "official promotion requires separate user/GPT approval",
            },
            "completed_at_utc": _utc_now(),
            "finalization": {
                "status": "completed",
                "target": str(final_dir),
                "atomic_rename": True,
                "publication": False,
            },
            "promotion": {
                "status": "withheld",
                "target": str(final_dir),
                "reason": "official publication requires separate user/GPT approval",
            },
        }
    )
    _write_marker(staging_dir, payload)
    try:
        os.rename(staging_dir, final_dir)
    except OSError as exc:
        raise NativePipelineConflictError(
            f"atomic promotion failed for {final_dir}: {type(exc).__name__}: {exc}"
        ) from exc


def _mark_failed(staging_dir: Path, error: BaseException) -> None:
    try:
        marker = _read_marker(staging_dir) or {}
        if marker.get("status") in {_STAGE_VERIFIED, STATUS_STAGED, STATUS_COMPLETED}:
            # The verified archive is intact; only publication was refused.
            marker.update(
                {
                    "last_error": _clip(f"{type(error).__name__}: {error}"),
                    "published": False,
                    "promotion": {
                        "status": "withheld",
                        "target": marker.get("final_dir"),
                    },
                }
            )
            _write_marker(staging_dir, marker)
            return
        marker.update(
            {
                "status": STATUS_FAILED,
                "failed_at_utc": _utc_now(),
                "error": _clip(f"{type(error).__name__}: {error}"),
                "published": False,
                "promotion": {"status": "withheld", "target": marker.get("final_dir")},
            }
        )
        _write_marker(staging_dir, marker)
    except Exception:  # pragma: no cover - never mask the original failure
        pass


# ---------------------------------------------------------------------------
# read-only database checks
# ---------------------------------------------------------------------------


def _connect_readonly(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    connection.execute("PRAGMA query_only=ON")
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


def _scalar(connection: sqlite3.Connection, sql: str, params: Sequence[Any] = ()) -> Any:
    row = connection.execute(sql, tuple(params)).fetchone()
    return None if row is None else row[0]


def database_facts(path: Path) -> dict[str, Any]:
    connection = _connect_readonly(path)
    try:
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%'"
            )
        }
        views = [
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='view'"
            )
        ]
        counts = {
            table: int(_scalar(connection, f"SELECT COUNT(*) FROM {table}") or 0)
            for table in REQUIRED_TABLES
            if table in tables
        }
        holdings_columns = [
            str(row[1]) for row in connection.execute("PRAGMA table_info(asset_holdings)")
        ]
        state_columns = [
            str(row[1]) for row in connection.execute("PRAGMA table_info(case_state)")
        ]
        cases_columns = [
            str(row[1]) for row in connection.execute("PRAGMA table_info(cases)")
        ]
        integrity_rows = [
            str(row[0]) for row in connection.execute("PRAGMA integrity_check")
        ]
        foreign_keys = [
            tuple(row) for row in connection.execute("PRAGMA foreign_key_check")
        ]
        user_version = int(_scalar(connection, "PRAGMA user_version") or 0)
        prestart = int(
            _scalar(
                connection,
                "SELECT COUNT(*) FROM case_state WHERE is_prestart=1",
            )
            or 0
        )
        prestart_bad = int(
            _scalar(
                connection,
                "SELECT COUNT(*) FROM ("
                "SELECT case_pk, COUNT(*) AS n FROM case_state "
                "WHERE is_prestart=1 GROUP BY case_pk HAVING n<>1)",
            )
            or 0
        )
        prestart_target = int(
            _scalar(
                connection,
                "SELECT COUNT(*) FROM case_state "
                "WHERE is_prestart=1 AND target_exposure IS NOT NULL",
            )
            or 0
        )
        nav_bad = int(
            _scalar(
                connection,
                "SELECT COUNT(*) FROM ("
                "SELECT cs.case_pk, cs.timestamp, "
                "abs(cs.nav - (cs.cash + COALESCE(SUM(h.market_value),0))) AS nav_gap, "
                "abs(cs.actual_exposure - "
                "(COALESCE(SUM(h.market_value),0)/cs.nav)) AS exposure_gap "
                "FROM case_state cs LEFT JOIN asset_holdings h "
                "ON h.case_pk=cs.case_pk AND h.timestamp=cs.timestamp "
                "GROUP BY cs.case_pk, cs.timestamp "
                "HAVING nav_gap>1e-6 OR exposure_gap>1e-9)",
            )
            or 0
        )
        holding_weight_bad = int(
            _scalar(
                connection,
                "SELECT COUNT(*) FROM asset_holdings h "
                "JOIN case_state cs ON cs.case_pk=h.case_pk "
                "AND cs.timestamp=h.timestamp "
                "WHERE abs(h.actual_weight - h.market_value/cs.nav) > 1e-9",
            )
            or 0
        )
        holdings_zero = int(
            _scalar(
                connection,
                "SELECT COUNT(*) FROM asset_holdings WHERE quantity=0",
            )
            or 0
        )
        override_rows = int(
            _scalar(
                connection,
                "SELECT COUNT(*) FROM asset_holdings "
                "WHERE valuation_price_override IS NOT NULL",
            )
            or 0
        )
        override_equal = int(
            _scalar(
                connection,
                "SELECT COUNT(*) FROM asset_holdings h "
                "JOIN input_prices p ON p.asset_pk=h.asset_pk "
                "AND p.timestamp=h.timestamp "
                "WHERE h.valuation_price_override IS NOT NULL "
                "AND abs(h.valuation_price_override - p.close) <= 1e-9",
            )
            or 0
        )
        valuation_bad = int(
            _scalar(
                connection,
                "SELECT COUNT(*) FROM asset_holdings h "
                "LEFT JOIN input_prices p ON p.asset_pk=h.asset_pk "
                "AND p.timestamp=h.timestamp "
                "WHERE COALESCE(h.valuation_price_override, p.close) IS NULL "
                "OR abs(h.market_value - h.quantity * "
                "COALESCE(h.valuation_price_override, p.close)) > 1e-6",
            )
            or 0
        )
        fill_cost_bad = int(
            _scalar(
                connection,
                "SELECT COUNT(*) FROM fills "
                "WHERE abs(cost - (fee + slippage)) > 1e-9",
            )
            or 0
        )
        nonpositive = int(
            _scalar(
                connection,
                "SELECT COUNT(*) FROM case_state "
                "WHERE nav<=0 OR performance_index<=0",
            )
            or 0
        )
        metadata_missing = int(
            _scalar(
                connection,
                "SELECT COUNT(*) FROM ("
                "SELECT 'run_key' AS key UNION ALL SELECT 'strategy_id' "
                "UNION ALL SELECT 'revision' UNION ALL SELECT 'execution_kind' "
                "UNION ALL SELECT 'schema_version' UNION ALL SELECT 'contract_version' "
                "UNION ALL SELECT 'input_fingerprint' UNION ALL SELECT 'metric_definition' "
                "UNION ALL SELECT 'execution_status' UNION ALL SELECT 'initial_settings') "
                "WHERE key NOT IN (SELECT key FROM run_metadata)",
            )
            or 0
        )
        state_calendar_bad = int(
            _scalar(
                connection,
                "SELECT COUNT(*) FROM ("
                "SELECT case_pk, COUNT(*) AS n, "
                "COUNT(DISTINCT timestamp) AS distinct_n FROM case_state "
                "GROUP BY case_pk HAVING n<>distinct_n)",
            )
            or 0
        )
        integer_key_bad = int(
            _scalar(
                connection,
                "SELECT "
                "(SELECT COUNT(*) FROM cases WHERE typeof(case_pk)<>'integer') + "
                "(SELECT COUNT(*) FROM assets WHERE typeof(asset_pk)<>'integer') + "
                "(SELECT COUNT(*) FROM case_assets WHERE "
                "typeof(case_pk)<>'integer' OR typeof(asset_pk)<>'integer') + "
                "(SELECT COUNT(*) FROM case_state WHERE typeof(case_pk)<>'integer') + "
                "(SELECT COUNT(*) FROM asset_holdings WHERE "
                "typeof(case_pk)<>'integer' OR typeof(asset_pk)<>'integer') + "
                "(SELECT COUNT(*) FROM fills WHERE "
                "typeof(case_pk)<>'integer' OR typeof(asset_pk)<>'integer') + "
                "(SELECT COUNT(*) FROM decisions WHERE typeof(case_pk)<>'integer')",
            )
            or 0
        )
        schema_value = _scalar(
            connection,
            "SELECT value_json FROM run_metadata WHERE key='schema_version'",
        )
        contract_value = _scalar(
            connection,
            "SELECT value_json FROM run_metadata WHERE key='contract_version'",
        )
        return {
            "tables": sorted(tables),
            "views": views,
            "counts": counts,
            "holdings_columns": holdings_columns,
            "state_columns": state_columns,
            "cases_columns": cases_columns,
            "integrity_check": integrity_rows,
            "foreign_key_violations": len(foreign_keys),
            "user_version": user_version,
            "prestart_rows": prestart,
            "prestart_bad_cases": prestart_bad,
            "prestart_with_target": prestart_target,
            "nav_accounting_bad_rows": nav_bad,
            "holding_weight_bad_rows": holding_weight_bad,
            "holdings_zero_rows": holdings_zero,
            "valuation_override_rows": override_rows,
            "valuation_override_equal_rows": override_equal,
            "holdings_valuation_bad_rows": valuation_bad,
            "fill_cost_bad_rows": fill_cost_bad,
            "nonpositive_state_rows": nonpositive,
            "metadata_missing_keys": metadata_missing,
            "state_duplicate_timestamps": state_calendar_bad,
            "non_integer_key_rows": integer_key_bad,
            "metadata_schema_version": schema_value,
            "metadata_contract_version": contract_value,
            "bytes": path.stat().st_size,
            "sha256": _sha256_file(path),
        }
    finally:
        connection.close()


def _expected_counts(
    lineage: Mapping[str, Any], inputs: Sequence[Any]
) -> dict[str, int]:
    source_counts = lineage.get("counts") or {}
    case_count = int(source_counts.get("cases_total") or EXPECTED_CASES)
    equity_rows = int(source_counts.get("equity_rows") or 0) or sum(
        1 for _ in inputs[0].calendar
    )
    expected = {
        "assets": EXPECTED_ASSETS,
        "cases": case_count,
        "case_assets": case_count,
        "input_prices": sum(int(spec.rows) for spec in inputs),
        "case_state": case_count * (equity_rows + 1),
        "source_files": int(lineage.get("snapshot_file_count") or 0) + 1,
        # Sparse holdings: a dense upper bound for this single-trade-asset
        # study, never an exact row target.  Zero-quantity rows are forbidden.
        "asset_holdings_max": case_count * equity_rows,
    }
    for key, source_key in (
        ("decisions", "decisions"),
        ("fills", "fills"),
    ):
        value = int(source_counts.get(source_key) or 0)
        if value:
            expected[key] = value
    calibrated = int(source_counts.get("calibrated_matches") or 0)
    if calibrated:
        expected["case_benchmarks"] = (
            case_count - EXPECTED_ASSETS + calibrated
        )
    return expected


def _decode_json_scalar(value: Any) -> Any:
    if value is None:
        return None
    try:
        return json.loads(str(value))
    except ValueError:
        return value


def _database_checks(
    facts: Mapping[str, Any],
    expected: Mapping[str, int],
    *,
    fingerprint: str,
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    checks.append(
        _check(
            "database:required_tables",
            set(REQUIRED_TABLES) <= set(facts["tables"]),
            list(REQUIRED_TABLES),
            facts["tables"],
            "All Baseline v2 revision 2.1 physical tables are present.",
        )
    )
    checks.append(
        _check(
            "database:no_views",
            not facts["views"],
            0,
            facts["views"],
            "No View is created in a new Run database.",
        )
    )
    checks.append(
        _check(
            "database:user_version",
            facts["user_version"] == SCHEMA_VERSION,
            SCHEMA_VERSION,
            facts["user_version"],
            "PRAGMA user_version is the approved Run schema version 3.",
        )
    )
    checks.append(
        _check(
            "database:integrity_check",
            facts["integrity_check"] == ["ok"],
            ["ok"],
            facts["integrity_check"],
            "PRAGMA integrity_check returns ok.",
        )
    )
    checks.append(
        _check(
            "database:foreign_keys",
            facts["foreign_key_violations"] == 0,
            0,
            facts["foreign_key_violations"],
            "PRAGMA foreign_key_check returns no rows.",
        )
    )
    checks.append(
        _check(
            "database:integer_keys",
            facts["non_integer_key_rows"] == 0,
            0,
            facts["non_integer_key_rows"],
            "All primary/foreign key values checked are INTEGER (OPT01).",
        )
    )
    for table, wanted in expected.items():
        if table == "asset_holdings_max":
            continue
        checks.append(
            _check(
                f"database:count:{table}",
                int(facts["counts"].get(table, -1)) == int(wanted),
                wanted,
                facts["counts"].get(table),
                f"{table} rows match the frozen 0005 metadata expectation.",
            )
        )
    holdings_count = int(facts["counts"].get("asset_holdings", 0))
    holdings_max = int(expected["asset_holdings_max"])
    checks.append(
        _check(
            "database:holdings_sparse",
            0 < holdings_count <= holdings_max,
            {"min_exclusive": 0, "max": holdings_max},
            holdings_count,
            "asset_holdings is sparse (no dense 360,288-row target); dense zero "
            "rows are reconstructed by readers, never stored (OPT06).",
        )
    )
    checks.append(
        _check(
            "database:holdings_zero",
            facts["holdings_zero_rows"] == 0,
            0,
            facts["holdings_zero_rows"],
            "No zero-quantity holding row is stored (OPT06).",
        )
    )
    expected_holdings_columns = {
        "case_pk",
        "timestamp",
        "asset_pk",
        "quantity",
        "market_value",
        "actual_weight",
        "valuation_price_override",
    }
    actual_holdings_columns = set(facts["holdings_columns"])
    checks.append(
        _check(
            "database:holdings_columns",
            actual_holdings_columns == expected_holdings_columns
            and "target_weight" not in actual_holdings_columns
            and "valuation_price" not in actual_holdings_columns,
            sorted(expected_holdings_columns),
            sorted(actual_holdings_columns),
            "Holdings have valuation_price_override only and no target_weight "
            "physical column (OPT02/OPT03).",
        )
    )
    checks.append(
        _check(
            "database:valuation_override",
            facts["valuation_override_rows"] == 0
            and facts["valuation_override_equal_rows"] == 0,
            {
                "rows_this_run": 0,
                "rows_equal_to_common_close": 0,
            },
            {
                "rows_this_run": facts["valuation_override_rows"],
                "rows_equal_to_common_close": facts["valuation_override_equal_rows"],
            },
            "The strategy values every holding at the common input close; no "
            "override exception is expected or stored (OPT02).",
        )
    )
    checks.append(
        _check(
            "database:holdings_valuation",
            facts["holdings_valuation_bad_rows"] == 0,
            0,
            facts["holdings_valuation_bad_rows"],
            "market_value equals quantity times COALESCE(valuation_price_override, "
            "input_prices.close).",
        )
    )
    checks.append(
        _check(
            "database:metadata_schema_version",
            _decode_json_scalar(facts["metadata_schema_version"]) == SCHEMA_VERSION,
            SCHEMA_VERSION,
            _decode_json_scalar(facts["metadata_schema_version"]),
            "run_metadata schema_version is the integer 3.",
        )
    )
    checks.append(
        _check(
            "database:metadata_contract_version",
            _decode_json_scalar(facts["metadata_contract_version"])
            == CONTRACT_VERSION,
            CONTRACT_VERSION,
            _decode_json_scalar(facts["metadata_contract_version"]),
            "run_metadata contract_version is the approved 2.1 contract.",
        )
    )
    checks.append(
        _check(
            "database:prestart",
            facts["prestart_rows"] == int(expected["cases"])
            and facts["prestart_bad_cases"] == 0,
            int(expected["cases"]),
            {
                "prestart_rows": facts["prestart_rows"],
                "bad_cases": facts["prestart_bad_cases"],
            },
            "Exactly one prestart state row exists for every case.",
        )
    )
    checks.append(
        _check(
            "database:prestart_target",
            facts["prestart_with_target"] == 0,
            0,
            facts["prestart_with_target"],
            "Prestart target_exposure is NULL.",
        )
    )
    checks.append(
        _check(
            "database:nav_accounting",
            facts["nav_accounting_bad_rows"] == 0,
            0,
            facts["nav_accounting_bad_rows"],
            "NAV equals cash plus sum(market_value) and actual_exposure equals "
            "sum(market_value)/NAV.",
        )
    )
    checks.append(
        _check(
            "database:holdings_weights",
            facts["holding_weight_bad_rows"] == 0,
            0,
            facts["holding_weight_bad_rows"],
            "Each holding actual_weight equals market_value/NAV.",
        )
    )
    checks.append(
        _check(
            "database:fill_costs",
            facts["fill_cost_bad_rows"] == 0,
            0,
            facts["fill_cost_bad_rows"],
            "Every fill cost equals fee plus slippage.",
        )
    )
    checks.append(
        _check(
            "database:positive_state",
            facts["nonpositive_state_rows"] == 0,
            0,
            facts["nonpositive_state_rows"],
            "NAV and performance_index are positive.",
        )
    )
    checks.append(
        _check(
            "database:metadata_keys",
            facts["metadata_missing_keys"] == 0,
            0,
            facts["metadata_missing_keys"],
            "All required run_metadata keys are present.",
        )
    )
    checks.append(
        _check(
            "database:state_timestamps",
            facts["state_duplicate_timestamps"] == 0,
            0,
            facts["state_duplicate_timestamps"],
            "case_state has one row per case/timestamp.",
        )
    )
    return checks


def _metadata_fingerprint_check(path: Path, fingerprint: str) -> dict[str, Any]:
    connection = _connect_readonly(path)
    try:
        raw = _scalar(
            connection,
            "SELECT value_json FROM run_metadata WHERE key='input_fingerprint'",
        )
    finally:
        connection.close()
    actual = None
    if raw is not None:
        try:
            actual = json.loads(str(raw))
        except ValueError:
            actual = raw
    return _check(
        "database:input_fingerprint",
        actual == fingerprint,
        fingerprint,
        actual,
        "run_metadata input_fingerprint matches this pipeline build.",
    )


# ---------------------------------------------------------------------------
# export validation
# ---------------------------------------------------------------------------


def _csv_rows(path: Path) -> int:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        try:
            next(reader)
        except StopIteration:
            return 0
        return sum(1 for _ in reader)


def _artifact_entry(path: Path, root: Path, *, kind: str, rows: int | None = None) -> dict[str, Any]:
    return {
        "path": _relative(path, root),
        "kind": kind,
        "rows": rows,
        "bytes": path.stat().st_size,
        "sha256": _sha256_file(path),
    }


def _validate_export(
    research_dir: Path, *, expected_cases: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    files = sorted(
        path.name for path in research_dir.iterdir() if path.is_file()
    ) if research_dir.is_dir() else []
    checks: list[dict[str, Any]] = [
        _check(
            "export:published_set",
            files == sorted(PUBLISHED_CSVS),
            list(PUBLISHED_CSVS),
            files,
            "Exactly the five approved research CSVs are published; diagnostics "
            "are suppressed and no historical CSV is copied.",
        )
    ]
    artifacts: list[dict[str, Any]] = []
    for name in PUBLISHED_CSVS:
        path = research_dir / name
        if not path.is_file():
            checks.append(
                _check(
                    f"export:file:{name}",
                    False,
                    "present",
                    "missing",
                    "A required fresh research output is missing.",
                )
            )
            continue
        rows = _csv_rows(path)
        kinds = {
            "summary.csv": "case_summary",
            "comparison.csv": "case_comparison",
            "annual.csv": "annual_performance",
            "regime.csv": "regime_periods",
            "underperformance_periods.csv": "underperformance_periods",
        }
        artifacts.append(
            _artifact_entry(path, research_dir, kind=kinds[name], rows=rows)
        )
        checks.append(
            _check(
                f"export:file:{name}",
                True,
                "present",
                {"rows": rows, "bytes": path.stat().st_size},
                "Required research output was derived from the new v2 database.",
            )
        )
    summary_rows = next(
        (item["rows"] for item in artifacts if item["path"] == "summary.csv"),
        0,
    )
    checks.append(
        _check(
            "export:summary_rows",
            int(summary_rows or 0) == int(expected_cases),
            int(expected_cases),
            summary_rows,
            "summary.csv has one row per executed case.",
        )
    )
    return artifacts, checks


def _normalise_external_verification(value: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not isinstance(value, Mapping):
        raise NativePipelineVerificationError(
            "native verifier must return a mapping of checks"
        )
    status = str(value.get("status", "")).lower()
    checks: list[dict[str, Any]] = []
    raw_checks = value.get("checks") or []
    if isinstance(raw_checks, Mapping):
        raw_checks = [
            {"check_id": key, **(item if isinstance(item, Mapping) else {"status": item})}
            for key, item in raw_checks.items()
        ]
    for item in raw_checks:
        if not isinstance(item, Mapping):
            continue
        check_status = str(item.get("status", "")).lower()
        checks.append(
            {
                "check_id": str(item.get("check_id") or "native_verify:check"),
                "status": "pass" if check_status in _PASS_STATUSES else "fail",
                "expected": _json_safe(item.get("expected")),
                "actual": _json_safe(item.get("actual")),
                "evidence": _clip(item.get("evidence") or ""),
            }
        )
    passed = status in _PASS_STATUSES and not _failed(checks)
    stale_gate = value.get("stale_path_audit")
    gate_complete = isinstance(stale_gate, Mapping) and bool(stale_gate)
    checks.append(
        _check(
            "native_verify:opt_gate",
            gate_complete,
            "independent OPT01-08 and stale-path audit evidence present",
            {
                "stale_path_audit": "present" if gate_complete else "missing",
                "status": status or "missing",
            },
            "Local finalization requires the independent OPT/stale-path gate, "
            "not only DB parity.",
        )
    )
    passed = passed and gate_complete
    checks.append(
        _check(
            "native_verify:overall",
            passed,
            "pass",
            status or "missing",
            "Independent v2-vs-comparator verification and OPT gate passed.",
        )
    )
    return _json_safe(value), checks


# ---------------------------------------------------------------------------
# documents
# ---------------------------------------------------------------------------


def _metadata_value(path: Path, key: str) -> Any:
    connection = _connect_readonly(path)
    try:
        raw = _scalar(
            connection,
            "SELECT value_json FROM run_metadata WHERE key=?",
            (key,),
        )
    finally:
        connection.close()
    return _decode_json_scalar(raw)


def _resolve_archive_root(value: str | Path) -> tuple[Path, Path]:
    path = Path(value).resolve()
    if path.is_file():
        if path.name != "research.sqlite":
            raise NativePipelineBuildError(
                f"reverify expects a Run directory or research.sqlite: {path}"
            )
        root = path.parent
    else:
        root = path
    db_path = root / "research.sqlite"
    if not db_path.is_file():
        # Accept a research output directory whose parent owns the DB.
        if root.name == "research" and (root.parent / "research.sqlite").is_file():
            root = root.parent
            db_path = root / "research.sqlite"
        else:
            raise NativePipelineBuildError(
                f"reverify target has no research.sqlite: {root}"
            )
    return root, db_path


def reverify_native_archive(
    archive_dir: str | Path,
    *,
    source_run_dir: Path | None = None,
    comparator_run_dir: Path | None = None,
    export: bool = True,
    deps: ReverifyDependencies | None = None,
) -> NativeReverifyResult:
    """Verify an existing native archive without executing any strategy.

    The candidate SQLite file is opened read-only.  No strategy, Runtime, or
    writer is constructed, no prior DB row is modified, and the existing
    ``research/verification.json``/CSV evidence is preserved.  A new
    ``reverify-<UTC>.json`` evidence file is written at the archive root.
    """

    root, db_path = _resolve_archive_root(archive_dir)
    deps = deps or default_reverify_dependencies()
    marker = _read_marker(root) if _marker_path(root).is_file() else {}
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    research_dir = root / "research"
    existing_verification_path = research_dir / "verification.json"
    existing_manifest_path = research_dir / "manifest.json"
    existing_verification_status = None
    existing_verification_sha = None
    if existing_verification_path.is_file():
        existing_verification_sha = _sha256_file(existing_verification_path)
        try:
            existing_verification_status = str(
                json.loads(existing_verification_path.read_text(encoding="utf-8")).get(
                    "status"
                )
            )
        except (OSError, ValueError):
            existing_verification_status = "unreadable"

    before_sha = _sha256_file(db_path)
    facts = database_facts(db_path)
    run_key = _metadata_value(db_path, "run_key")
    marker_run_id = marker.get("run_id")
    run_id = (
        str(marker_run_id)
        if marker_run_id
        else (str(run_key).rsplit("/", 1)[-1] if run_key else None)
    )
    expected = {
        "assets": EXPECTED_ASSETS,
        "cases": EXPECTED_CASES,
        "case_assets": EXPECTED_CASES,
        "input_prices": 40_032,
        "case_state": 360_360,
        "source_files": 10,
        "asset_holdings_max": 360_288,
        "decisions": 15_304,
        "fills": 14_314,
        "case_benchmarks": 88,
    }
    checks = _database_checks(facts, expected, fingerprint=str(marker.get("fingerprint") or ""))
    checks.append(
        _check(
            "reverify:candidate_db",
            True,
            "read-only existing research.sqlite",
            {
                "path": str(db_path),
                "sha256": before_sha,
                "bytes": db_path.stat().st_size,
            },
            "Candidate DB was inspected without execution or writes.",
        )
    )
    marker_fingerprint = marker.get("fingerprint")
    if marker_fingerprint:
        checks.append(_metadata_fingerprint_check(db_path, str(marker_fingerprint)))
    if marker_run_id and run_key:
        checks.append(
            _check(
                "reverify:marker_identity",
                run_key == marker.get("run_key"),
                marker.get("run_key"),
                run_key,
                "Staging marker and DB run identity agree.",
            )
        )

    lineage = verify_source_snapshot(source_run_dir)
    db_source_manifest = _metadata_value(db_path, "source_manifest_sha256")
    db_source_tree = _metadata_value(db_path, "source_snapshot_tree_sha256")
    checks.append(
        _check(
            "reverify:lineage_manifest",
            db_source_manifest == lineage["source_manifest_sha256"],
            lineage["source_manifest_sha256"],
            db_source_manifest,
            "Candidate DB metadata points at the frozen 0005 manifest hash.",
        )
    )
    checks.append(
        _check(
            "reverify:lineage_snapshot",
            db_source_tree == lineage["snapshot_tree_sha256"],
            lineage["snapshot_tree_sha256"],
            db_source_tree,
            "Candidate DB metadata points at the frozen 0005 snapshot tree hash.",
        )
    )

    comparator = (
        Path(comparator_run_dir)
        if comparator_run_dir is not None
        else default_comparator_run_dir()
    )
    external_value = _json_safe(
        deps.verify_native(
            db_path,
            source_0005=Path(lineage["source_run_dir"]),
            comparator_0007=comparator,
            expect_cases=EXPECTED_CASES,
        )
    )
    _, external_checks = _normalise_external_verification(external_value)
    checks.extend(external_checks)

    export_dir = None
    export_artifacts: list[dict[str, Any]] = []
    if export:
        export_dir = root / f"reverify-research-{stamp}"
        if export_dir.exists():
            raise NativePipelineConflictError(
                f"refusing to overwrite reverify export: {export_dir}"
            )
        export_result = deps.export_native(
            db_path,
            export_dir,
            include_diagnostics=False,
            include_periods=False,
        )
        if str(export_result.get("status", "")).lower() not in _PASS_STATUSES:
            checks.append(
                _check(
                    "reverify:export_status",
                    False,
                    "completed",
                    export_result.get("status"),
                    "Reverify export did not complete.",
                )
            )
        analysis_result = deps.build_analysis(
            db_path, export_dir, write_relative_paths=False
        )
        if str(analysis_result.get("status", "")).lower() not in _PASS_STATUSES:
            checks.append(
                _check(
                    "reverify:periods_status",
                    False,
                    "completed",
                    analysis_result.get("status"),
                    "Reverify period export did not complete.",
                )
            )
        export_artifacts, export_checks = _validate_export(
            export_dir, expected_cases=EXPECTED_CASES
        )
        checks.extend(export_checks)
    else:
        checks.append(
            _check(
                "reverify:export_status",
                True,
                "export skipped by explicit request",
                "skipped",
                "Existing research evidence is preserved; no export was written.",
            )
        )

    after_sha = _sha256_file(db_path)
    checks.append(
        _check(
            "reverify:database_immutable",
            after_sha == before_sha,
            before_sha,
            after_sha,
            "Reverify did not modify the candidate database.",
        )
    )
    failed = _failed(checks)
    status = "pass" if not failed else "fail"
    evidence_path = root / f"reverify-{stamp}.json"
    evidence = {
        "schema_version": SCHEMA_VERSION,
        "contract_version": CONTRACT_VERSION,
        "job_id": JOB_ID,
        "builder": BUILDER,
        "builder_version": BUILDER_VERSION,
        "mode": "reverify_existing_native_archive",
        "generated_at_utc": _utc_now(),
        "status": status,
        "failed": failed,
        "run_id": run_id,
        "run_key": run_key,
        "candidate": {
            "db_path": str(db_path),
            "sha256": after_sha,
            "bytes": db_path.stat().st_size,
            "schema_version": facts["user_version"],
            "counts": facts["counts"],
            "integrity_check": facts["integrity_check"],
            "views": facts["views"],
        },
        "existing_evidence": {
            "staging_status": marker.get("status"),
            "verification_path": (
                _relative(existing_verification_path, root)
                if existing_verification_path.is_file()
                else None
            ),
            "verification_status": existing_verification_status,
            "verification_sha256": existing_verification_sha,
            "manifest_path": (
                _relative(existing_manifest_path, root)
                if existing_manifest_path.is_file()
                else None
            ),
            "research_files": (
                sorted(
                    _relative(path, root)
                    for path in research_dir.iterdir()
                    if path.is_file()
                )
                if research_dir.is_dir()
                else []
            ),
        },
        "lineage": {
            "source_run_key": lineage["source_run_key"],
            "source_manifest_sha256": lineage["source_manifest_sha256"],
            "source_snapshot_tree_sha256": lineage["snapshot_tree_sha256"],
            "candidate_source_manifest_sha256": db_source_manifest,
            "candidate_source_snapshot_tree_sha256": db_source_tree,
        },
        "export": {
            "requested": export,
            "directory": None if export_dir is None else str(export_dir),
            "artifacts": export_artifacts,
        },
        "external_verification": external_value,
        "checks": _json_safe(checks),
        "publication": {
            "status": "withheld",
            "pages": False,
            "deploy": False,
            "official": False,
        },
        "catalog": {
            "status": "ready",
            "candidate_registration": "not_attempted",
            "reason": (
                "0005 has an authorized LITE/legacy_summary classification; "
                "reverify is verification-only and does not register or promote"
            ),
            "source_run_classification": source_run_classification(),
        },
        "limitations": [
            "Reverify never executes strategies or changes the candidate database.",
            "Existing verification/CSV evidence is preserved; this writes a separate reverify evidence file.",
            "A pass does not promote or publish the archive.",
        ],
    }
    _atomic_write_json(evidence_path, evidence)
    return NativeReverifyResult(
        status=status,
        directory=root,
        db_path=db_path,
        run_id=run_id,
        run_key=str(run_key) if run_key else None,
        verification_status=existing_verification_status or "missing",
        export_dir=export_dir,
        evidence_path=evidence_path,
        checks=tuple(_json_safe(checks)),
        message=None if status == "pass" else "reverify checks failed",
    )


@dataclass(frozen=True)
class CandidateBundleResult:
    status: str
    bundle_dir: Path
    research_dir: Path
    db_path: Path
    manifest_path: Path
    verification_path: Path
    evidence_path: Path
    exported_dir: Path
    published: bool = False
    official: bool = False

    def summary(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "candidate": True,
            "bundle_dir": str(self.bundle_dir),
            "research_dir": str(self.research_dir),
            "db_path": str(self.db_path),
            "manifest_path": str(self.manifest_path),
            "verification_path": str(self.verification_path),
            "evidence_path": str(self.evidence_path),
            "exported_dir": str(self.exported_dir),
            "published": False,
            "official": False,
        }


def _default_candidate_bundle_dir(staging_root: Path) -> Path:
    if staging_root.name.endswith(".native-staging"):
        return staging_root.with_name(
            staging_root.name[: -len(".native-staging")] + ".native-candidate"
        )
    return staging_root.with_name(staging_root.name + ".native-candidate")


def _read_export_artifacts(evidence: Mapping[str, Any]) -> tuple[Path, list[dict[str, Any]]]:
    export = evidence.get("export") or {}
    if not isinstance(export, Mapping):
        raise NativePipelineBuildError("reverify evidence has no export block")
    raw_dir = export.get("directory")
    if not isinstance(raw_dir, str) or not raw_dir:
        raise NativePipelineBuildError("reverify evidence has no export directory")
    exported = Path(raw_dir)
    artifacts = export.get("artifacts") or []
    if not isinstance(artifacts, list) or not artifacts:
        raise NativePipelineBuildError("reverify evidence has no export artifacts")
    for item in artifacts:
        if not isinstance(item, Mapping):
            raise NativePipelineBuildError("invalid reverify export artifact entry")
        name = str(item.get("path") or "")
        if not name:
            raise NativePipelineBuildError("reverify artifact lacks a filename")
        path = exported / name
        if not path.is_file():
            raise NativePipelineBuildError(f"reverify export is missing {path}")
        expected = str(item.get("sha256") or "")
        if expected and _sha256_file(path) != expected:
            raise NativePipelineBuildError(
                f"reverify export hash changed for {name}"
            )
    return exported, [dict(item) for item in artifacts]


def bundle_reverified_candidate(
    archive_dir: str | Path,
    *,
    evidence_path: Path | None = None,
    export_dir: Path | None = None,
    bundle_dir: Path | None = None,
) -> CandidateBundleResult:
    """Create a separate staged candidate bundle from passed reverify evidence.

    The candidate SQLite file stays in place and is never copied or modified.
    The bundle contains exactly the seven research outputs: five CSVs plus
    ``manifest.json`` and ``verification.json``.  It is explicitly staged and
    unpublished; original failure evidence and reverify evidence are preserved.
    """

    root, db_path = _resolve_archive_root(archive_dir)
    if evidence_path is None:
        candidates = sorted(root.glob("reverify-*.json"))
        if not candidates:
            raise NativePipelineBuildError(
                f"no reverify evidence found under {root}"
            )
        evidence_path = candidates[-1]
    evidence_path = Path(evidence_path).resolve()
    evidence = _read_json(evidence_path, label="reverify evidence")
    if str(evidence.get("status")) != "pass" or evidence.get("failed"):
        raise NativePipelineVerificationError(
            "candidate bundling requires a passed reverify evidence file"
        )
    evidence_sha = _sha256_file(evidence_path)
    candidate = evidence.get("candidate") or {}
    db_sha = _sha256_file(db_path)
    if str(candidate.get("sha256")) != db_sha:
        raise NativePipelineVerificationError(
            "candidate DB hash no longer matches the passed reverify evidence"
        )
    if export_dir is None:
        exported, export_artifacts = _read_export_artifacts(evidence)
    else:
        exported = Path(export_dir).resolve()
        _, export_artifacts = _read_export_artifacts(evidence)
        for item in export_artifacts:
            path = exported / str(item["path"])
            if not path.is_file() or _sha256_file(path) != str(item.get("sha256")):
                raise NativePipelineBuildError(
                    f"provided export directory does not match reverify evidence: {path}"
                )

    target = Path(bundle_dir).resolve() if bundle_dir else _default_candidate_bundle_dir(root)
    research_dir = target / "research"
    manifest_path = research_dir / "manifest.json"
    verification_path = research_dir / "verification.json"

    if target.exists():
        previous_manifest = _read_json(
            manifest_path, label="candidate manifest"
        )
        previous_verification = _read_json(
            verification_path, label="candidate verification"
        )
        if (
            str(previous_manifest.get("candidate_database", {}).get("sha256"))
            != db_sha
            or str(previous_verification.get("evidence_sha256")) != evidence_sha
            or str(previous_manifest.get("status")) != STATUS_STAGED
            or previous_manifest.get("published")
            or previous_manifest.get("official")
        ):
            raise NativePipelineConflictError(
                f"candidate bundle exists with different evidence: {target}"
            )
        return CandidateBundleResult(
            status=STATUS_STAGED,
            bundle_dir=target,
            research_dir=research_dir,
            db_path=db_path,
            manifest_path=manifest_path,
            verification_path=verification_path,
            evidence_path=evidence_path,
            exported_dir=exported,
        )

    research_dir.mkdir(parents=True, exist_ok=False)
    csv_entries: list[dict[str, Any]] = []
    for item in export_artifacts:
        name = str(item["path"])
        source = exported / name
        destination = research_dir / name
        shutil.copyfile(source, destination)
        if _sha256_file(destination) != _sha256_file(source):
            raise NativePipelineBuildError(
                f"candidate CSV copy differs from reverify export: {name}"
            )
        csv_entries.append(
            {
                "path": f"research/{name}",
                "kind": str(item.get("kind") or "research_csv"),
                "rows": item.get("rows"),
                "bytes": destination.stat().st_size,
                "sha256": _sha256_file(destination),
            }
        )

    original_failure = evidence.get("existing_evidence") or {}
    verification_document = {
        "schema_version": SCHEMA_VERSION,
        "contract_version": CONTRACT_VERSION,
        "job_id": JOB_ID,
        "builder": BUILDER,
        "builder_version": BUILDER_VERSION,
        "generated_at_utc": _utc_now(),
        "status": "pass",
        "candidate": True,
        "archived": False,
        "published": False,
        "official": False,
        "publication": {
            "status": "withheld",
            "pages": False,
            "deploy": False,
            "reason": "staged reverified candidate; official promotion requires user/GPT approval",
        },
        "run_id": evidence.get("run_id"),
        "run_key": evidence.get("run_key"),
        "evidence_path": str(evidence_path),
        "evidence_sha256": evidence_sha,
        "original_failure_verification": {
            "path": original_failure.get("verification_path"),
            "status": original_failure.get("verification_status"),
            "sha256": original_failure.get("verification_sha256"),
            "preserved": True,
        },
        "candidate_database": {
            "path": str(db_path),
            "sha256": db_sha,
            "bytes": db_path.stat().st_size,
            "schema_version": 3,
            "copied": False,
        },
        "like_for_like_benchmark": LIKE_FOR_LIKE_BENCHMARK,
        "external_verification": evidence.get("external_verification"),
        "checks": evidence.get("checks") or [],
        "limitations": [
            "Staged candidate; never published or officially promoted.",
            "Candidate SQLite was not copied or modified.",
            "Original failed research/verification.json and reverify evidence remain untouched.",
        ],
    }
    _atomic_write_json(verification_path, verification_document)
    verification_sha = _sha256_file(verification_path)

    code_sha = _metadata_value(db_path, "code_sha")
    code_files = _metadata_value(db_path, "code_files_sha256")
    verifier_path = REPO_ROOT / "src" / "backtest_lab" / "full_archive" / "native_verify.py"
    verifier_sha = _sha256_file(verifier_path) if verifier_path.is_file() else None
    artifacts = [
        *csv_entries,
        {
            "path": "research/verification.json",
            "kind": "candidate_verification_document",
            "bytes": verification_path.stat().st_size,
            "sha256": verification_sha,
        },
    ]
    manifest_document = {
        "schema_version": SCHEMA_VERSION,
        "contract_version": CONTRACT_VERSION,
        "manifest_version": 1,
        "job_id": JOB_ID,
        "builder": BUILDER,
        "builder_version": BUILDER_VERSION,
        "profile": PROFILE,
        "strategy_id": STRATEGY_ID,
        "revision": REVISION,
        "run_id": evidence.get("run_id"),
        "run_key": evidence.get("run_key"),
        "status": STATUS_STAGED,
        "candidate": True,
        "archived": False,
        "published": False,
        "official": False,
        "created_at_utc": _utc_now(),
        "candidate_database": {
            "path": str(db_path),
            "sha256": db_sha,
            "bytes": db_path.stat().st_size,
            "schema_version": 3,
            "copied": False,
            "note": "Durable candidate DB remains at the staging path; bytes unchanged.",
        },
        "original_run_code": {
            "code_sha": code_sha,
            "code_files_sha256": code_files,
        },
        "like_for_like_benchmark": LIKE_FOR_LIKE_BENCHMARK,
        "verifier_code": {
            "path": _relative(verifier_path, REPO_ROOT),
            "sha256": verifier_sha,
        },
        "reverify_evidence": {
            "path": str(evidence_path),
            "sha256": evidence_sha,
        },
        "original_failure_verification": {
            "path": original_failure.get("verification_path"),
            "status": original_failure.get("verification_status"),
            "sha256": original_failure.get("verification_sha256"),
            "preserved": True,
        },
        "export_source": {
            "directory": str(exported),
            "artifacts": export_artifacts,
        },
        "artifacts": artifacts,
        "verification": {
            "path": "research/verification.json",
            "sha256": verification_sha,
            "status": "pass",
        },
        "publication": {
            "status": "withheld",
            "pages": False,
            "deploy": False,
            "reason": "candidate bundle is staged, not official",
        },
        "catalog": {
            "status": "ready",
            "registration": "candidate_staging_only",
            "source_run_classification": source_run_classification(),
        },
        "integration": {
            "catalog_registration": "pending_staging_candidate",
            "report_preview": "not_run",
            "official_promotion": "withheld",
        },
    }
    _atomic_write_json(manifest_path, manifest_document)
    if _sha256_file(db_path) != db_sha:
        raise NativePipelineBuildError(
            "candidate SQLite changed during candidate bundling"
        )
    return CandidateBundleResult(
        status=STATUS_STAGED,
        bundle_dir=target,
        research_dir=research_dir,
        db_path=db_path,
        manifest_path=manifest_path,
        verification_path=verification_path,
        evidence_path=evidence_path,
        exported_dir=exported,
    )


def candidate_catalog_payload(bundle_dir: str | Path) -> dict[str, Any]:
    """Return a staging-only Catalog payload for a candidate bundle.

    The payload is built directly from the immutable v3 DB and the seven-file
    bundle.  ``parent_run_key`` is NULL by design for this staging candidate;
    0005 lineage and its user-authorized classification are recorded in
    settings instead.  ``input_hash`` is the stored
    ``run_metadata.input_fingerprint``, never the DB file hash.
    """

    target = Path(bundle_dir).resolve()
    research_dir = target / "research" if (target / "research").is_dir() else target
    manifest_path = research_dir / "manifest.json"
    manifest = _read_json(manifest_path, label="candidate manifest")
    if manifest.get("published") or manifest.get("official"):
        raise NativePipelineConflictError(
            "candidate bundle must not be published or official"
        )
    db_path = Path(str(manifest.get("candidate_database", {}).get("path") or ""))
    if not db_path.is_file():
        raise NativePipelineBuildError(
            f"candidate manifest database is missing: {db_path}"
        )
    connection = _connect_readonly(db_path)
    connection.row_factory = sqlite3.Row
    try:
        case_rows = [
            {key: row[key] for key in row.keys()}
            for row in connection.execute("SELECT * FROM cases ORDER BY case_id")
        ]
        asset_rows = [
            {key: row[key] for key in row.keys()}
            for row in connection.execute(
                "SELECT c.case_id, c.case_pk, a.asset_key, a.symbol, a.market, ca.role "
                "FROM case_assets ca JOIN cases c ON c.case_pk=ca.case_pk "
                "JOIN assets a ON a.asset_pk=ca.asset_pk "
                "ORDER BY c.case_id, ca.role, a.symbol"
            )
        ]
    finally:
        connection.close()
    if len(case_rows) != EXPECTED_CASES:
        raise NativePipelineBuildError(
            f"candidate catalog payload expected 72 cases, found {len(case_rows)}"
        )
    start_date = min(str(row["start_date"]) for row in case_rows)
    end_date = max(str(row["end_date"]) for row in case_rows)
    input_fingerprint = _metadata_value(db_path, "input_fingerprint")
    initial_settings = _metadata_value(db_path, "initial_settings")
    code_sha = _metadata_value(db_path, "code_sha")
    source_lineage = manifest.get("lineage") or {}

    cases = []
    for row in case_rows:
        parameters = row.get("parameters_json")
        metrics = row.get("metrics_json")
        cases.append(
            {
                "case_id": row["case_id"],
                "case_pk": int(row["case_pk"]),
                "label": row["label"],
                "kind": row["kind"],
                "parameters_json": _decode_json_scalar(parameters),
                "start_date": row["start_date"],
                "end_date": row["end_date"],
                "currency": row["currency"],
                "metric_basis": row["metric_basis"],
                "initial_cash": row["initial_cash"],
                "total_return": row["total_return"],
                "cagr": row["cagr"],
                "max_drawdown": row["max_drawdown"],
                "sharpe": row["sharpe"],
                "volatility": row["volatility"],
                "calmar": row["calmar"],
                "avg_exposure": row["avg_exposure"],
                "turnover": row["turnover"],
                "cost_total": row["cost_total"],
                "metrics_json": _decode_json_scalar(metrics),
            }
        )
    artifacts = []
    for path in sorted(research_dir.iterdir()):
        if not path.is_file():
            continue
        artifacts.append(
            {
                "path": _relative(path, target),
                "kind": (
                    "candidate_manifest"
                    if path.name == "manifest.json"
                    else "candidate_verification"
                    if path.name == "verification.json"
                    else "research_csv"
                ),
                "bytes": path.stat().st_size,
                "sha256": _sha256_file(path),
            }
        )
    return {
        "run": {
            "run_key": str(manifest.get("run_key")),
            "strategy_id": manifest.get("strategy_id"),
            "revision": manifest.get("revision"),
            "run_id": manifest.get("run_id"),
            "profile": PROFILE,
            "status": "staging",
            "purpose": "reverified_native_candidate",
            "execution_kind": "native_rerun_frozen_snapshot",
            "parent_run_key": None,
            "start_date": start_date,
            "end_date": end_date,
            "git_sha": code_sha,
            "input_hash": input_fingerprint,
            "schema_version": SCHEMA_VERSION,
            "archive_path": str(db_path),
            "manifest_hash": _sha256_file(manifest_path),
            "settings_json": {
                "initial_settings": initial_settings,
                "source_lineage": {
                    "source_run_key": source_lineage.get("source_run_key"),
                    "source_manifest_sha256": source_lineage.get("source_manifest_sha256"),
                    "source_snapshot_tree_sha256": source_lineage.get(
                        "source_snapshot_tree_sha256"
                    ),
                },
                "candidate_bundle": {
                    "bundle_dir": str(target),
                    "manifest_sha256": _sha256_file(manifest_path),
                    "verification_path": str(research_dir / "verification.json"),
                },
                "source_run_classification": source_run_classification(),
            },
            "registration_kind": "native",
        },
        "candidate": {
            "bundle_dir": str(target),
            "research_dir": str(research_dir),
            "manifest_path": str(manifest_path),
            "verification_path": str(research_dir / "verification.json"),
            "published": False,
            "official": False,
            "source_run_classification": source_run_classification(),
        },
        "cases": cases,
        "case_pk_by_id": {
            str(item["case_id"]): int(item["case_pk"]) for item in cases
        },
        "case_assets": [
            {
                "run_key": str(manifest.get("run_key")),
                "case_id": row["case_id"],
                "case_pk": int(row["case_pk"]),
                "asset_key": row["asset_key"],
                "symbol": row["symbol"],
                "market": row["market"],
                "role": row["role"],
            }
            for row in asset_rows
        ],
        "artifacts": [
            {
                "run_key": str(manifest.get("run_key")),
                **item,
            }
            for item in artifacts
        ],
    }


def _existing_catalog_dimensions(
    catalog_path: str | Path,
    strategy_id: str,
    revision: str,
) -> dict[str, Any]:
    """Read authoritative existing strategy/revision dimension values.

    Missing Catalog/tables/rows return an empty mapping.  Existing values are
    never overwritten by candidate registration.
    """

    path = Path(catalog_path)
    if not path.is_file():
        return {}
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        result: dict[str, Any] = {}
        if "strategies" in tables:
            row = connection.execute(
                "SELECT strategy_id,name,description FROM strategies "
                "WHERE strategy_id=?",
                (strategy_id,),
            ).fetchone()
            if row is not None:
                if str(row[0]) != strategy_id:
                    raise NativePipelineConflictError(
                        f"Catalog strategy id mismatch: {row[0]!r}"
                    )
                result.update({"name": row[1], "description": row[2]})
        if "strategy_revisions" in tables:
            row = connection.execute(
                "SELECT strategy_id,revision,spec_path,purpose "
                "FROM strategy_revisions WHERE strategy_id=? AND revision=?",
                (strategy_id, revision),
            ).fetchone()
            if row is not None:
                if str(row[0]) != strategy_id or str(row[1]) != revision:
                    raise NativePipelineConflictError(
                        f"Catalog revision identity mismatch: {row[0]!r}/{row[1]!r}"
                    )
                result.update({"spec_path": row[2], "purpose": row[3]})
        return result
    finally:
        connection.close()


def register_candidate_catalog(
    bundle_dir: str | Path,
    catalog_path: str | Path,
) -> Any:
    """Atomically register the staging candidate into a Catalog database.

    Existing strategy/revision dimension values are reused exactly; they are
    never overwritten.  The Run remains ``status='staging'``; no parent FK is
    created and no official promotion is requested.  The frozen 0005 Run's
    authorized classification is recorded in settings.
    """

    from . import catalog as catalog_module

    payload = candidate_catalog_payload(bundle_dir)
    run = payload["run"]
    existing = _existing_catalog_dimensions(
        catalog_path,
        str(run["strategy_id"]),
        str(run["revision"]),
    )
    name = (
        existing["name"]
        if "name" in existing and existing["name"] is not None
        else "Gold Trend Research"
    )
    description = (
        existing["description"]
        if "description" in existing
        else "Gold trend concept study"
    )
    spec_path = (
        existing["spec_path"]
        if "spec_path" in existing
        else "doc/strategies/20261127-gold-trend-research-r01.md"
    )
    revision_purpose = (
        existing["purpose"]
        if "purpose" in existing
        else "reverified native candidate"
    )
    registration = catalog_module.CatalogRegistration(
        strategy=catalog_module.StrategyRecord(
            strategy_id=str(run["strategy_id"]),
            name=str(name),
            description=description,
        ),
        revision=catalog_module.RevisionRecord(
            strategy_id=str(run["strategy_id"]),
            revision=str(run["revision"]),
            spec_path=str(spec_path) if spec_path is not None else None,
            purpose=revision_purpose,
        ),
        run=catalog_module.RunRecord(
            run_key=str(run["run_key"]),
            strategy_id=str(run["strategy_id"]),
            revision=str(run["revision"]),
            run_id=str(run["run_id"]),
            profile=str(run["profile"]),
            status="staging",
            execution_kind=str(run["execution_kind"]),
            registration_kind="native",
            purpose=str(run["purpose"]),
            parent_run_key=None,
            start_date=run["start_date"],
            end_date=run["end_date"],
            git_sha=run["git_sha"],
            input_hash=run["input_hash"],
            schema_version=int(run["schema_version"]),
            archive_path=str(run["archive_path"]),
            manifest_hash=run["manifest_hash"],
            settings_json=run["settings_json"],
        ),
        cases=tuple(
            catalog_module.CaseRecord(
                **{
                    "case_id": str(item["case_id"]),
                    "label": str(item["label"]),
                    "kind": item["kind"],
                    "parameters_json": item["parameters_json"],
                    "start_date": item["start_date"],
                    "end_date": item["end_date"],
                    "currency": item["currency"],
                    "metric_basis": item["metric_basis"],
                    "initial_cash": item["initial_cash"],
                    "total_return": item["total_return"],
                    "cagr": item["cagr"],
                    "max_drawdown": item["max_drawdown"],
                    "sharpe": item["sharpe"],
                    "volatility": item["volatility"],
                    "calmar": item["calmar"],
                    "avg_exposure": item["avg_exposure"],
                    "turnover": item["turnover"],
                    "cost_total": item["cost_total"],
                    "metrics_json": item["metrics_json"],
                    **(
                        {"case_pk": int(item["case_pk"])}
                        if "case_pk"
                        in {field.name for field in dataclass_fields(catalog_module.CaseRecord)}
                        else {}
                    ),
                }
            )
            for item in payload["cases"]
        ),
        case_assets=tuple(
            catalog_module.CaseAssetRecord(
                **{
                    "run_key": str(item["run_key"]),
                    "case_id": str(item["case_id"]),
                    "asset_key": str(item["asset_key"]),
                    "symbol": str(item["symbol"]),
                    "role": str(item["role"]),
                    "market": item["market"],
                    **(
                        {"case_pk": int(item["case_pk"])}
                        if "case_pk"
                        in {
                            field.name
                            for field in dataclass_fields(
                                catalog_module.CaseAssetRecord
                            )
                        }
                        else {}
                    ),
                }
            )
            for item in payload["case_assets"]
        ),
        artifacts=tuple(
            catalog_module.ArtifactRecord(
                run_key=str(item["run_key"]),
                artifact_path=str(item["path"]),
                kind=str(item["kind"]),
                bytes=item["bytes"],
                sha256=item["sha256"],
            )
            for item in payload["artifacts"]
        ),
    )
    return catalog_module.register_run(catalog_path, registration)


def repair_candidate_catalog_registration(
    bundle_dir: str | Path,
    catalog_path: str | Path,
) -> Any:
    """Transactionally repair only this staging candidate's Catalog case_pks.

    Requires CatalogLoader's explicit native-case_pk repair API.  It must
    delete and reinsert only the payload run_key inside one transaction while
    preserving strategy/revision dimensions and leaving 0007/other runs alone.
    """

    payload = candidate_catalog_payload(bundle_dir)
    from . import catalog as catalog_module

    repair = getattr(catalog_module, "repair_native_case_pks", None)
    if repair is None:
        raise NativePipelineConflictError(
            "CatalogLoader must expose repair_native_case_pks(catalog_path, payload) "
            "to repair the staging candidate without touching other runs"
        )
    return repair(catalog_path, payload)


def refresh_candidate_catalog_settings(
    bundle_dir: str | Path,
    catalog_path: str | Path,
) -> dict[str, Any]:
    """Transactionally refresh only this staging candidate's settings_json.

    Removes ``OBSOLETE_CANDIDATE_SETTINGS_KEYS`` and records the
    user-authorized 0005 LITE/legacy_summary classification.  The transaction
    updates exactly one ``runs`` row: run_pk, profile, status, registration
    kind, schema version, cases, case_assets, artifacts and every other Run are
    untouched.  A repeated call is a no-op.
    """

    payload = candidate_catalog_payload(bundle_dir)
    run = payload["run"]
    run_key = str(run["run_key"])
    expected_settings = run.get("settings_json")
    if not isinstance(expected_settings, Mapping):
        raise NativePipelineValueError(
            "candidate payload settings_json must be an object"
        )
    expected_json = _canonical_settings_json(
        expected_settings, "candidate payload settings_json"
    )
    classification = expected_settings.get("source_run_classification")
    expected_source_key = f"{STRATEGY_ID}/{REVISION}/{SOURCE_RUN_ID}"
    if (
        not isinstance(classification, Mapping)
        or classification.get("run_key") != expected_source_key
    ):
        raise NativePipelineConflictError(
            "candidate settings_json does not record the authorized 0005 "
            "source classification"
        )

    catalog = Path(catalog_path)
    if not catalog.is_file():
        raise NativePipelineConflictError(f"Catalog does not exist: {catalog}")
    connection = sqlite3.connect(catalog)
    try:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT run_pk,profile,status,execution_kind,registration_kind,"
            "schema_version,settings_json FROM runs WHERE run_key=?",
            (run_key,),
        ).fetchone()
        if row is None:
            raise NativePipelineConflictError(
                f"candidate Run {run_key!r} is not registered in the Catalog"
            )
        (
            run_pk,
            profile,
            status,
            execution_kind,
            registration_kind,
            schema_version,
            old_text,
        ) = row
        if (
            str(profile) != str(run["profile"])
            or str(status) != "staging"
            or str(execution_kind) != str(run["execution_kind"])
            or str(registration_kind) != "native"
            or int(schema_version) != int(run["schema_version"])
        ):
            raise NativePipelineConflictError(
                f"candidate Run {run_key!r} identity does not match the "
                "payload; refusing to update settings_json"
            )
        old_text = str(old_text or "")
        try:
            old_settings = json.loads(old_text) if old_text else {}
        except json.JSONDecodeError as exc:
            raise NativePipelineConflictError(
                f"candidate Run {run_key!r} settings_json is not valid JSON"
            ) from exc
        if not isinstance(old_settings, dict):
            raise NativePipelineConflictError(
                f"candidate Run {run_key!r} settings_json is not an object"
            )
        blocker_removed = False
        for key in OBSOLETE_CANDIDATE_SETTINGS_KEYS:
            if key in old_settings:
                del old_settings[key]
                blocker_removed = True
        old_settings["source_run_classification"] = dict(classification)
        target_json = _canonical_settings_json(
            old_settings, "refreshed candidate settings_json"
        )
        if target_json != expected_json:
            raise NativePipelineConflictError(
                "candidate settings refresh would change keys other than the "
                "obsolete blocker and source classification"
            )
        changed = target_json != old_text
        if changed:
            updated = connection.execute(
                "UPDATE runs SET settings_json=? WHERE run_pk=? AND run_key=?",
                (target_json, int(run_pk), run_key),
            )
            if updated.rowcount != 1:
                raise NativePipelineConflictError(
                    f"candidate Run {run_key!r} settings update affected "
                    f"{updated.rowcount} rows"
                )
        counts = {
            table: connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE run_pk=?", (run_pk,)
            ).fetchone()[0]
            for table in ("cases", "case_assets", "artifacts")
        }
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()

    return {
        "run_key": run_key,
        "run_pk": int(run_pk),
        "changed": bool(changed),
        "blocker_removed": blocker_removed,
        "previous_settings_sha256": hashlib.sha256(
            old_text.encode("utf-8")
        ).hexdigest(),
        "settings_sha256": hashlib.sha256(target_json.encode("utf-8")).hexdigest(),
        "source_run_classification": dict(classification),
        "preserved_counts": counts,
    }


def _write_verification(
    *,
    directory: Path,
    result: NativePipelineResult | None = None,
    status: str,
    checks: Sequence[Mapping[str, Any]],
    message: str | None,
    job_id: str = JOB_ID,
) -> dict[str, Any]:
    document = {
        "schema_version": SCHEMA_VERSION,
        "contract_version": CONTRACT_VERSION,
        "builder": BUILDER,
        "builder_version": BUILDER_VERSION,
        "job_id": job_id,
        "generated_at_utc": _utc_now(),
        "status": status,
        "checks": _json_safe(checks),
        "failed": _failed(checks),
        "message": message,
    }
    path = directory / "verification.json"
    _atomic_write_json(path, document)
    return {
        "path": _relative(path, directory.parent),
        "status": status,
        "sha256": _sha256_file(path),
        "bytes": path.stat().st_size,
        "failed": _json_safe(_failed(checks)),
    }


def _write_manifest(
    *,
    directory: Path,
    run_id: str,
    run_key: str,
    status: str,
    archived: bool,
    lineage: Mapping[str, Any],
    inputs: Sequence[Any],
    facts: Mapping[str, Any],
    expected: Mapping[str, int],
    research_artifacts: Sequence[Mapping[str, Any]],
    verification_entry: Mapping[str, Any],
    checks: Sequence[Mapping[str, Any]],
    fingerprint: str,
    git: Mapping[str, Any],
    code_hashes: Mapping[str, Any],
    external_verification: Mapping[str, Any],
) -> Path:
    db_artifact = {
        "path": "research.sqlite",
        "kind": "run_database",
        "bytes": facts["bytes"],
        "sha256": facts["sha256"],
    }
    artifacts = [
        db_artifact,
        *[
            {
                "path": f"research/{item['path']}",
                "kind": item["kind"],
                "rows": item.get("rows"),
                "bytes": item["bytes"],
                "sha256": item["sha256"],
            }
            for item in research_artifacts
        ],
        {
            "path": verification_entry["path"],
            "kind": "verification_document",
            "bytes": verification_entry["bytes"],
            "sha256": verification_entry["sha256"],
        },
    ]
    source_inputs = [
        {
            "symbol": spec.symbol,
            "source_path": f"runs/{STRATEGY_ID}/{REVISION}/{SOURCE_RUN_ID}/"
            f"source_snapshot/{spec.source.name}",
            "sha256": spec.sha256,
            "bytes": int(spec.bytes),
            "rows": int(spec.rows),
            "coverage_start": str(spec.start.date()),
            "coverage_end": str(spec.end.date()),
            "calendar_sha256": concept_run._calendar_sha256(spec.calendar),
        }
        for spec in inputs
    ]
    calibration = []
    for item in lineage.get("calibration") or []:
        calibration.append(
            {
                "case_id": item.get("case_id"),
                "asset": item.get("asset"),
                "desired_exposure": item.get("desired_exposure"),
                "target": item.get("target"),
                "achieved": item.get("achieved"),
                "difference": item.get("difference"),
                "ex_post_full_sample_match": True,
            }
        )
    document = {
        "schema_version": SCHEMA_VERSION,
        "contract_version": CONTRACT_VERSION,
        "manifest_version": 1,
        "builder": BUILDER,
        "builder_version": BUILDER_VERSION,
        "job_id": JOB_ID,
        "profile": PROFILE,
        "strategy_id": STRATEGY_ID,
        "revision": REVISION,
        "run_id": run_id,
        "run_key": run_key,
        "status": status,
        "archived": archived,
        "published": False,
        "official": False,
        "publication": {
            "status": "withheld",
            "pages": False,
            "deploy": False,
            "reason": "official promotion requires separate user/GPT approval",
        },
        "integration": {
            "catalog_registration": "pending",
            "report_preview": "not_run",
            "official_promotion": "withheld",
            "source_run_classification": source_run_classification(),
            "requires_separate_steps": True,
            "database_path": "research.sqlite",
            "manifest_path": "research/manifest.json",
            "verification_path": "research/verification.json",
        },
        "created_at_utc": _utc_now(),
        "fingerprint": fingerprint,
        "execution": {
            "kind": "native_rerun_frozen_snapshot",
            "command": "python -m backtest_lab.full_archive.native_pipeline",
            "cases_executed": int(expected.get("cases", EXPECTED_CASES)),
            "calibration": "concept_engine.calibrate unchanged (scipy brentq then bisection fallback)",
            "raw_result_csv_intermediates": False,
            "historical_detail_import": False,
        },
        "lineage": {
            "source_run_key": lineage["source_run_key"],
            "source_run_id": SOURCE_RUN_ID,
            "parent_run_key": lineage["source_run_key"],
            "source_manifest_sha256": lineage["source_manifest_sha256"],
            "source_snapshot_tree_sha256": lineage["snapshot_tree_sha256"],
            "source_snapshot_file_count": lineage["snapshot_file_count"],
            "source_snapshot_files": lineage["snapshot_files"],
            "comparator_run_key": f"{STRATEGY_ID}/{REVISION}/{COMPARATOR_RUN_ID}",
            "copied_detailed_results": False,
            "migrated_rows": False,
            "old_archives_modified": False,
        },
        "config": _initial_settings(),
        "inputs": source_inputs,
        "calibration": calibration,
        "counts": {
            "assets": int(facts["counts"].get("assets", 0)),
            "cases": int(facts["counts"].get("cases", 0)),
            "case_assets": int(facts["counts"].get("case_assets", 0)),
            "input_prices": int(facts["counts"].get("input_prices", 0)),
            "case_state": int(facts["counts"].get("case_state", 0)),
            "asset_holdings": int(facts["counts"].get("asset_holdings", 0)),
            "asset_holdings_dense_max": int(
                expected.get("asset_holdings_max", 0)
            ),
            "holdings_zero_rows": int(facts.get("holdings_zero_rows", 0)),
            "valuation_override_rows": int(
                facts.get("valuation_override_rows", 0)
            ),
            "decisions": int(facts["counts"].get("decisions", 0)),
            "decision_targets": int(facts["counts"].get("decision_targets", 0)),
            "fills": int(facts["counts"].get("fills", 0)),
            "case_benchmarks": int(facts["counts"].get("case_benchmarks", 0)),
            "source_files": int(facts["counts"].get("source_files", 0)),
            "expected": dict(expected),
        },
        "database": {
            "path": "research.sqlite",
            "sha256": facts["sha256"],
            "bytes": facts["bytes"],
            "schema_version": facts["user_version"],
            "integrity_check": facts["integrity_check"],
            "foreign_key_violations": facts["foreign_key_violations"],
            "views": facts["views"],
            "hash_recorded_external_to_database": True,
        },
        "artifacts": artifacts,
        "verification": {
            "path": verification_entry["path"],
            "sha256": verification_entry["sha256"],
            "status": verification_entry["status"],
        },
        "external_verification": _json_safe(external_verification),
        "checks": {
            "total": len(checks),
            "passed": sum(
                1
                for item in checks
                if str(item.get("status", "")).lower() in _PASS_STATUSES
            ),
            "failed": _failed(checks),
        },
        "code": {
            "builder": BUILDER,
            "builder_version": BUILDER_VERSION,
            "git": _json_safe(git),
            "files": _json_safe(code_hashes),
        },
        "environment": {
            "platform": platform.platform(),
            "versions": _versions(),
            "executable": sys.executable,
        },
        "limitations": [
            "No external/off-host backup is claimed.",
            "Local archive finalization is an atomic directory rename; it is not publication or official promotion.",
            "No Pages/deploy/publication was performed.",
            "Historical 0005/0007 detailed rows were not read or copied.",
            "The frozen source snapshot remains the property of 0005.",
        ],
    }
    path = directory / "manifest.json"
    _atomic_write_json(path, document)
    return path


# ---------------------------------------------------------------------------
# public build
# ---------------------------------------------------------------------------


def _staging_result(
    *,
    staging_dir: Path,
    final_dir: Path,
    run_id: str,
    run_key: str,
    status: str,
    archived: bool,
    checks: Sequence[Mapping[str, Any]] = (),
    message: str | None = None,
) -> NativePipelineResult:
    db_path = staging_dir / "research.sqlite"
    research_dir = staging_dir / "research"
    manifest_path = research_dir / "manifest.json"
    verification_path = research_dir / "verification.json"
    return NativePipelineResult(
        status=status,
        run_id=run_id,
        run_key=run_key,
        run_dir=staging_dir,
        final_dir=final_dir,
        staging_dir=staging_dir,
        archived=archived,
        published=False,
        official=False,
        db_path=db_path if db_path.is_file() else None,
        manifest_path=manifest_path if manifest_path.is_file() else None,
        verification_path=verification_path if verification_path.is_file() else None,
        research_dir=research_dir if research_dir.is_dir() else None,
        checks=tuple(_json_safe(list(checks))),
        message=message,
    )


def build_native_run(
    *,
    source_run_dir: Path | None = None,
    requested_run_id: str | None = None,
    finalize: bool = True,
    export: bool = True,
    validate: bool = True,
    deps: NativeDependencies | None = None,
    run_root: Path | None = None,
) -> NativePipelineResult:
    """Rerun all 72 cases natively and stage/verify/finalize a v2 Run DB.

    ``finalize`` performs only the local durable-directory rename after every
    check.  It never publishes, deploys Pages, or marks the Run official.
    """

    if not export and finalize:
        raise NativePipelineValueError(
            "local finalization requires fresh research exports; pass finalize=False"
        )
    run_root = Path(run_root or default_run_root()).resolve()
    deps = deps or default_dependencies()

    lineage = verify_source_snapshot(source_run_dir)
    inputs = deps.load_inputs(Path(lineage["snapshot_dir"]))
    if len(inputs) != EXPECTED_ASSETS:
        raise NativePipelineBuildError(
            f"expected {EXPECTED_ASSETS} inputs, loaded {len(inputs)}"
        )
    for spec in inputs:
        expected_hash = lineage["input_sha256"].get(spec.symbol)
        if expected_hash != spec.sha256:
            raise NativePipelineBuildError(
                f"{spec.symbol}: loaded input hash differs from the frozen snapshot"
            )
        if lineage["input_rows"].get(spec.symbol) not in (None, int(spec.rows)):
            raise NativePipelineBuildError(
                f"{spec.symbol}: loaded rows differ from the frozen snapshot"
            )
        if lineage["input_calendars"].get(spec.symbol) not in (
            None,
            concept_run._calendar_sha256(spec.calendar),
        ):
            raise NativePipelineBuildError(
                f"{spec.symbol}: loaded calendar differs from the frozen snapshot"
            )

    run_id = allocate_run_id(requested=requested_run_id, run_root=run_root)
    final_dir = run_root / run_id
    if final_dir.exists():
        raise NativePipelineConflictError(
            f"refusing to overwrite an existing run directory: {final_dir}"
        )
    code_hashes = _code_hashes()
    git = _git_metadata()
    fingerprint = _input_fingerprint(lineage, inputs, code_hashes)
    staging_dir, existing_state = _prepare_staging(
        run_root, run_id=run_id, fingerprint=fingerprint
    )
    run_key = f"{STRATEGY_ID}/{REVISION}/{run_id}"

    if existing_state is not None:
        if finalize:
            manifest_path = staging_dir / "research" / "manifest.json"
            manifest = _read_json(manifest_path, label="staged manifest")
            if (
                str(manifest.get("status")) != STATUS_COMPLETED
                or not bool(manifest.get("archived"))
                or manifest.get("published")
                or manifest.get("official")
            ):
                manifest["status"] = STATUS_COMPLETED
                manifest["archived"] = True
                manifest["published"] = False
                manifest["official"] = False
                manifest["publication"] = {
                    "status": "withheld",
                    "pages": False,
                    "deploy": False,
                    "reason": "official promotion requires separate user/GPT approval",
                }
                _atomic_write_json(manifest_path, manifest)
            current_marker = _read_marker(staging_dir) or {}
            current_marker["manifest"] = {
                "path": "research/manifest.json",
                "sha256": _sha256_file(manifest_path),
            }
            _write_marker(staging_dir, current_marker)
            _finalize_archive(staging_dir, final_dir, current_marker)
            return _staging_result(
                staging_dir=final_dir,
                final_dir=final_dir,
                run_id=run_id,
                run_key=run_key,
                status=STATUS_COMPLETED,
                archived=True,
                message="reused a verified durable stage and finalized locally",
            )
        return _staging_result(
            staging_dir=staging_dir,
            final_dir=final_dir,
            run_id=run_id,
            run_key=run_key,
            status=STATUS_STAGED,
            archived=False,
            message="reused a verified durable stage",
        )

    staging_dir.mkdir(parents=True, exist_ok=False)
    marker: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "builder": BUILDER,
        "builder_version": BUILDER_VERSION,
        "job_id": JOB_ID,
        "run_id": run_id,
        "run_key": run_key,
        "fingerprint": fingerprint,
        "status": "building",
        "created_at_utc": _utc_now(),
        "final_dir": str(final_dir),
        "source_run_key": lineage["source_run_key"],
        "source_snapshot_tree_sha256": lineage["snapshot_tree_sha256"],
        "published": False,
        "official": False,
        "archived": False,
        "publication": {
            "status": "withheld",
            "pages": False,
            "deploy": False,
        },
        "integration": {
            "catalog_registration": "pending",
            "report_preview": "not_run",
            "official_promotion": "withheld",
        },
        "promotion": {"status": "withheld", "target": str(final_dir)},
    }
    _write_marker(staging_dir, marker)
    writer = None
    db_path = staging_dir / "research.sqlite"
    try:
        writer = deps.writer_class(db_path)
        metadata = _writer_metadata(
            run_id=run_id,
            lineage=lineage,
            fingerprint=fingerprint,
            code_hashes=code_hashes,
            git=git,
        )
        writer.initialize(
            metadata,
            _asset_rows(),
            _input_price_frame(inputs),
            source_files=_source_file_rows(lineage),
        )

        registered: set[str] = set()
        finished: set[str] = set()
        case_ids: set[str] = set()

        def observer_factory(
            case_id: str, symbol: str, kind: str, strategy: Any
        ) -> Any:
            if case_id in registered:
                raise NativePipelineBuildError(
                    f"case registered twice: {case_id}"
                )
            definition = _case_definition(case_id, symbol, kind, strategy)
            writer.register_case(
                definition["case"],
                case_assets=definition["case_assets"],
                benchmarks=definition["benchmarks"],
            )
            registered.add(case_id)
            case_ids.add(case_id)
            return writer.observer(case_id, strategy)

        def finish_case(case_id: str, result: Any, summary: Mapping[str, Any]) -> None:
            if case_id not in registered:
                raise NativePipelineBuildError(
                    f"case finished without registration: {case_id}"
                )
            writer.finish_case(case_id, result, _case_metrics(summary))
            finished.add(case_id)

        cases = deps.execute_inputs(
            inputs,
            observer_factory=observer_factory,
            finish_case=finish_case,
        )
        executed = [str(getattr(case, "case_id")) for case in cases]
        if len(executed) != EXPECTED_CASES:
            raise NativePipelineBuildError(
                f"expected {EXPECTED_CASES} executed cases, got {len(executed)}"
            )
        if set(executed) != registered or set(executed) != finished:
            raise NativePipelineBuildError(
                "executed, registered, and finished case sets differ"
            )

        finished_path = Path(writer.finish())
        if finished_path.resolve() != db_path.resolve():
            raise NativePipelineBuildError(
                f"writer finished unexpected path: {finished_path}"
            )
        writer = None

        expected = _expected_counts(lineage, inputs)
        facts = database_facts(db_path)
        checks: list[dict[str, Any]] = [
            _check(
                "staging:durable_creation",
                staging_dir.is_dir() and not final_dir.exists(),
                "new staging directory, final absent",
                {
                    "staging": str(staging_dir),
                    "final_exists": final_dir.exists(),
                },
                "A new durable staging directory was created without overwriting "
                "any prior archive or staging path.",
            ),
            _check(
                "source:snapshot_files",
                lineage["snapshot_file_count"]
                == len(lineage["snapshot_files"])
                == 9,
                9,
                lineage["snapshot_file_count"],
                "The frozen 0005 source snapshot has its nine files.",
            ),
            _check(
                "source:input_hashes",
                all(
                    lineage["input_sha256"].get(spec.symbol) == spec.sha256
                    for spec in inputs
                ),
                8,
                sum(
                    1
                    for spec in inputs
                    if lineage["input_sha256"].get(spec.symbol) == spec.sha256
                ),
                "All eight loaded CSVs hash-match the frozen 0005 snapshot.",
            ),
            _check(
                "run:cases_executed",
                len(executed) == EXPECTED_CASES and len(set(executed)) == EXPECTED_CASES,
                EXPECTED_CASES,
                len(executed),
                "All 72 real cases ran, including the 24 ex-post calibrated matches.",
            ),
        ]
        checks.extend(_database_checks(facts, expected, fingerprint=fingerprint))
        checks.append(_metadata_fingerprint_check(db_path, fingerprint))

        external_value: dict[str, Any] = {}
        if validate:
            external_value = _json_safe(
                deps.verify_native(
                    db_path,
                    source_0005=Path(lineage["source_run_dir"]),
                    comparator_0007=default_comparator_run_dir(),
                    expect_cases=EXPECTED_CASES,
                )
            )
            _, external_checks = _normalise_external_verification(external_value)
            checks.extend(external_checks)
        else:
            checks.append(
                _check(
                    "native_verify:overall",
                    False,
                    "independent verification enabled",
                    "disabled",
                    "Promotion is refused when independent verification is disabled.",
                )
            )

        research_dir = staging_dir / "research"
        if export:
            if research_dir.exists() and any(research_dir.iterdir()):
                raise NativePipelineConflictError(
                    f"refusing to overwrite research outputs: {research_dir}"
                )
            export_result = deps.export_native(
                db_path,
                research_dir,
                include_diagnostics=False,
                include_periods=False,
            )
            if str(export_result.get("status", "")).lower() not in _PASS_STATUSES:
                checks.append(
                    _check(
                        "export:native_exporter",
                        False,
                        "completed",
                        export_result.get("status"),
                        "Native v2 exporter did not complete.",
                    )
                )
            analysis_result = deps.build_analysis(
                db_path, research_dir, write_relative_paths=False
            )
            if str(analysis_result.get("status", "")).lower() not in _PASS_STATUSES:
                checks.append(
                    _check(
                        "export:periods",
                        False,
                        "completed",
                        analysis_result.get("status"),
                        "Period exporter did not complete.",
                    )
                )
            artifacts, export_checks = _validate_export(
                research_dir, expected_cases=int(expected["cases"])
            )
            checks.extend(export_checks)
        else:
            artifacts = []
            checks.append(
                _check(
                    "export:published_set",
                    False,
                    "five approved research CSVs",
                    "export disabled",
                    "A completed Run must publish the approved research outputs.",
                )
            )

        failed = _failed(checks)
        verification_entry = _write_verification(
            directory=research_dir,
            status="fail" if failed else "pass",
            checks=checks,
            message=(
                "verification failed before local finalization: "
                + ", ".join(failed[:10])
                if failed
                else None
            ),
        )
        if failed:
            raise NativePipelineVerificationError(
                "native archive verification failed before local finalization: "
                + ", ".join(failed[:10])
            )

        status = STATUS_COMPLETED if finalize else STATUS_STAGED
        manifest_path = _write_manifest(
            directory=research_dir,
            run_id=run_id,
            run_key=run_key,
            status=status,
            archived=finalize,
            lineage=lineage,
            inputs=inputs,
            facts=facts,
            expected=expected,
            research_artifacts=artifacts,
            verification_entry=verification_entry,
            checks=checks,
            fingerprint=fingerprint,
            git=git,
            code_hashes=code_hashes,
            external_verification=external_value,
        )
        marker.update(
            {
                "status": _STAGE_VERIFIED if finalize else STATUS_STAGED,
                "archived": False,
                "published": False,
                "official": False,
                "verified_at_utc": _utc_now(),
                "database": {
                    "path": "research.sqlite",
                    "sha256": facts["sha256"],
                    "bytes": facts["bytes"],
                },
                "manifest": {
                    "path": "research/manifest.json",
                    "sha256": _sha256_file(manifest_path),
                },
                "verification": {
                    "path": verification_entry["path"],
                    "sha256": verification_entry["sha256"],
                },
                "counts": facts["counts"],
            }
        )
        _write_marker(staging_dir, marker)

        if not finalize:
            return _staging_result(
                staging_dir=staging_dir,
                final_dir=final_dir,
                run_id=run_id,
                run_key=run_key,
                status=STATUS_STAGED,
                archived=False,
                checks=checks,
            )

        # Re-check uniqueness immediately before the atomic local rename.
        final_evidence = discover_run_ids(
            run_root=run_root, repo_root=REPO_ROOT
        )
        if run_id in set(final_evidence["remote"]) or (
            final_dir.exists()
        ):
            raise NativePipelineConflictError(
                f"run id became occupied before local finalization: {run_id}"
            )
        _finalize_archive(staging_dir, final_dir, marker)
        return NativePipelineResult(
            status=STATUS_COMPLETED,
            run_id=run_id,
            run_key=run_key,
            run_dir=final_dir,
            final_dir=final_dir,
            staging_dir=final_dir,
            archived=True,
            published=False,
            official=False,
            db_path=final_dir / "research.sqlite",
            manifest_path=final_dir / "research" / "manifest.json",
            verification_path=final_dir / "research" / "verification.json",
            research_dir=final_dir / "research",
            checks=tuple(_json_safe(checks)),
        )
    except Exception as exc:
        if writer is not None:
            try:
                writer.abort()
            except Exception:
                pass
        _mark_failed(staging_dir, exc)
        raise


class NativePipelineValueError(NativePipelineError, ValueError):
    """Invalid argument combination."""


# ---------------------------------------------------------------------------
# independent C-run over the frozen 0005 snapshot (historic 9-case identity
# remains explicit; new Runs default to the 8-case future selection)
# ---------------------------------------------------------------------------


def default_carryover_verifier() -> Callable[..., Mapping[str, Any]] | None:
    """Return the independent C-run verifier if the module has landed."""
    try:
        from backtest_lab.full_archive import carryover_verify
    except ImportError:
        return None
    verify = getattr(carryover_verify, "verify", None)
    return verify if callable(verify) else None


def _carryover_case_universe(
    case_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    requested = None if case_ids is None else tuple(case_ids)
    selected = (
        carryover.STUDY_CASE_IDS
        if requested is None or set(requested) == set(carryover.STUDY_CASE_IDS)
        else carryover.study_execution_order(requested)
    )
    definitions = [carryover.case_definition(case_id) for case_id in selected]
    return {
        "cases_per_asset": len(selected),
        "public": [
            case.case_id for case in definitions if case.visibility == "public"
        ],
        "private": [
            case.case_id for case in definitions if case.visibility == "private"
        ],
        "excluded": [case.case_id for case in carryover.excluded_cases()],
    }


def _carryover_initial_settings(
    plan: carryover.CarryoverPlan,
    case_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    requested = None if case_ids is None else tuple(case_ids)
    selected = (
        carryover.STUDY_CASE_IDS
        if requested is None or set(requested) == set(carryover.STUDY_CASE_IDS)
        else carryover.study_execution_order(requested)
    )
    config = plan.config
    settings = {
        "initial_cash_usd": float(config.initial_cash),
        "initial_performance": 100.0,
        "fee_rate_per_side": float(config.fee_rate),
        "slippage_bps_per_side": float(config.slippage_bps),
        "slippage_price_rate_per_side": float(config.slippage_bps) / 10_000.0,
        "one_way_cost_bps": float(config.one_way_cost_bps),
        "constrain_buys_to_cash": True,
        "start_date": plan.active_start.date().isoformat(),
        "end_date": plan.active_end.date().isoformat(),
        "warmup_start": plan.warmup.start_date.date().isoformat(),
        "warmup_sessions": int(plan.common.warmup_sessions),
        "dates_inclusive": True,
        "currency": "USD",
        "calendar": "XNYS",
        "timezone": "America/New_York",
        "fractional_shares": True,
        "cash_yield": 0.0,
        "external_cash_flows": None,
        "leverage": False,
        "continuous_full_paths": True,
        "segments_restarted": False,
        "same_close_signal_execution": True,
        "next_eligible_close_execution": True,
        "decision_calendar": "first active Close of each calendar month for monthly cases",
        "target_nav": "pretrade portfolio NAV at the same decision Close",
        "matched_fixed_targets": CARRYOVER_CALIBRATION_BASIS,
        "cases_per_asset": len(selected),
        "expected_total_cases": len(carryover.STUDY_SYMBOLS) * len(selected),
        "case_ids": list(selected),
        "excluded_case_ids": list(carryover.EXCLUDED_CASE_IDS),
        "warmup_policy": plan.warmup.metadata(),
    }
    if selected != carryover.STUDY_CASE_IDS:
        settings["retired_case_ids"] = list(carryover.RETIRED_CASE_IDS)
    return settings


def _carryover_input_maps(inputs: Sequence[Any]) -> tuple[dict[str, str], dict[str, int], dict[str, str]]:
    input_sha256 = {spec.symbol: str(spec.sha256) for spec in inputs}
    input_rows = {spec.symbol: int(spec.rows) for spec in inputs}
    calendar_sha256 = {
        spec.symbol: concept_run._calendar_sha256(spec.calendar) for spec in inputs
    }
    return input_sha256, input_rows, calendar_sha256


def _carryover_fingerprint(
    lineage: Mapping[str, Any],
    inputs: Sequence[Any],
    code_hashes: Mapping[str, Any],
    plan: carryover.CarryoverPlan,
    dependency_versions: Mapping[str, str],
    *,
    case_ids: Sequence[str] | None = None,
) -> str:
    input_sha256, input_rows, calendar_sha256 = _carryover_input_maps(inputs)
    payload = {
        "strategy_id": STRATEGY_ID,
        "revision": REVISION,
        "active_start": plan.active_start.date().isoformat(),
        "active_end": plan.active_end.date().isoformat(),
        "warmup_start": plan.warmup.start_date.date().isoformat(),
        "warmup_sessions": int(plan.common.warmup_sessions),
        "case_universe": _carryover_case_universe(case_ids),
        "input_sha256": dict(sorted(input_sha256.items())),
        "input_rows": dict(sorted(input_rows.items())),
        "calendar_sha256": dict(sorted(calendar_sha256.items())),
        "source_run_key": lineage["source_run_key"],
        "source_manifest_sha256": lineage["source_manifest_sha256"],
        "source_snapshot_tree_sha256": lineage["snapshot_tree_sha256"],
        "code_files_sha256": code_hashes,
        "dependency_versions": dict(dependency_versions),
        "initial_settings": _carryover_initial_settings(plan, case_ids),
    }
    return _sha256_text(_canonical_json(payload))


def _carryover_indicator_fingerprints(
    plan: carryover.CarryoverPlan,
) -> dict[str, dict[str, str]]:
    fingerprints: dict[str, dict[str, str]] = {}
    for artifact in plan.indicators:
        fingerprints.setdefault(artifact.symbol, {})[artifact.indicator_name] = (
            artifact.fingerprint
        )
    return fingerprints


def _carryover_writer_metadata(
    *,
    run_id: str,
    lineage: Mapping[str, Any],
    plan: carryover.CarryoverPlan,
    fingerprint: str,
    code_hashes: Mapping[str, Any],
    dependency_versions: Mapping[str, str],
    git: Mapping[str, Any],
    case_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    input_sha256, input_rows, calendar_sha256 = _carryover_input_maps(plan.inputs)
    return {
        "run_key": f"{STRATEGY_ID}/{REVISION}/{run_id}",
        "strategy_id": STRATEGY_ID,
        "revision": REVISION,
        "execution_kind": CARRYOVER_EXECUTION_KIND,
        "schema_version": SCHEMA_VERSION,
        "contract_version": CONTRACT_VERSION,
        "input_fingerprint": fingerprint,
        "metric_definition": _metric_definition(),
        "execution_status": "completed",
        "initial_settings": _carryover_initial_settings(plan, case_ids),
        "parent_run_key": lineage["source_run_key"],
        "code_sha": git.get("git_sha") or "unknown",
        "dirty_source_hash": _sha256_text(
            _canonical_json(git.get("dirty_code_sha256") or {})
        ),
        "dependency_versions": dict(dependency_versions),
        "source_basis": "frozen 20261129-0005/source_snapshot (Yahoo auto-adjusted OHLC)",
        "price_basis": "yahoo_auto_adjusted_ohlc close used for signal and execution",
        "calendar": "XNYS",
        "timezone": "America/New_York",
        "fee_slippage_flow_timing": {
            "fees": "Runtime fee_rate on actual notional",
            "slippage": "Runtime slippage_bps per side on actual notional",
            "external_flow": "applied after fills and before post-flow valuation",
            "observer": "called prestart then after each post-fill/post-flow valuation",
        },
        "source_run_key": lineage["source_run_key"],
        "source_snapshot_tree_sha256": lineage["snapshot_tree_sha256"],
        "source_manifest_sha256": lineage["source_manifest_sha256"],
        "source_snapshot_file_count": int(lineage["snapshot_file_count"]),
        "comparator_run_key": f"{STRATEGY_ID}/{REVISION}/{COMPARATOR_RUN_ID}",
        "builder": BUILDER,
        "builder_version": BUILDER_VERSION,
        "job_id": carryover.JOB_ID,
        "code_files_sha256": code_hashes,
        "active_start": plan.active_start.date().isoformat(),
        "active_end": plan.active_end.date().isoformat(),
        "warmup_start": plan.warmup.start_date.date().isoformat(),
        "warmup_sessions": int(plan.common.warmup_sessions),
        "input_sha256": dict(sorted(input_sha256.items())),
        "input_rows": dict(sorted(input_rows.items())),
        "calendar_sha256": dict(sorted(calendar_sha256.items())),
        "one_way_cost_bps": float(plan.config.one_way_cost_bps),
        "calibration_basis": CARRYOVER_CALIBRATION_BASIS,
        "indicator_methods_fingerprint": _carryover_indicator_fingerprints(plan),
        "case_universe": _carryover_case_universe(case_ids),
        "warmup_evidence": plan.common.metadata(),
    }


def _carryover_benchmarks(
    symbol: str, logical_case_id: str
) -> list[dict[str, Any]]:
    if logical_case_id == "BH":
        return []
    run_case_id = carryover.run_case_id_for(symbol, logical_case_id)
    base = carryover.MATCH_TO_BASE.get(logical_case_id)
    edges: list[dict[str, Any]] = []
    if base is not None:
        edges.append(
            {
                "case_id": carryover.run_case_id_for(symbol, base),
                "benchmark_case_id": run_case_id,
                "benchmark_type": "matched_exposure",
                "is_ex_post": 1,
            }
        )
    edges.append(
        {
            "case_id": run_case_id,
            "benchmark_case_id": carryover.run_case_id_for(symbol, "BH"),
            "benchmark_type": "buy_and_hold",
            "is_ex_post": 0,
        }
    )
    return edges


def _carryover_case_definition(
    run_case_id: str,
    case: carryover.CaseDefinition,
    symbol: str,
    kind: str,
    strategy: Any,
    plan: carryover.CarryoverPlan,
    case_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    parsed_symbol, logical = run_case_id.partition("__")[::2]
    if parsed_symbol != symbol or logical != case.case_id:
        raise NativePipelineBuildError(
            f"invalid C-run case id: {run_case_id!r}"
        )
    if logical in carryover.EXCLUDED_CASE_IDS or case.visibility == "excluded":
        raise NativePipelineBuildError(
            f"{run_case_id}: {logical!r} is excluded from the C-run"
        )
    selected = (
        carryover.STUDY_CASE_IDS
        if case_ids is None
        else carryover.study_execution_order(case_ids)
    )
    if logical not in selected:
        raise NativePipelineBuildError(
            f"{run_case_id}: {logical!r} is not an executable C-run case"
        )
    legacy_layout = any(
        case_id not in carryover.FUTURE_DEFAULT_CASE_IDS for case_id in selected
    )
    case_index = (
        carryover.study_case_index(symbol, logical)
        if legacy_layout
        else carryover.future_case_index(symbol, logical)
    )
    base_case_id = (
        carryover.run_case_id_for(symbol, carryover.MATCH_TO_BASE[logical])
        if logical in carryover.MATCH_TO_BASE
        else None
    )
    parameters: dict[str, Any] = {
        "case_index": case_index,
        "logical_case_id": logical,
        "visibility": case.visibility,
        "ex_post": bool(case.ex_post),
        "source_case_id": case.source_case_id,
        "base_case_id": base_case_id,
        "trade_type": carryover.TRADE_TYPES[logical],
        "variant": "carryover_c",
    }
    if logical in ("TREND2", "TREND25", "CONTRA2"):
        k_up, k_down = concept_engine._TREND_MULTIPLIERS[kind]
        parameters.update(
            {
                "k_up": float(k_up),
                "k_down": float(k_down),
                "initial_target": concept_engine.TREND_INITIAL_TARGET,
            }
        )
    elif logical == "BH":
        parameters["target"] = concept_engine.BUY_AND_HOLD_TARGET
    elif logical == "FIX80":
        parameters["fixed_target"] = 0.80
    elif logical in carryover.MATCH_TO_BASE:
        if not hasattr(strategy, "target"):
            raise NativePipelineBuildError(
                f"{run_case_id}: FIX strategy does not expose its calibrated target"
            )
        parameters["fixed_target"] = float(strategy.target)
    elif logical == carryover.SMA105_LONG:
        parameters.update(
            {
                "sma_days": int(plan.config.sma_days),
                "execution_rule": plan.config.execution_rule,
            }
        )
    elif logical == carryover.LINEBREAK_LONG_CASH:
        parameters.update(
            {
                "reversal_lines": int(plan.config.reversal_lines),
                "initialization": carryover.FIRST_REFERENCE_CLOSE_BASELINE,
                "execution_rule": plan.config.execution_rule,
            }
        )
    else:  # pragma: no cover - registry guard
        raise NativePipelineBuildError(f"unknown C-run case: {logical!r}")

    case_assets = [
        {"case_id": run_case_id, "asset_id": _asset_id(symbol), "role": "trade"}
    ]
    if logical in carryover.CARRYOVER_CASE_IDS:
        case_assets.append(
            {"case_id": run_case_id, "asset_id": _asset_id(symbol), "role": "signal"}
        )
    return {
        "case": {
            "case_id": run_case_id,
            "label": case.label,
            "kind": kind,
            "strategy_id": STRATEGY_ID,
            "revision": REVISION,
            "parameters_json": parameters,
            "start_date": plan.active_start.date().isoformat(),
            "end_date": plan.active_end.date().isoformat(),
            "currency": "USD",
            "initial_cash": float(plan.config.initial_cash),
            "initial_performance": 100.0,
            "metric_basis": (
                "USD total return from the Runtime performance index; daily active "
                "observations; FFN calc_stats; calibrated fixed targets are ex-post "
                "active-window comparators"
            ),
        },
        "case_assets": case_assets,
        "benchmarks": _carryover_benchmarks(symbol, logical),
        "is_match": logical in carryover.MATCH_TO_BASE,
        "base_case_id": base_case_id,
    }


def _carryover_expected_counts(study: carryover.CarryoverStudy) -> dict[str, int]:
    sessions = len(study.plan.active_calendar)
    cases = len(study.cases)
    selected = getattr(study, "selected_case_ids", carryover.STUDY_CASE_IDS)
    benchmarks = sum(
        len(_carryover_benchmarks(symbol, logical))
        for symbol in carryover.STUDY_SYMBOLS
        for logical in selected
    )
    return {
        "assets": EXPECTED_ASSETS,
        "cases": cases,
        "case_assets": cases + 2 * len(carryover.STUDY_SYMBOLS),
        "input_prices": sum(int(spec.rows) for spec in study.plan.inputs),
        "case_state": cases * (sessions + 1),
        "asset_holdings_max": cases * sessions,
        "decisions": sum(len(item.decisions) for item in study.cases),
        "fills": sum(len(item.fills) for item in study.cases),
        "case_benchmarks": benchmarks,
        "source_files": 10,
    }


def _carryover_case_manifest_rows(study: carryover.CarryoverStudy) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in study.cases:
        logical = item.case.case_id
        indicators = []
        if logical == carryover.SMA105_LONG:
            indicators = ["sma105"]
        elif logical == carryover.LINEBREAK_LONG_CASH:
            indicators = ["line_break_3"]
        rows.append(
            {
                "case_id": item.run_case_id,
                "logical_case_id": logical,
                "label": item.case.label,
                "description": item.case.description,
                "kind": item.kind,
                "visibility": item.case.visibility,
                "ex_post": bool(item.case.ex_post),
                "source_case_id": item.case.source_case_id,
                "base_case_id": (
                    carryover.run_case_id_for(item.symbol, carryover.MATCH_TO_BASE[logical])
                    if logical in carryover.MATCH_TO_BASE
                    else None
                ),
                "trade_type": carryover.TRADE_TYPES[logical],
                "indicators": indicators,
                "alternative_chart": "line_break_3"
                if logical == carryover.LINEBREAK_LONG_CASH
                else None,
                "initial_case": logical == "BH",
                "status": "executed",
                "notice": None,
                "start_date": study.plan.active_start.date().isoformat(),
                "end_date": study.plan.active_end.date().isoformat(),
                "fixed_target": (
                    float(item.calibration["target"])
                    if item.calibration is not None
                    else (0.80 if logical == "FIX80" else None)
                ),
                "calibration": dict(item.calibration)
                if item.calibration is not None
                else None,
            }
        )
    return rows


def _write_carryover_manifest(
    *,
    directory: Path,
    run_id: str,
    run_key: str,
    status: str,
    archived: bool,
    lineage: Mapping[str, Any],
    plan: carryover.CarryoverPlan,
    study: carryover.CarryoverStudy,
    facts: Mapping[str, Any],
    expected: Mapping[str, int],
    research_artifacts: Sequence[Mapping[str, Any]],
    verification_entry: Mapping[str, Any],
    checks: Sequence[Mapping[str, Any]],
    fingerprint: str,
    git: Mapping[str, Any],
    code_hashes: Mapping[str, Any],
    dependency_versions: Mapping[str, str],
    external_verification: Mapping[str, Any],
    case_ids: Sequence[str] | None = None,
) -> Path:
    db_artifact = {
        "path": "research.sqlite",
        "kind": "run_database",
        "bytes": facts["bytes"],
        "sha256": facts["sha256"],
    }
    artifacts = [
        db_artifact,
        *[
            {
                "path": f"research/{item['path']}",
                "kind": item["kind"],
                "rows": item.get("rows"),
                "bytes": item["bytes"],
                "sha256": item["sha256"],
            }
            for item in research_artifacts
        ],
        {
            "path": verification_entry["path"],
            "kind": "verification_document",
            "bytes": verification_entry["bytes"],
            "sha256": verification_entry["sha256"],
        },
    ]
    input_sha256, input_rows, calendar_sha256 = _carryover_input_maps(plan.inputs)
    source_inputs = [
        {
            "symbol": spec.symbol,
            "source_path": f"runs/{STRATEGY_ID}/{REVISION}/{SOURCE_RUN_ID}/"
            f"source_snapshot/{spec.symbol}.csv",
            "sha256": spec.sha256,
            "rows": input_rows[spec.symbol],
            "coverage_start": spec.reference_start.date().isoformat(),
            "coverage_end": spec.reference_end.date().isoformat(),
            "calendar_sha256": calendar_sha256[spec.symbol],
        }
        for spec in plan.inputs
    ]
    document = {
        "schema_version": SCHEMA_VERSION,
        "contract_version": CONTRACT_VERSION,
        "manifest_version": 1,
        "builder": BUILDER,
        "builder_version": BUILDER_VERSION,
        "job_id": carryover.JOB_ID,
        "profile": PROFILE,
        "strategy_id": STRATEGY_ID,
        "revision": REVISION,
        "run_id": run_id,
        "run_key": run_key,
        "status": status,
        "archived": archived,
        "published": False,
        "official": False,
        "publication": {
            "status": "withheld",
            "pages": False,
            "deploy": False,
            "reason": "official promotion requires separate user/GPT approval",
        },
        "integration": {
            "catalog_registration": "pending",
            "report_preview": "not_run",
            "official_promotion": "withheld",
            "requires_separate_steps": True,
            "database_path": "research.sqlite",
            "manifest_path": "research/manifest.json",
            "verification_path": "research/verification.json",
        },
        "created_at_utc": _utc_now(),
        "fingerprint": fingerprint,
        "execution": {
            "kind": CARRYOVER_EXECUTION_KIND,
            "command": "python -m backtest_lab.full_archive.native_pipeline --carryover-run",
            "cases_executed": int(expected.get("cases", CARRYOVER_EXPECTED_CASES)),
            "calibration": CARRYOVER_CALIBRATION_BASIS,
            "raw_result_csv_intermediates": False,
            "historical_detail_import": False,
            "common_active_start_derived": True,
            "warmup": plan.warmup.metadata(),
            "warmup_evidence": plan.common.metadata(),
        },
        "lineage": {
            "source_run_key": lineage["source_run_key"],
            "source_run_id": SOURCE_RUN_ID,
            "parent_run_key": lineage["source_run_key"],
            "source_manifest_sha256": lineage["source_manifest_sha256"],
            "source_snapshot_tree_sha256": lineage["snapshot_tree_sha256"],
            "source_snapshot_file_count": lineage["snapshot_file_count"],
            "source_snapshot_files": lineage["snapshot_files"],
            "comparator_run_key": f"{STRATEGY_ID}/{REVISION}/{COMPARATOR_RUN_ID}",
            "copied_detailed_results": False,
            "migrated_rows": False,
            "old_archives_modified": False,
        },
        "config": _carryover_initial_settings(plan, case_ids),
        "inputs": source_inputs,
        "cases": _carryover_case_manifest_rows(study),
        "calibration": [
            {"case_id": case_id, **dict(row)}
            for case_id, row in sorted(study.calibration.items())
        ],
        "indicator_methods": {
            "fingerprints": _carryover_indicator_fingerprints(plan),
            "persistence": "metadata_only_no_values",
            "tables": ["indicator_series", "case_indicator_series"],
        },
        "counts": {
            "assets": int(facts["counts"].get("assets", 0)),
            "cases": int(facts["counts"].get("cases", 0)),
            "case_assets": int(facts["counts"].get("case_assets", 0)),
            "input_prices": int(facts["counts"].get("input_prices", 0)),
            "case_state": int(facts["counts"].get("case_state", 0)),
            "asset_holdings": int(facts["counts"].get("asset_holdings", 0)),
            "asset_holdings_dense_max": int(expected.get("asset_holdings_max", 0)),
            "decisions": int(facts["counts"].get("decisions", 0)),
            "decision_targets": int(facts["counts"].get("decision_targets", 0)),
            "fills": int(facts["counts"].get("fills", 0)),
            "case_benchmarks": int(facts["counts"].get("case_benchmarks", 0)),
            "source_files": int(facts["counts"].get("source_files", 0)),
            "expected": dict(expected),
        },
        "database": {
            "path": "research.sqlite",
            "sha256": facts["sha256"],
            "bytes": facts["bytes"],
            "schema_version": facts["user_version"],
            "integrity_check": facts["integrity_check"],
            "foreign_key_violations": facts["foreign_key_violations"],
            "views": facts["views"],
            "hash_recorded_external_to_database": True,
        },
        "artifacts": artifacts,
        "verification": {
            "path": verification_entry["path"],
            "sha256": verification_entry["sha256"],
            "status": verification_entry["status"],
        },
        "external_verification": _json_safe(external_verification),
        "checks": {
            "total": len(checks),
            "passed": sum(
                1
                for item in checks
                if str(item.get("status", "")).lower() in _PASS_STATUSES
            ),
            "failed": _failed(checks),
        },
        "code": {
            "builder": BUILDER,
            "builder_version": BUILDER_VERSION,
            "git": _json_safe(git),
            "files": _json_safe(code_hashes),
        },
        "environment": {
            "platform": platform.platform(),
            "versions": dict(dependency_versions),
            "executable": sys.executable,
        },
        "limitations": [
            "No external/off-host backup is claimed.",
            "Local archive finalization is an atomic directory rename; it is not publication or official promotion.",
            "No Pages/deploy/publication was performed.",
            "The C-run uses only the frozen 0005 snapshot; no pre-2007 data was fetched or mixed.",
            "Warm-up closes establish indicator state only; no trade or valuation occurs before the common active start.",
            "Historical 0005/0007 detailed rows were not read or copied.",
        ],
    }
    path = directory / "manifest.json"
    _atomic_write_json(path, document)
    return path


def build_carryover_run(
    *,
    source_run_dir: Path | None = None,
    requested_run_id: str | None = None,
    finalize: bool = True,
    export: bool = True,
    validate: bool = True,
    deps: NativeDependencies | None = None,
    run_root: Path | None = None,
    indicator_methods: Any | None = None,
    case_ids: Sequence[str] | None = None,
) -> NativePipelineResult:
    """Execute the default future C-run and stage/verify/finalize a v3 DB.

    The future default is six public plus two private Contra cases per asset;
    FIXMATCH_TREND2 is retired.  Pass ``case_ids=carryover.STUDY_CASE_IDS`` for
    an explicit historic 72-case replay.  All eight frozen inputs are loaded
    once.  The common active start is derived by the IndicatorMethods API and
    independently re-proved from the archived SMA105/3LB functions.  Nothing is
    fetched, spliced or shortened.
    """
    if not export and finalize:
        raise NativePipelineValueError(
            "local finalization requires fresh research exports; pass finalize=False"
        )
    run_root = Path(run_root or default_run_root()).resolve()
    deps = deps or default_dependencies()

    lineage = verify_source_snapshot(source_run_dir)
    inputs = deps.load_inputs(Path(lineage["snapshot_dir"]))
    if len(inputs) != EXPECTED_ASSETS:
        raise NativePipelineBuildError(
            f"expected {EXPECTED_ASSETS} inputs, loaded {len(inputs)}"
        )
    for spec in inputs:
        if lineage["input_sha256"].get(spec.symbol) != spec.sha256:
            raise NativePipelineBuildError(
                f"{spec.symbol}: loaded input hash differs from the frozen snapshot"
            )
        if lineage["input_rows"].get(spec.symbol) not in (None, int(spec.rows)):
            raise NativePipelineBuildError(
                f"{spec.symbol}: loaded rows differ from the frozen snapshot"
            )
        if lineage["input_calendars"].get(spec.symbol) not in (
            None,
            concept_run._calendar_sha256(spec.calendar),
        ):
            raise NativePipelineBuildError(
                f"{spec.symbol}: loaded calendar differs from the frozen snapshot"
            )

    code_hashes = _carryover_code_hashes()
    git = _git_metadata()
    dependency_versions = _versions()
    study_inputs = [
        carryover.CarryoverInput.from_spec(spec) for spec in inputs
    ]
    try:
        from backtest_lab.strategies.gold_trend_research import (
            indicator_methods as indicator_api,
        )
    except ImportError as exc:  # pragma: no cover - rollout guard
        raise NativePipelineBuildError(
            "indicator_methods API is required for the C-run"
        ) from exc
    indicator_dependency_versions = indicator_api.default_dependency_versions()
    plan = carryover.plan_study(
        study_inputs,
        indicator_methods=indicator_methods or indicator_api,
        price_basis="yahoo_auto_adjusted_ohlc",
        asset_id_for=_asset_id,
        dependency_versions=indicator_dependency_versions,
    )
    requested = tuple(
        carryover.FUTURE_DEFAULT_CASE_IDS if case_ids is None else case_ids
    )
    historic_selection = set(requested) == set(carryover.STUDY_CASE_IDS)
    selected = (
        carryover.STUDY_CASE_IDS
        if historic_selection
        else carryover.study_execution_order(requested)
    )
    expected_cases = len(carryover.STUDY_SYMBOLS) * len(selected)
    fingerprint = _carryover_fingerprint(
        lineage,
        inputs,
        code_hashes,
        plan,
        dependency_versions,
        case_ids=selected,
    )
    run_id = allocate_run_id(requested=requested_run_id, run_root=run_root)
    final_dir = run_root / run_id
    if final_dir.exists():
        raise NativePipelineConflictError(
            f"refusing to overwrite an existing run directory: {final_dir}"
        )
    staging_dir, existing_state = _prepare_staging(
        run_root, run_id=run_id, fingerprint=fingerprint
    )
    run_key = f"{STRATEGY_ID}/{REVISION}/{run_id}"

    if existing_state is not None:
        if finalize:
            manifest_path = staging_dir / "research" / "manifest.json"
            manifest = _read_json(manifest_path, label="staged manifest")
            if (
                str(manifest.get("status")) != STATUS_COMPLETED
                or not bool(manifest.get("archived"))
                or manifest.get("published")
                or manifest.get("official")
            ):
                manifest["status"] = STATUS_COMPLETED
                manifest["archived"] = True
                manifest["published"] = False
                manifest["official"] = False
                manifest["publication"] = {
                    "status": "withheld",
                    "pages": False,
                    "deploy": False,
                    "reason": "official promotion requires separate user/GPT approval",
                }
                _atomic_write_json(manifest_path, manifest)
            current_marker = _read_marker(staging_dir) or {}
            current_marker["manifest"] = {
                "path": "research/manifest.json",
                "sha256": _sha256_file(manifest_path),
            }
            _write_marker(staging_dir, current_marker)
            _finalize_archive(staging_dir, final_dir, current_marker)
            return _staging_result(
                staging_dir=final_dir,
                final_dir=final_dir,
                run_id=run_id,
                run_key=run_key,
                status=STATUS_COMPLETED,
                archived=True,
                message="reused a verified durable C-run stage and finalized locally",
            )
        return _staging_result(
            staging_dir=staging_dir,
            final_dir=final_dir,
            run_id=run_id,
            run_key=run_key,
            status=STATUS_STAGED,
            archived=False,
            message="reused a verified durable C-run stage",
        )

    staging_dir.mkdir(parents=True, exist_ok=False)
    marker: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "builder": BUILDER,
        "builder_version": BUILDER_VERSION,
        "job_id": carryover.JOB_ID,
        "run_id": run_id,
        "run_key": run_key,
        "fingerprint": fingerprint,
        "status": "building",
        "created_at_utc": _utc_now(),
        "final_dir": str(final_dir),
        "source_run_key": lineage["source_run_key"],
        "source_snapshot_tree_sha256": lineage["snapshot_tree_sha256"],
        "published": False,
        "official": False,
        "archived": False,
        "publication": {"status": "withheld", "pages": False, "deploy": False},
        "integration": {
            "catalog_registration": "pending",
            "report_preview": "not_run",
            "official_promotion": "withheld",
        },
        "promotion": {"status": "withheld", "target": str(final_dir)},
    }
    _write_marker(staging_dir, marker)
    writer = None
    db_path = staging_dir / "research.sqlite"
    try:
        writer = deps.writer_class(db_path)
        metadata = _carryover_writer_metadata(
            run_id=run_id,
            lineage=lineage,
            plan=plan,
            fingerprint=fingerprint,
            code_hashes=code_hashes,
            dependency_versions=dependency_versions,
            git=git,
            case_ids=selected,
        )
        writer.initialize(
            metadata,
            _asset_rows(),
            _input_price_frame(inputs),
            source_files=_source_file_rows(lineage),
        )

        registered: set[str] = set()
        finished: set[str] = set()

        def observer_factory(
            case_id: str,
            case: carryover.CaseDefinition,
            symbol: str,
            kind: str,
            strategy: Any,
        ) -> Any:
            if case_id in registered:
                raise NativePipelineBuildError(f"case registered twice: {case_id}")
            definition = _carryover_case_definition(
                case_id, case, symbol, kind, strategy, plan, case_ids=selected
            )
            writer.register_case(
                definition["case"],
                case_assets=definition["case_assets"],
                benchmarks=definition["benchmarks"],
            )
            registered.add(case_id)
            return writer.observer(case_id, strategy)

        def finish_case(
            case_id: str, result: Any, summary: Mapping[str, Any]
        ) -> None:
            if case_id not in registered:
                raise NativePipelineBuildError(
                    f"case finished without registration: {case_id}"
                )
            writer.finish_case(case_id, result, _case_metrics(summary))
            finished.add(case_id)

        study = carryover.execute_study(
            plan,
            case_ids=selected,
            observer_factory=observer_factory,
            finish_case=finish_case,
        )
        executed = [item.run_case_id for item in study.cases]
        if len(executed) != expected_cases:
            raise NativePipelineBuildError(
                f"expected {expected_cases} executed cases, got {len(executed)}"
            )
        if set(executed) != registered or set(executed) != finished:
            raise NativePipelineBuildError(
                "executed, registered, and finished case sets differ"
            )
        if plan.indicators:
            register_indicators = getattr(writer, "register_indicator_series", None)
            if not callable(register_indicators):
                raise NativePipelineBuildError(
                    "RunWriter does not support indicator metadata registration"
                )
            register_indicators(plan.indicator_metadata(), plan.indicator_links())
        finished_path = Path(writer.finish())
        if finished_path.resolve() != db_path.resolve():
            raise NativePipelineBuildError(
                f"writer finished unexpected path: {finished_path}"
            )
        writer = None

        expected = _carryover_expected_counts(study)
        facts = database_facts(db_path)
        checks: list[dict[str, Any]] = [
            _check(
                "staging:durable_creation",
                staging_dir.is_dir() and not final_dir.exists(),
                "new staging directory, final absent",
                {"staging": str(staging_dir), "final_exists": final_dir.exists()},
                "A new durable staging directory was created without overwriting "
                "any prior archive or staging path.",
            ),
            _check(
                "source:snapshot_files",
                lineage["snapshot_file_count"] == 9,
                9,
                lineage["snapshot_file_count"],
                "The frozen 0005 source snapshot has its nine files.",
            ),
            _check(
                "source:input_hashes",
                all(
                    lineage["input_sha256"].get(spec.symbol) == spec.sha256
                    for spec in inputs
                ),
                8,
                sum(
                    1
                    for spec in inputs
                    if lineage["input_sha256"].get(spec.symbol) == spec.sha256
                ),
                "All eight loaded CSVs hash-match the frozen 0005 snapshot.",
            ),
            _check(
                "run:cases_executed",
                len(executed) == expected_cases
                and len(set(executed)) == expected_cases,
                expected_cases,
                len(executed),
                f"All {expected_cases} selected C-run cases ran "
                f"({len(selected)} per asset).",
            ),
            _check(
                "run:case_universe",
                len(selected) == expected_cases // len(carryover.STUDY_SYMBOLS)
                and not set(carryover.EXCLUDED_CASE_IDS) & set(executed_tokens := {
                    case_id.rsplit("__", 1)[-1] for case_id in executed
                })
                and executed_tokens == set(selected)
                and not set(carryover.RETIRED_CASE_IDS) & set(executed_tokens),
                {
                    "cases_per_asset": len(selected),
                    "case_ids": list(selected),
                    "retired_absent": list(carryover.RETIRED_CASE_IDS),
                    "excluded_absent": list(carryover.EXCLUDED_CASE_IDS),
                },
                sorted(executed_tokens),
                "The C-run executes exactly the selected cases; retired "
                "FIXMATCH_TREND2 and the dropped Fixed 60/40 and Fixed Match "
                "Trend 2.5 are absent.",
            ),
            _check(
                "warmup:approved_policy",
                plan.warmup.approved is True
                and plan.warmup.active_start_date == plan.active_start
                and plan.common.warmup_sessions > 0,
                {
                    "approved": True,
                    "active_start": plan.active_start.date().isoformat(),
                    "warmup_sessions": plan.common.warmup_sessions,
                },
                {
                    "approved": plan.warmup.approved,
                    "active_start": plan.warmup.active_start_date.date().isoformat(),
                    "warmup_sessions": plan.common.warmup_sessions,
                },
                "The derived common active start satisfies the approved frozen "
                "warm-up policy with completed prior signals.",
            ),
            _check(
                "warmup:no_pre_active_activity",
                all(
                    pd.Timestamp(item.positions["timestamp"].min())
                    >= plan.active_start
                    and (
                        item.fills.empty
                        or pd.Timestamp(item.fills["timestamp"].min())
                        >= plan.active_start
                    )
                    for item in study.cases
                ),
                plan.active_start.date().isoformat(),
                min(
                    pd.Timestamp(item.positions["timestamp"].min()).date().isoformat()
                    for item in study.cases
                ),
                "No case has a trade or valuation before the common active start.",
            ),
            _check(
                "costs:one_way_5bps",
                math.isclose(
                    plan.config.one_way_cost_bps,
                    carryover.STUDY_ONE_WAY_COST_BPS,
                    rel_tol=0.0,
                    abs_tol=1e-9,
                ),
                carryover.STUDY_ONE_WAY_COST_BPS,
                plan.config.one_way_cost_bps,
                "Every case uses the approved 5 bps one-way fee+slippage.",
            ),
        ]
        checks.extend(_database_checks(facts, expected, fingerprint=fingerprint))
        checks.append(_metadata_fingerprint_check(db_path, fingerprint))
        if plan.indicators:
            try:
                from backtest_lab.full_archive import native as native_module

                native_module.verify_indicator_series(
                    db_path,
                    plan.prices_by_asset,
                    expected_frames=plan.indicator_frames(),
                    dependency_versions=plan.indicator_dependency_versions,
                )
                indicator_error = None
            except Exception as exc:  # noqa: BLE001 - recorded as a failed check
                indicator_error = f"{type(exc).__name__}: {exc}"
            checks.append(
                _check(
                    "indicators:host_replay",
                    indicator_error is None,
                    "every stored indicator metadata row replays from frozen prices",
                    indicator_error or "pass",
                    "Indicator metadata fingerprints and periods replay from the "
                    "frozen closes; values are never stored.",
                )
            )
        else:
            checks.append(
                _check(
                    "indicators:host_replay",
                    False,
                    "indicator metadata available",
                    "not computed",
                    "The C-run requires SMA105/3LB indicator metadata.",
                )
            )

        external_value: dict[str, Any] = {}
        if validate:
            verifier = deps.verify_carryover or default_carryover_verifier()
            if verifier is None:
                checks.append(
                    _check(
                        "carryover_verify:overall",
                        False,
                        "independent C-run verifier available",
                        "missing",
                        "Local finalization requires independent C-run verification.",
                    )
                )
            else:
                try:
                    external_value = _json_safe(
                        verifier(
                            db_path,
                            source_run_dir=Path(lineage["source_run_dir"]),
                            expect_cases=expected_cases,
                            case_ids=selected,
                        )
                    )
                except TypeError:
                    if not historic_selection:
                        raise
                    external_value = _json_safe(verifier(db_path))
                _, external_checks = _normalise_external_verification(external_value)
                checks.extend(external_checks)
        else:
            checks.append(
                _check(
                    "carryover_verify:overall",
                    False,
                    "independent verification enabled",
                    "disabled",
                    "Promotion is refused when independent verification is disabled.",
                )
            )

        research_dir = staging_dir / "research"
        if export:
            if research_dir.exists() and any(research_dir.iterdir()):
                raise NativePipelineConflictError(
                    f"refusing to overwrite research outputs: {research_dir}"
                )
            export_result = deps.export_native(
                db_path,
                research_dir,
                include_diagnostics=False,
                include_periods=False,
            )
            if str(export_result.get("status", "")).lower() not in _PASS_STATUSES:
                checks.append(
                    _check(
                        "export:native_exporter",
                        False,
                        "completed",
                        export_result.get("status"),
                        "Native v3 exporter did not complete.",
                    )
                )
            analysis_result = deps.build_analysis(
                db_path, research_dir, write_relative_paths=False
            )
            if str(analysis_result.get("status", "")).lower() not in _PASS_STATUSES:
                checks.append(
                    _check(
                        "export:periods",
                        False,
                        "completed",
                        analysis_result.get("status"),
                        "Period exporter did not complete.",
                    )
                )
            artifacts, export_checks = _validate_export(
                research_dir, expected_cases=int(expected["cases"])
            )
            checks.extend(export_checks)
        else:
            artifacts = []
            checks.append(
                _check(
                    "export:published_set",
                    False,
                    "five approved research CSVs",
                    "export disabled",
                    "A completed C-run must publish the approved research outputs.",
                )
            )

        failed = _failed(checks)
        verification_entry = _write_verification(
            directory=research_dir,
            job_id=carryover.JOB_ID,
            status="fail" if failed else "pass",
            checks=checks,
            message=(
                "C-run verification failed before local finalization: "
                + ", ".join(failed[:10])
                if failed
                else None
            ),
        )
        if failed:
            raise NativePipelineVerificationError(
                "C-run verification failed before local finalization: "
                + ", ".join(failed[:10])
            )

        status = STATUS_COMPLETED if finalize else STATUS_STAGED
        manifest_path = _write_carryover_manifest(
            directory=research_dir,
            run_id=run_id,
            run_key=run_key,
            status=status,
            archived=finalize,
            lineage=lineage,
            plan=plan,
            study=study,
            facts=facts,
            expected=expected,
            research_artifacts=artifacts,
            verification_entry=verification_entry,
            checks=checks,
            fingerprint=fingerprint,
            git=git,
            code_hashes=code_hashes,
            dependency_versions=dependency_versions,
            external_verification=external_value,
            case_ids=selected,
        )
        marker.update(
            {
                "status": _STAGE_VERIFIED if finalize else STATUS_STAGED,
                "archived": False,
                "published": False,
                "official": False,
                "verified_at_utc": _utc_now(),
                "database": {
                    "path": "research.sqlite",
                    "sha256": facts["sha256"],
                    "bytes": facts["bytes"],
                },
                "manifest": {
                    "path": "research/manifest.json",
                    "sha256": _sha256_file(manifest_path),
                },
                "verification": {
                    "path": verification_entry["path"],
                    "sha256": verification_entry["sha256"],
                },
                "counts": facts["counts"],
            }
        )
        _write_marker(staging_dir, marker)

        if not finalize:
            return _staging_result(
                staging_dir=staging_dir,
                final_dir=final_dir,
                run_id=run_id,
                run_key=run_key,
                status=STATUS_STAGED,
                archived=False,
                checks=checks,
            )
        final_evidence = discover_run_ids(run_root=run_root, repo_root=REPO_ROOT)
        if run_id in set(final_evidence["remote"]) or final_dir.exists():
            raise NativePipelineConflictError(
                f"run id became occupied before local finalization: {run_id}"
            )
        _finalize_archive(staging_dir, final_dir, marker)
        return NativePipelineResult(
            status=STATUS_COMPLETED,
            run_id=run_id,
            run_key=run_key,
            run_dir=final_dir,
            final_dir=final_dir,
            staging_dir=final_dir,
            archived=True,
            published=False,
            official=False,
            db_path=final_dir / "research.sqlite",
            manifest_path=final_dir / "research" / "manifest.json",
            verification_path=final_dir / "research" / "verification.json",
            research_dir=final_dir / "research",
            checks=tuple(_json_safe(checks)),
        )
    except Exception as exc:
        if writer is not None:
            try:
                writer.abort()
            except Exception:
                pass
        _mark_failed(staging_dir, exc)
        raise


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Rerun the 72-case gold trend concept study on the frozen "
            "20261129-0005 snapshot and write a native Baseline v2 Run DB."
        )
    )
    parser.add_argument(
        "--source-run-dir",
        type=Path,
        default=None,
        help="Immutable source Run directory containing source_snapshot/.",
    )
    parser.add_argument(
        "--run-id",
        default=None,
        help="Explicit YYYYMMDD-NNNN; default allocates a unique unused id.",
    )
    parser.add_argument(
        "--run-root",
        type=Path,
        default=None,
        help="Parent directory for run/staging entries.",
    )
    parser.add_argument(
        "--stage-only",
        action="store_true",
        help="Verify and leave the archive in durable staging without promotion.",
    )
    parser.add_argument(
        "--reverify-existing",
        type=Path,
        default=None,
        help=(
            "Read-only reverify of an existing native archive directory or "
            "research.sqlite. Never executes strategies or reruns cases."
        ),
    )
    parser.add_argument(
        "--reverify-no-export",
        action="store_true",
        help="Skip fresh export during --reverify-existing.",
    )
    parser.add_argument(
        "--comparator-run-dir",
        type=Path,
        default=None,
        help="Optional 0007 comparator directory for --reverify-existing.",
    )
    parser.add_argument(
        "--bundle-reverified-candidate",
        type=Path,
        default=None,
        help=(
            "Build a staged seven-output candidate bundle from a passed "
            "reverify evidence JSON. Never reruns strategies or copies the DB."
        ),
    )
    parser.add_argument(
        "--candidate-bundle-dir",
        type=Path,
        default=None,
        help="Optional destination for --bundle-reverified-candidate.",
    )
    parser.add_argument(
        "--catalog-candidate-payload",
        type=Path,
        default=None,
        help=(
            "Print a staging-only Catalog registration payload for a candidate "
            "bundle; does not register or promote."
        ),
    )
    parser.add_argument(
        "--catalog-path",
        type=Path,
        default=Path("data/catalog.sqlite"),
        help="Catalog database used by --refresh-candidate-catalog-settings.",
    )
    parser.add_argument(
        "--refresh-candidate-catalog-settings",
        type=Path,
        default=None,
        help=(
            "Transactionally remove obsolete blocker metadata from this "
            "candidate bundle's Catalog settings_json and record the authorized "
            "0005 classification. Never changes cases, artifacts or other Runs."
        ),
    )
    parser.add_argument(
        "--carryover-run",
        action="store_true",
        help=(
            "Execute the future default C-run (8 cases x 8 frozen assets, 6 "
            "public + 2 private; FIXMATCH_TREND2 retired) and stage/verify a "
            "schema v3 Run. The legacy 72-case concept rerun remains the "
            "default command."
        ),
    )
    parser.add_argument(
        "--carryover-historic",
        action="store_true",
        help=(
            "With --carryover-run, replay the historic 72-case selection "
            "(9 cases x 8 assets, including FIXMATCH_TREND2) instead of the "
            "future default."
        ),
    )
    args = parser.parse_args(argv)
    if args.carryover_historic and not args.carryover_run:
        parser.error("--carryover-historic requires --carryover-run")
    if args.carryover_run:
        try:
            result = build_carryover_run(
                source_run_dir=args.source_run_dir,
                requested_run_id=args.run_id,
                finalize=not args.stage_only,
                run_root=args.run_root,
                case_ids=(
                    carryover.STUDY_CASE_IDS if args.carryover_historic else None
                ),
            )
        except NativePipelineError as exc:
            print(
                json.dumps(
                    {
                        "status": "failed",
                        "error": _clip(f"{type(exc).__name__}: {exc}"),
                    },
                    ensure_ascii=False,
                )
            )
            return 2
        summary = result.summary()
        # The C-run stages and manifests carryover.JOB_ID; NativePipelineResult
        # defaults to the legacy JOB_ID, so report the identity actually written.
        summary["job_id"] = carryover.JOB_ID
        summary["checks"] = {
            "total": len(result.checks),
            "failed": _failed(result.checks),
        }
        text = json.dumps(summary, indent=2, ensure_ascii=False)
        if len(text.encode("utf-8")) > 10_000:
            text = (
                text.encode("utf-8")[:10_000].decode("utf-8", errors="ignore")
                + "\n..."
            )
        print(text)
        return 0 if not _failed(result.checks) else 2
    if args.refresh_candidate_catalog_settings is not None:
        try:
            refreshed = refresh_candidate_catalog_settings(
                args.refresh_candidate_catalog_settings,
                args.catalog_path,
            )
        except NativePipelineError as exc:
            print(
                json.dumps(
                    {
                        "status": "failed",
                        "error": _clip(f"{type(exc).__name__}: {exc}"),
                    },
                    ensure_ascii=False,
                )
            )
            return 2
        print(json.dumps(refreshed, indent=2, ensure_ascii=False))
        return 0
    if args.catalog_candidate_payload is not None:
        try:
            payload = candidate_catalog_payload(args.catalog_candidate_payload)
        except NativePipelineError as exc:
            print(
                json.dumps(
                    {
                        "status": "failed",
                        "error": _clip(f"{type(exc).__name__}: {exc}"),
                    },
                    ensure_ascii=False,
                )
            )
            return 2
        text = json.dumps(payload, indent=2, ensure_ascii=False)
        if len(text.encode("utf-8")) > 10_000:
            text = (
                text.encode("utf-8")[:10_000].decode("utf-8", errors="ignore")
                + "\n..."
            )
        print(text)
        return 0
    if args.bundle_reverified_candidate is not None:
        try:
            bundled = bundle_reverified_candidate(
                args.bundle_reverified_candidate.parent,
                evidence_path=args.bundle_reverified_candidate,
                bundle_dir=args.candidate_bundle_dir,
            )
        except NativePipelineError as exc:
            print(
                json.dumps(
                    {
                        "status": "failed",
                        "error": _clip(f"{type(exc).__name__}: {exc}"),
                    },
                    ensure_ascii=False,
                )
            )
            return 2
        text = json.dumps(bundled.summary(), indent=2, ensure_ascii=False)
        if len(text.encode("utf-8")) > 10_000:
            text = (
                text.encode("utf-8")[:10_000].decode("utf-8", errors="ignore")
                + "\n..."
            )
        print(text)
        return 0
    if args.reverify_existing is not None:
        try:
            reverified = reverify_native_archive(
                args.reverify_existing,
                source_run_dir=args.source_run_dir,
                comparator_run_dir=args.comparator_run_dir,
                export=not args.reverify_no_export,
            )
        except NativePipelineError as exc:
            print(
                json.dumps(
                    {
                        "status": "failed",
                        "error": _clip(f"{type(exc).__name__}: {exc}"),
                    },
                    ensure_ascii=False,
                )
            )
            return 2
        text = json.dumps(reverified.summary(), indent=2, ensure_ascii=False)
        if len(text.encode("utf-8")) > 10_000:
            text = (
                text.encode("utf-8")[:10_000].decode("utf-8", errors="ignore")
                + "\n..."
            )
        print(text)
        return 0 if reverified.status == "pass" else 2
    try:
        result = build_native_run(
            source_run_dir=args.source_run_dir,
            requested_run_id=args.run_id,
            finalize=not args.stage_only,
            run_root=args.run_root,
        )
    except NativePipelineError as exc:
        print(
            json.dumps(
                {
                    "status": "failed",
                    "error": _clip(f"{type(exc).__name__}: {exc}"),
                },
                ensure_ascii=False,
            )
        )
        return 2
    summary = result.summary()
    summary["checks"] = {
        "total": len(result.checks),
        "failed": _failed(result.checks),
    }
    text = json.dumps(summary, indent=2, ensure_ascii=False)
    if len(text.encode("utf-8")) > 10_000:
        text = text.encode("utf-8")[:10_000].decode("utf-8", errors="ignore") + "\n..."
    print(text)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
