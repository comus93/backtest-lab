from __future__ import annotations

from datetime import date

import pytest
import requests

from backtest_lab.market_data.kind.client import KindClient
from backtest_lab.market_data.kind.models import BASE_TITLE, DisclosureEvent, RawPage, SecurityAttestation, apply_security_attestation
from backtest_lab.market_data.kind.transport import KindPaginationError, KindResponseError


class FakeLibraryTransport:
    def __init__(self, pages: list[tuple[str, list[dict]]]) -> None:
        self.pages = pages
        self.requests: list[dict] = []
        self.library_requests: list[dict] = []

    def _url(self, path: str) -> str:
        return f"https://kind.krx.co.kr/{path}"

    def request(self, path, params=None, **kwargs):
        self.requests.append({"path": path, "params": params, **kwargs})
        index = len(self.requests) - 1
        raw_html, rows = self.pages[index]
        for row in rows:
            row.setdefault("번호", str(index + 1))
            row.setdefault("시간", "2020-01-17 10:30")
            row.setdefault("시장", "코스피")
            row.setdefault("회사코드", "00123")
            row.setdefault("회사명", "샘플")
            row.setdefault("공시제목", BASE_TITLE)
            row.setdefault("접수번호", f"20200117{index + 1:06d}")
            row.setdefault("제출인", "시장본부")
            row.setdefault("상세URL", "https://kind.krx.co.kr/viewer")
            row.setdefault("정정", False)
            row.setdefault("이후정정", False)
        import re

        match = re.search(r"전체\s*<em>(\d+)</em>건\s*:\s*<strong>(\d+)</strong>/(\d+)", raw_html)
        total, current, pages = map(int, match.groups())
        return html(total, current, pages, rows)


class FakeLibraryClient:
    def __init__(self, transport, calls=None) -> None:
        self.transport = transport
        self.calls = calls

    def fetch(self, name, **kwargs):
        assert name == "disclosure_details"
        self.transport.request("disclosure/details.do", kwargs)
        library_index = len(self.transport.library_requests)
        self.transport.library_requests.append(kwargs)
        rows = self.transport.pages[library_index][1]

        class Frame:
            columns = ["접수번호"]

            def itertuples(self, index, name):
                assert index is False and name is None
                for row in rows:
                    yield (row["접수번호"],)

        return Frame()


def html(total: int, current: int, total_pages: int, rows: list[dict] | None = None) -> str:
    body_rows = []
    for index, row in enumerate(rows or []):
        receipt = row.get("접수번호", f"20200117{index + 1:06d}")
        title = row.get("공시제목", BASE_TITLE).replace('"', "&quot;")
        company = row.get("회사명", "샘플")
        code = row.get("회사코드", "00123")
        body_rows.append(
            "<tr>"
            f'<td>{index + 1}</td><td>{row.get("시간", "2020-01-17 10:30")}</td>'
            f'<td><img class="legend" alt="{row.get("시장", "코스피")}">'
            f'<a onclick="companysummary_open(\'{code}\')">{company}</a></td>'
            f'<td><a title="{title}" onclick="openDisclsViewer(\'{receipt}\',\'\')">{title}</a></td>'
            f'<td>{row.get("제출인", "시장본부")}</td></tr>'
        )
    table = '<table class="list type-00 mt10"><tbody>' + "".join(body_rows) + "</tbody></table>"
    return (
        f"<html><body>{table}<div class=\"paging-group\"><div class=\"info\">"
        f'전체 <em>{total}</em>건 : <strong>{current}</strong>/{total_pages}'
        "</div></div></body></html>"
    )


def install_fake_library(monkeypatch, transport) -> None:
    import krx_kind_data_api

    monkeypatch.setattr(krx_kind_data_api, "transport", transport)
    monkeypatch.setattr(krx_kind_data_api, "client", FakeLibraryClient(transport))


