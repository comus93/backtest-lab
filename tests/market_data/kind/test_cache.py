from __future__ import annotations

import hashlib
import json
from datetime import date

import pytest

from backtest_lab.market_data.kind.cache import CACHE_VERSION, CacheError, SnapshotWriter
from backtest_lab.market_data.kind.client import KindClient
from backtest_lab.market_data.kind.models import BASE_TITLE, KindCollection, RawPage


def raw_page(page: int = 1, body: bytes | None = None) -> RawPage:
    return RawPage(
        method="POST", url="https://kind.krx.co.kr/disclosure/details.do",
        params={"fromDate": "2020-01-01", "toDate": "2020-02-01",
                "disclosureType": "02:0341", "reportNm": BASE_TITLE,
                "marketType": "", "currentPageSize": "100", "pageIndex": str(page)},
        status_code=200, body=body or f"<html>page {page}</html>".encode(),
    )


def row(receipt: str = "20200117000410", suffix: str = "") -> dict:
    return {
        "번호": "1", "시간": "2020-01-17 10:30", "시장": "코스피", "회사코드": "00123",
        "회사명": "샘플", "공시제목": BASE_TITLE + suffix, "접수번호": receipt,
        "제출인": "유가증권시장본부", "상세URL": f"https://kind.krx.co.kr/common/disclsviewer.do?acptno={receipt}",
        "정정": False, "이후정정": False,
    }


def collection() -> KindCollection:
    client = KindClient()
    raw = raw_page()
    result = client.normalize_records([row(suffix="(샘플)")], [raw])
    return KindCollection(result.month, result.records, result.raw_pages, result.coverage,
                          "a" * 64)


def directory(tmp_path) -> object:
    return tmp_path / "kind" / "disclosures" / f"v{CACHE_VERSION}" / "2020-01"


def test_snapshot_round_trip_preserves_raw_bytes_hash_and_suffix(tmp_path) -> None:
    cache = SnapshotWriter(tmp_path)
    original = collection()
    digest = cache.write("2020-01", original)
    loaded = cache.load("2020-01")
    assert loaded is not None
    assert loaded.raw_pages[0].body == original.raw_pages[0].body
    assert loaded.raw_pages[0].sha256 == hashlib.sha256(original.raw_pages[0].body).hexdigest()
    assert loaded.records[0].title == BASE_TITLE + "(샘플)"
    assert loaded.records[0].title_suffix == "(샘플)"
    assert loaded.records[0].security_code is None
    assert loaded.list_snapshot_sha256 == digest


def test_corrupt_snapshot_is_rejected(tmp_path) -> None:
    cache = SnapshotWriter(tmp_path)
    cache.write("2020-01", collection())
    path = directory(tmp_path)
    (path / "raw" / "page-0001.html").write_bytes(b"corrupt")
    with pytest.raises(CacheError, match="hash mismatch"):
        cache.load("2020-01")


def test_body_write_is_atomic_and_resume_skips_valid_receipt(tmp_path) -> None:
    cache = SnapshotWriter(tmp_path)
    cache.write("2020-01", collection())
    digest = cache.load("2020-01").list_snapshot_sha256
    first = cache.write_body("2020-01", cache.load("2020-01").collection_sha256,
                             "20200117000410", b"<html>original</html>",
                             url="https://kind.krx.co.kr/original", expected_sha256=digest)
    assert first["sha256"] == hashlib.sha256(b"<html>original</html>").hexdigest()
    assert cache.body_receipts("2020-01")["20200117000410"] == first
    assert cache.write_body("2020-01", cache.load("2020-01").collection_sha256,
                            "20200117000410", b"replacement",
                            url="https://kind.krx.co.kr/replacement",
                            expected_sha256=cache.load("2020-01").list_snapshot_sha256) == first
    with pytest.raises(CacheError, match="does not match"):
        cache.write_body("2020-01", "wrong", "20200117000411", b"bad", url="x")


def test_snapshot_refuses_overwrite_and_leaves_no_temp_directory(tmp_path) -> None:
    cache = SnapshotWriter(tmp_path)
    cache.write("2020-01", collection())
    with pytest.raises(CacheError, match="Refusing to overwrite"):
        cache.write("2020-01", collection())
    assert list((tmp_path / "kind" / "disclosures" / f"v{CACHE_VERSION}").glob(".2020-01.*")) == []


def test_explicit_refresh_replaces_snapshot(tmp_path) -> None:
    cache = SnapshotWriter(tmp_path)
    cache.write("2020-01", collection())
    refreshed = collection()
    digest = cache.write("2020-01", refreshed, replace=True)
    assert digest != "a" * 64
    assert cache.load("2020-01").list_snapshot_sha256 == digest


def test_manifest_contains_hashes_not_raw_payloads(tmp_path) -> None:
    cache = SnapshotWriter(tmp_path)
    cache.write("2020-01", collection())
    path = directory(tmp_path) / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    assert "body_hex" not in manifest["raw_pages"][0]
    assert manifest["raw_pages"][0]["sha256"]


def test_server_total_is_not_inferred_from_deduplicated_records() -> None:
    client = KindClient()
    client.last_server_total = 3
    client.last_raw_row_count = 3
    result = client.normalize_records([row(), row(), row(receipt="20200117000411")], [raw_page()])
    assert result.coverage.server_total == 3
    assert result.coverage.row_count == 3
    assert result.coverage.unique_count == 2
    assert result.coverage.duplicate_count == 1
    assert result.coverage.complete is False


def test_failed_body_is_explicit_and_resume_clears_failure(tmp_path) -> None:
    cache = SnapshotWriter(tmp_path)
    cache.write("2020-01", collection())
    digest = cache.load("2020-01").collection_sha256
    cache.record_failure("2020-01", digest, phase="body", source_id="20200117000410",
                         error_type="KindTransportError", message="temporary",
                         resume="retry same month")
    failed = cache.load("2020-01")
    assert failed.coverage.status == "failed"
    assert failed.coverage.failure_phase == "body"
    assert failed.coverage.failed_source_ids == ["20200117000410"]
    assert failed.coverage.resume_required is True
    assert failed.coverage.body_failed == 1
    cache.write_body("2020-01", failed.collection_sha256, "20200117000410", b"<html>ok</html>",
                     url="https://kind.krx.co.kr/body", expected_sha256=failed.list_snapshot_sha256)
    resumed = cache.load("2020-01")
    assert resumed.coverage.failed_source_ids == []
    assert resumed.coverage.resume_required is False
    cache.mark_bodies_complete("2020-01", resumed.collection_sha256)
    complete = cache.load("2020-01")
    assert complete.coverage.status == "complete"
    assert complete.coverage.body_cached == 1


def test_corrupt_body_receipt_is_not_silently_refetched(tmp_path) -> None:
    cache = SnapshotWriter(tmp_path)
    cache.write("2020-01", collection())
    digest = cache.load("2020-01").collection_sha256
    cache.write_body("2020-01", digest, "20200117000410", b"<html>ok</html>", url="https://kind.krx.co.kr/body")
    (directory(tmp_path) / "bodies" / "20200117000410.html").write_bytes(b"corrupt")
    with pytest.raises(CacheError, match="hash mismatch"):
        cache.body_receipts("2020-01")


def test_body_source_must_belong_to_snapshot(tmp_path) -> None:
    cache = SnapshotWriter(tmp_path)
    cache.write("2020-01", collection())
    digest = cache.load("2020-01").collection_sha256
    with pytest.raises(CacheError, match="not part"):
        cache.write_body("2020-01", digest, "20200117000411", b"body", url="x")
