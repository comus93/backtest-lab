from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from backtest_lab.market_data.kind import CollectionOptions, collect_month
from backtest_lab.market_data.kind.cache import SnapshotWriter
from backtest_lab.market_data.kind.client import KindClient
from backtest_lab.market_data.kind.models import BASE_TITLE, KindCollection, RawPage
from backtest_lab.market_data.kind.transport import KindResponseError


def raw_page() -> RawPage:
    return RawPage(
        "POST", "https://kind.krx.co.kr/disclosure/details.do",
        {"fromDate": "2020-01-01", "toDate": "2020-02-01", "currentPageSize": "100",
         "disclosureType": "02:0341", "reportNm": BASE_TITLE, "marketType": ""},
        200, b"<html>synthetic</html>",
    )


def rows() -> list[dict]:
    return [
        {"시간": "2020-01-17 10:30", "공시제목": BASE_TITLE + "(샘플우선주)",
         "접수번호": "20200117000001", "회사코드": "00123", "회사명": "샘플"},
        {"시간": "2020-01-20 09:00", "공시제목": BASE_TITLE,
         "접수번호": "20200120000002", "회사코드": "00456", "회사명": "다른샘플"},
    ]


class FakeClient(KindClient):
    def __init__(self) -> None:
        super().__init__()
        self.list_calls = 0
        self.body_calls: list[str] = []
        self.fail_body: str | None = None
        self.bodies = {
            "20200117000001": b"<html>first original</html>",
            "20200120000002": b"<html>second original</html>",
        }

    def fetch_month(self, start, end, **kwargs):
        self.list_calls += 1
        return [raw_page()], rows()

    def _fetch_body(self, source_id, library_transport):
        self.body_calls.append(source_id)
        if self.fail_body == source_id:
            raise KindResponseError("synthetic body failure")
        url = f"https://kind.krx.co.kr/external/2020/01/17/000001/{source_id}/70805.htm"
        return self.bodies[source_id].decode(), RawPage("GET", url, {}, 200, self.bodies[source_id])


def test_collection_resume_fetches_only_missing_bodies(tmp_path) -> None:
    client = FakeClient()
    client.fail_body = "20200120000002"
    options = CollectionOptions("2020-01", tmp_path)
    with pytest.raises(KindResponseError, match="synthetic body failure"):
        collect_month(options, client=client)
    failed = SnapshotWriter(tmp_path).load("2020-01")
    assert failed.coverage.status == "failed"
    assert failed.coverage.failed_source_ids == ["20200120000002"]
    assert failed.coverage.resume_required is True
    assert failed.coverage.body_cached == 1
    assert failed.list_snapshot_sha256

    client.fail_body = None
    complete = collect_month(options, client=client)
    assert client.list_calls == 1
    assert client.body_calls == ["20200117000001", "20200120000002", "20200120000002"]
    assert complete.coverage.status == "complete"
    assert complete.coverage.body_cached == 2
    assert complete.coverage.failed_source_ids == []
    assert complete.list_snapshot_sha256 == failed.list_snapshot_sha256
    assert complete.collection_sha256 != failed.collection_sha256

    calls = list(client.body_calls)
    cached = collect_month(options, client=client)
    assert cached.collection_sha256 == complete.collection_sha256
    assert client.body_calls == calls


def test_cached_list_without_bodies_is_resumed_without_list_http(tmp_path) -> None:
    client = FakeClient()
    options = CollectionOptions("2020-01", tmp_path, include_bodies=False)
    listed = collect_month(options, client=client)
    assert client.list_calls == 1
    assert client.body_calls == []
    complete = collect_month(replace(options, include_bodies=True), client=client)
    assert client.list_calls == 1
    assert complete.coverage.body_cached == 2


def test_list_failure_does_not_replace_previous_snapshot(tmp_path) -> None:
    client = FakeClient()
    options = CollectionOptions("2020-01", tmp_path)
    original = collect_month(options, client=client)
    original_digest = original.collection_sha256

    class FailingClient(FakeClient):
        def fetch_month(self, start, end, **kwargs):
            raise KindResponseError("synthetic list failure")

    with pytest.raises(KindResponseError, match="synthetic list failure"):
        collect_month(replace(options, refresh=True), client=FailingClient())
    assert SnapshotWriter(tmp_path).load("2020-01").collection_sha256 == original_digest