class RecordingClient(KindClient):
    def __init__(self, transport=None) -> None:
        super().__init__()
        self.transport = transport
        self.calls: list[dict] = []

    def _request(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        index = len(self.calls) - 1
        if method == "POST":
            raw_html, fixture_rows = self.transport.pages[index]
            import re

            match = re.search(r"전체\s*<em>(\d+)</em>건\s*:\s*<strong>(\d+)</strong>/(\d+)", raw_html)
            total, current, pages = map(int, match.groups())
            source = html(total, current, pages, fixture_rows)
            return source, RawPage(
                method=method, url=url,
                params={k: str(v) for k, v in (kwargs.get("params") or {}).items()},
                status_code=200, body=source.encode(),
            )
        return "<html>body</html>", RawPage(method, url, {}, 200, b"<html>body</html>")


def test_monthly_pagination_uses_server_filters_and_deduplicates(monkeypatch) -> None:
    rows = [{"접수번호": "20200117000001"}, {"접수번호": "20200117000002"}]
    library = FakeLibraryTransport([
        (html(2, 1, 2), rows[:1]),
        (html(2, 2, 2), rows[1:]),
    ])
    install_fake_library(monkeypatch, library)
    client = RecordingClient(library)
    import krx_kind_data_api
    krx_kind_data_api.client = FakeLibraryClient(library, client.calls)
    raw, records = client.fetch_month(date(2020, 1, 1), date(2020, 2, 1), page_size=100)
    assert len(raw) == 2
    assert [row["접수번호"] for row in records] == ["20200117000001", "20200117000002"]
    sent = library.library_requests[0]
    assert sent["disclosureType"] == "02:0341"
    assert sent["reportNm"] == BASE_TITLE
    assert sent["marketType"] == ""
    assert sent["currentPageSize"] == "100"
    assert raw[0].body.startswith(b"<html>")


def test_total_mismatch_is_rejected(monkeypatch) -> None:
    library = FakeLibraryTransport([(html(3, 1, 1), [{"접수번호": "20200117000001"}])])
    install_fake_library(monkeypatch, library)
    with pytest.raises(KindPaginationError, match="does not reconcile"):
        RecordingClient(library).fetch_month(date(2020, 1, 1), date(2020, 2, 1))


def test_page_clamping_is_rejected(monkeypatch) -> None:
    library = FakeLibraryTransport([
        (html(2, 1, 2), [{"접수번호": "20200117000001"}]),
        (html(2, 1, 2), [{"접수번호": "20200117000002"}]),
    ])
    install_fake_library(monkeypatch, library)
    with pytest.raises(KindPaginationError, match="requested 2"):
        RecordingClient(library).fetch_month(date(2020, 1, 1), date(2020, 2, 1))


def test_page_size_over_100_is_rejected_without_http() -> None:
    with pytest.raises(ValueError, match="<= 100"):
        RecordingClient().fetch_month(date(2020, 1, 1), date(2020, 2, 1), page_size=101)


def test_title_suffix_is_preserved_without_security_inference() -> None:
    client = KindClient()
    raw = RawPage("POST", "https://kind.krx.co.kr/disclosure/details.do", {
        "fromDate": "2020-01-01", "toDate": "2020-02-01", "currentPageSize": "100",
    }, 200, b"raw")
    row = {
        "시간": "2020-01-17 10:30", "공시제목": BASE_TITLE + "(샘플우선주)",
        "접수번호": "20200117000001", "회사코드": "00123", "회사명": "샘플",
    }
    result = client.normalize_records([row], [raw])
    record = result.records[0]
    assert record.title_suffix == "(샘플우선주)"
    assert record.security_code is None
    assert record.security_resolution == "unresolved"
    assert record.eligibility_status == "pending_security_resolution"
    assert record.exclusion_reason == "security_identity_unresolved"
    assert record.payload["공시제목"] == BASE_TITLE + "(샘플우선주)"
    event = DisclosureEvent.from_record(record)
    assert event.symbol is None
    assert event.issuer_code == "00123"
    assert event.published_at is not None


def test_date_only_source_does_not_invent_published_at() -> None:
    client = KindClient()
    raw = RawPage("POST", "https://kind.krx.co.kr/disclosure/details.do", {
        "fromDate": "2020-01-01", "toDate": "2020-02-01", "currentPageSize": "100",
    }, 200, b"raw")
    row = {"시간": "2020-01-17", "공시제목": BASE_TITLE, "접수번호": "20200117000001"}
    record = client.normalize_records([row], [raw]).records[0]
    event = DisclosureEvent.from_record(record)
    assert event.time_precision == "date"
    assert event.published_at is None
    assert event.available_at.isoformat() == "2020-01-17T23:59:59+09:00"


def test_security_attestation_requires_explicit_identity_and_basis() -> None:
    attestation = SecurityAttestation(
        source="kind", source_id="20200117000001", security_code="005930",
        security_type="common", status="confirmed", basis="synthetic historical mapping",
        as_of=date(2020, 1, 17),
    )
    assert attestation.security_code == "005930"
    with pytest.raises(ValueError, match="six-character"):
        SecurityAttestation("kind", "20200117000001", "00123", "common", "confirmed",
                            "not a ticker", date(2020, 1, 17))


def test_attestation_projects_confirmed_and_preferred_without_issuer_inference() -> None:
    client = KindClient()
    raw = RawPage("POST", "https://kind.krx.co.kr/disclosure/details.do", {
        "fromDate": "2020-01-01", "toDate": "2020-02-01", "currentPageSize": "100",
    }, 200, b"raw")
    row = {"시간": "2020-01-17 10:30", "공시제목": BASE_TITLE, "접수번호": "20200117000001",
           "회사코드": "00123", "회사명": "샘플"}
    record = client.normalize_records([row], [raw]).records[0]
    preferred = apply_security_attestation(record, SecurityAttestation(
        "kind", record.source_id, "001235", "preferred", "excluded_preferred",
        "synthetic historical security mapping", date(2020, 1, 17),
    ))
    assert preferred.eligibility_status == "excluded_preferred"
    assert DisclosureEvent.from_record(preferred).symbol is None
    confirmed = apply_security_attestation(record, SecurityAttestation(
        "kind", record.source_id, "001230", "common", "confirmed",
        "synthetic historical security mapping", date(2020, 1, 17),
    ))
    assert confirmed.eligibility_status == "included_common"
    assert DisclosureEvent.from_record(confirmed).symbol == "001230"
    assert confirmed.company_code == "00123"


def test_request_preserves_original_response_bytes(monkeypatch) -> None:
    client = KindClient()

    class Response:
        content = "<html>샘플</html>".encode()
        status_code = 200
        encoding = "utf-8"
        url = "https://kind.krx.co.kr/test"
        headers = {"Content-Type": "text/html; charset=utf-8"}
        text = "<html>샘플</html>"

    calls = []

    def request(session, method, url, **kwargs):
        calls.append(kwargs)
        return Response()

    monkeypatch.setattr("backtest_lab.market_data.kind.client.request_with_policy", request)
    text, raw = client._request("GET", "https://kind.krx.co.kr/test")
    assert text == "<html>샘플</html>"
    assert raw.body == Response.content
    assert raw.headers["Content-Type"] == "text/html; charset=utf-8"
    assert calls[0]["responses"] is not None


def test_response_byte_bound_rejects_before_return(monkeypatch) -> None:
    client = KindClient(max_response_bytes=2)

    class Response:
        content = b"large"
        status_code = 200
        encoding = "utf-8"
        url = "https://kind.krx.co.kr/test"
        headers = {"Content-Type": "text/html"}
        text = "large"

    monkeypatch.setattr("backtest_lab.market_data.kind.client.request_with_policy",
                        lambda *args, **kwargs: Response())
    with pytest.raises(KindResponseError, match="byte bound"):
        client._request("GET", "https://kind.krx.co.kr/test")


def test_body_candidate_processing_is_bounded(monkeypatch) -> None:
    client = KindClient(max_body_candidates=2)
    calls = []

    class LibraryTransport:
        _CONTENT_ID_RE = __import__("re").compile(r"option value=['\"](\d{14})\|([YN])")
        _DOCPATH_RE = __import__("re").compile(r"(https?://[^\s'\"]+?\.htm)")

        def _url(self, path):
            return f"https://kind.krx.co.kr/{path}"

    def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        if len(calls) == 1:
            text = "".join(f"<option value='2020011700000{i}|Y'>" for i in range(1, 5))
            return text, RawPage(method, url, {}, 200, text.encode())
        if len(calls) == 2:
            text = "https://kind.krx.co.kr/external/blank/20200117000001/blank.htm"
            return text, RawPage(method, url, {}, 200, text.encode())
        url = "https://kind.krx.co.kr/external/2020/01/17/000001/20200117000001/70805.htm"
        return "<html>body</html>", RawPage(method, url, {}, 200, b"<html>body</html>")
    monkeypatch.setattr(client, "_request", request)
    body, raw = client._fetch_body("20200117000001", LibraryTransport())
    assert body == "<html>body</html>"
    assert raw.url.startswith("https://kind.krx.co.kr/external/")
    assert len(calls) == 3
