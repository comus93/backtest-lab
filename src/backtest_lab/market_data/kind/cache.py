"""Persistent, hash-verified, month-scoped KIND snapshots.

List responses commit atomically as one month. Original bodies commit
incrementally with an explicit per-source failure/resume ledger. Failed body
requests never rewrite a valid receipt or replace the previous list snapshot.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from .models import CollectionCoverage, DisclosureRecord, KindCollection, RawPage

CACHE_VERSION = 2
_MONTH = re.compile(r"\d{4}-(0[1-9]|1[0-2])")
_RECEIPT = re.compile(r"\d{14}")
_FAILURE_PHASES = {"list", "body", "normalize"}


def _canonical_hash(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class CacheError(RuntimeError):
    pass


class SnapshotWriter:
    def __init__(self, root: Path | str, version: int = CACHE_VERSION) -> None:
        self.root = Path(root)
        self.version = version

    def _month_dir(self, month: str) -> Path:
        if not _MONTH.fullmatch(month):
            raise ValueError("month must be YYYY-MM")
        return self.root / "kind" / "disclosures" / f"v{self.version}" / month

    def _read_manifest(self, directory: Path, month: str) -> dict[str, Any]:
        path = directory / "manifest.json"
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
            if manifest["cache_version"] != self.version:
                raise CacheError(f"KIND cache version mismatch: {month}")
            if manifest["collection_sha256"] != _canonical_hash(manifest["collection"]):
                raise CacheError(f"KIND collection hash mismatch: {month}")
            return manifest
        except CacheError:
            raise
        except (KeyError, ValueError, TypeError, json.JSONDecodeError) as exc:
            raise CacheError(f"Invalid KIND cache manifest: {month}") from exc

    def _stored_collection(self, manifest: dict[str, Any]) -> KindCollection:
        directory = self._month_dir(manifest["month"])
        raw_pages = tuple(self._read_raw(directory, page) for page in manifest["raw_pages"])
        for receipt in manifest["bodies"]:
            self._verify_file(directory, receipt)
        stored = dict(manifest["collection"])
        stored.pop("raw_pages", None)
        stored.pop("collection_sha256", None)
        return KindCollection(
            month=stored["month"],
            records=tuple(DisclosureRecord.from_dict(row) for row in stored["records"]),
            coverage=CollectionCoverage(**stored["coverage"]),
            raw_pages=raw_pages,
            collection_sha256=manifest["collection_sha256"],
            list_sha256=manifest["list_sha256"],
        )

    def load(self, month: str) -> KindCollection | None:
        directory = self._month_dir(month)
        if not (directory / "manifest.json").exists():
            return None
        manifest = self._read_manifest(directory, month)
        return self._stored_collection(manifest)

    @staticmethod
    def _verify_file(directory: Path, entry: dict[str, Any]) -> None:
        relative = Path(entry["path"])
        if relative.is_absolute() or ".." in relative.parts:
            raise CacheError("KIND cached file path escapes the snapshot")
        path = directory / relative
        body = path.read_bytes()
        if len(body) != entry["bytes"] or hashlib.sha256(body).hexdigest() != entry["sha256"]:
            raise CacheError(f"KIND cached file hash mismatch: {relative}")

    @classmethod
    def _read_raw(cls, directory: Path, entry: dict[str, Any]) -> RawPage:
        cls._verify_file(directory, entry)
        return RawPage(
            method=entry["method"], url=entry["url"], params=entry["params"],
            status_code=entry["status_code"],
            body=(directory / entry["path"]).read_bytes(),
            headers=entry.get("headers", {}),
        )

    def body_receipts(self, month: str) -> dict[str, dict[str, Any]]:
        directory = self._month_dir(month)
        if not (directory / "manifest.json").exists():
            return {}
        manifest = self._read_manifest(directory, month)
        for receipt in manifest["bodies"]:
            self._verify_file(directory, receipt)
        return {item["source_id"]: item for item in manifest["bodies"]}

    def write(self, month: str, collection: KindCollection, *, replace: bool = False) -> str:
        directory = self._month_dir(month)
        directory.parent.mkdir(parents=True, exist_ok=True)
        list_sha256 = _canonical_hash({
            "records": [record.to_dict() for record in collection.records],
            "coverage": {key: value for key, value in collection.coverage.to_dict().items()
                         if key not in {"body_cached", "body_failed", "failed_source_ids",
                                        "resume_required", "status", "failure_phase", "failure"}},
            "pages": [page.to_dict() for page in collection.raw_pages],
        })
        temp = Path(tempfile.mkdtemp(prefix=f".{month}.", dir=directory.parent))
        try:
            raw_dir = temp / "raw"
            raw_dir.mkdir()
            page_entries = []
            for index, page in enumerate(collection.raw_pages, 1):
                path = raw_dir / f"page-{index:04d}.html"
                path.write_bytes(page.body)
                page_entries.append({**page.to_dict(), "path": str(path.relative_to(temp))})
            stored = collection.to_dict()
            stored.pop("raw_pages", None)
            stored.pop("collection_sha256", None)
            collection_sha256 = _canonical_hash(stored)
            manifest = {
                "cache_version": self.version,
                "month": month,
                "collection_sha256": collection_sha256,
                "list_sha256": list_sha256,
                "collection": stored,
                "raw_pages": page_entries,
                "bodies": [],
            }
            (temp / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2), encoding="utf-8"
            )
            if directory.exists() and not replace:
                raise CacheError(f"Refusing to overwrite existing KIND snapshot: {month}")
            backup = None
            if directory.exists():
                backup = directory.with_name(f".{month}.previous-{os.getpid()}")
                if backup.exists():
                    raise CacheError(f"KIND snapshot backup already exists: {month}")
                os.replace(directory, backup)
            try:
                os.replace(temp, directory)
            except BaseException:
                if backup is not None and not directory.exists():
                    os.replace(backup, directory)
                raise
            else:
                if backup is not None:
                    shutil.rmtree(backup)
            return list_sha256
        finally:
            if temp.exists():
                shutil.rmtree(temp)

    def write_body(self, month: str, collection_sha256: str, source_id: str, body: bytes,
                   *, url: str, content_type: str = "", expected_sha256: str | None = None) -> dict[str, Any]:
        """Atomically persist one body and clear that source's failure state.

        ``expected_sha256`` is the caller's list hash. Body progress changes the
        manifest hash, so subsequent calls pass the current loaded collection
        hash while the original list hash remains checked through the caller's
        explicit ``expected_sha256`` argument.
        """
        if not _RECEIPT.fullmatch(source_id):
            raise ValueError("source_id must be a 14-digit KIND receipt")
        if len(body) > 8 * 1024 * 1024:
            raise CacheError("KIND body exceeds the cache byte bound")
        directory = self._month_dir(month)
        manifest = self._read_manifest(directory, month)
        if expected_sha256 is not None and expected_sha256 != manifest.get("list_sha256"):
            raise CacheError("Body collection hash does not match the month snapshot")
        if manifest["collection_sha256"] != collection_sha256:
            raise CacheError("Body collection hash does not match the month snapshot")
        bodies = manifest["bodies"]
        existing = next((item for item in bodies if item["source_id"] == source_id), None)
        if existing is not None:
            self._verify_file(directory, existing)
            return existing
        if not any(row["source_id"] == source_id for row in manifest["collection"]["records"]):
            raise CacheError("Body source_id is not part of the month snapshot")
        bodies_dir = directory / "bodies"
        bodies_dir.mkdir(exist_ok=True)
        path = bodies_dir / f"{source_id}.html"
        fd, temp_name = tempfile.mkstemp(prefix=f".{source_id}.", dir=bodies_dir)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
        item = {
            "source_id": source_id, "url": url, "content_type": content_type,
            "sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body),
            "path": str(path.relative_to(directory)),
        }
        bodies.append(item)
        bodies.sort(key=lambda entry: entry["source_id"])
        stored = manifest["collection"]
        coverage = dict(stored["coverage"])
        failed = [value for value in coverage.get("failed_source_ids", []) if value != source_id]
        coverage.update(
            body_cached=len(bodies), body_failed=len(failed), failed_source_ids=failed,
            resume_required=bool(failed), status="resume_required" if failed else "body_in_progress",
            failure_phase="body" if failed else None,
            failure=None if not failed else {
                "phase": "body", "failed_source_ids": failed,
                "resume": "call collect_month with the same cache root and include_bodies=True",
            },
        )
        stored["coverage"] = coverage
        manifest["collection_sha256"] = _canonical_hash(stored)
        self._replace_manifest(directory / "manifest.json", manifest)
        return item

    def record_failure(self, month: str, collection_sha256: str, *, phase: str,
                       source_id: str | None = None, error_type: str, message: str,
                       resume: str) -> None:
        """Persist a bounded failure fact; message must be sanitized by the caller."""
        if phase not in _FAILURE_PHASES:
            raise ValueError("invalid KIND failure phase")
        if phase == "body" and source_id and not _RECEIPT.fullmatch(source_id):
            raise ValueError("body failures require a valid source_id")
        directory = self._month_dir(month)
        manifest = self._read_manifest(directory, month)
        if manifest["collection_sha256"] != collection_sha256:
            raise CacheError("Failure collection hash does not match the month snapshot")
        stored = manifest["collection"]
        coverage = dict(stored["coverage"])
        failed = list(coverage.get("failed_source_ids", []))
        if phase == "body" and source_id and source_id not in failed:
            failed.append(source_id)
        failed.sort()
        bodies = manifest["bodies"]
        cached_ids = {item["source_id"] for item in bodies}
        if phase == "body" and source_id is None:
            failed = [row["source_id"] for row in stored["records"] if row["source_id"] not in cached_ids]
        coverage.update(
            body_expected=len(stored["records"]),
            body_cached=len(cached_ids),
            body_failed=len(failed) if phase == "body" else coverage.get("body_failed", 0),
            failed_source_ids=failed,
            resume_required=bool(failed) or phase != "body",
            status="failed",
            failure_phase=phase,
            failure={"phase": phase, "source_id": source_id, "error_type": error_type,
                     "message": message[:500], "resume": resume[:500]},
        )
        stored["coverage"] = coverage
        manifest["collection_sha256"] = _canonical_hash(stored)
        self._replace_manifest(directory / "manifest.json", manifest)

    def mark_bodies_complete(self, month: str, collection_sha256: str) -> None:
        directory = self._month_dir(month)
        manifest = self._read_manifest(directory, month)
        if manifest["collection_sha256"] != collection_sha256:
            raise CacheError("Completion collection hash does not match the month snapshot")
        if manifest["bodies"] or not manifest["collection"]["records"]:
            expected = {row["source_id"] for row in manifest["collection"]["records"]}
            if {item["source_id"] for item in manifest["bodies"]} != expected:
                raise CacheError("Cannot mark incomplete KIND bodies complete")
        stored = manifest["collection"]
        coverage = dict(stored["coverage"])
        coverage.update(body_cached=len(manifest["bodies"]), body_failed=0,
                        failed_source_ids=[], resume_required=False, status="complete",
                        failure_phase=None, failure=None)
        stored["coverage"] = coverage
        manifest["collection_sha256"] = _canonical_hash(stored)
        self._replace_manifest(directory / "manifest.json", manifest)

    @staticmethod
    def _replace_manifest(path: Path, manifest: dict[str, Any]) -> None:
        fd, temp_name = tempfile.mkstemp(prefix=".manifest.", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(manifest, stream, ensure_ascii=False, sort_keys=True, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
