"""KIND whole-market monthly disclosure collection and original-body retrieval."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Any

import requests
from bs4 import BeautifulSoup

from .cache import SnapshotWriter
from .models import (
    BASE_TITLE,
    KIND_SOURCE,
    CollectionCoverage,
    DisclosureRecord,
    KindCollection,
    RawPage,
    parse_disclosure_time,
)
from .transport import (
    KindBlockedError,
    KindPaginationError,
    KindResponseError,
    request_with_policy,
)


@dataclass(frozen=True)
class FetchPage:
    rows: tuple[dict[str, Any], ...]
    raw: RawPage
    total: int
    total_pages: int
    current_page: int


class KindClient:
    def __init__(self, session: requests.Session | None = None, *, timeout: float = 30,
                 max_retries: int = 2, max_response_bytes: int = 8 * 1024 * 1024,
                 max_redirects: int = 5, max_body_candidates: int = 16) -> None:
        if not 0 <= max_response_bytes <= 64 * 1024 * 1024:
            raise ValueError("max_response_bytes must be between 0 and 64 MiB")
        if not 0 <= max_redirects <= 20:
            raise ValueError("max_redirects must be between 0 and 20")
        if not 1 <= max_body_candidates <= 64:
            raise ValueError("max_body_candidates must be between 1 and 64")
        self.session = session or requests.Session()
        self.timeout = timeout
        self.max_retries = max_retries
        self.max_response_bytes = max_response_bytes
        self.max_redirects = max_redirects
        self.max_body_candidates = max_body_candidates

    @classmethod
    def from_environment(cls) -> KindClient:
        return cls()

    def _request(self, method: str, url: str, *, params: dict[str, Any] | None = None,
                 data: dict[str, Any] | None = None, encoding: str = "utf-8") -> tuple[str, RawPage]:
        responses: list[requests.Response] = []
        response = request_with_policy(
            self.session, method, url, params=params, data=data, timeout=self.timeout,
            retries=self.max_retries, responses=responses, allow_redirects=False,
        )
        # ``request_with_policy`` records every response before this decoding
        # step, so the final response bytes are the original server bytes.
        if responses:
            final = responses[-1]
        else:
            final = response
        body = final.content
        if len(body) > self.max_response_bytes:
            raise KindResponseError("KIND response exceeded the configured byte bound")
        final.encoding = encoding
        sent_params = params if method.upper() == "GET" else data
        raw = RawPage(
            method=method.upper(), url=final.url,
            params={k: str(v) for k, v in (sent_params or {}).items()},
            status_code=final.status_code, body=body,
            headers={"Content-Type": final.headers.get("Content-Type", "")},
        )
        if final.status_code >= 400:
            raise requests.HTTPError(f"KIND HTTP {final.status_code}: {final.url}", response=final)
        return final.text, raw

    def _fetch_page(self, start: date, end: date, page: int, *, market_type: str,
                    page_size: int) -> FetchPage:
        from krx_kind_data_api import client as library_client
        from krx_kind_data_api import transport as library_transport

        params = {
            "fromDate": start.isoformat(), "toDate": end.isoformat(),
            "disclosureType": "02:0341", "reportNm": BASE_TITLE,
            "marketType": market_type, "currentPageSize": str(page_size),
            "pageIndex": str(page), "lastReport": "",
        }
        captured: dict[str, Any] = {}
        original = library_transport.request

        def capture(path: str, request_params: dict[str, Any] | None = None, **kwargs: Any) -> str:
            html, raw = self._request(
                str(kwargs.get("http", "post")).upper(), library_transport._url(path),
                params=request_params, encoding=str(kwargs.get("encoding", "utf-8")),
            )
            captured.update(html=html, raw=raw)
            return html

        library_transport.request = capture
        try:
            frame = library_client.fetch("disclosure_details", session=self.session,
                                         timeout=self.timeout, **params)
        finally:
            library_transport.request = original
        if "raw" not in captured:
            raise KindResponseError("KIND library did not issue the expected HTTP request")
        rows = tuple(dict(zip(frame.columns, values)) for values in frame.itertuples(index=False, name=None))
        total, total_pages, current = self._pagination(captured["html"])
        if current != page:
            raise KindPaginationError(f"KIND returned page {current}, requested {page}")
        return FetchPage(rows=rows, raw=captured["raw"], total=total,
                         total_pages=total_pages, current_page=current)

    @staticmethod
    def _pagination(html: str) -> tuple[int, int, int]:
        soup = BeautifulSoup(html, "html.parser")
        info = soup.select_one(".paging-group .info")
        match = re.search(r"전체\s*<em>([\d,]+)</em>건\s*:\s*<strong>(\d+)</strong>/(\d+)",
                          str(info) if info else "")
        if not match:
            raise KindPaginationError("KIND pagination metadata is missing")
        total, current, total_pages = (int(value.replace(",", "")) for value in match.groups())
        if total < 0 or current < 1 or total_pages < 1:
            raise KindPaginationError("KIND pagination metadata is invalid")
        return total, total_pages, current

    def fetch_month(self, start: date, end: date, *, market_type: str = "",
                    page_size: int = 100, max_pages: int = 1000) -> tuple[list[RawPage], list[dict[str, Any]]]:
        if not 1 <= page_size <= 100:
            raise ValueError("page_size must be <= 100")
        if not 1 <= max_pages <= 10000:
            raise ValueError("max_pages must be between 1 and 10000")
        if start > end:
            raise ValueError("start must not be after end")
        pages: list[FetchPage] = []
        expected_total: int | None = None
        page = 1
        while True:
            fetched = self._fetch_page(start, end, page, market_type=market_type, page_size=page_size)
            if expected_total is None:
                expected_total = fetched.total
            elif fetched.total != expected_total or fetched.total_pages != pages[0].total_pages:
                raise KindPaginationError("KIND totals changed during pagination")
            pages.append(fetched)
            if page >= fetched.total_pages:
                break
            if page >= max_pages:
                raise KindPaginationError("KIND pagination exceeded the configured page bound")
            page += 1
        rows = [row for fetched in pages for row in fetched.rows]
        if len(rows) != expected_total:
            raise KindPaginationError(
                f"KIND row count {len(rows)} does not reconcile to server total {expected_total}"
            )
        raw_row_count = len(rows)
        by_id: dict[str, dict[str, Any]] = {}
        for row in rows:
            source_id = str(row.get("접수번호") or "")
            if not re.fullmatch(r"\d{14}", source_id):
                raise KindPaginationError(f"KIND returned a row without a valid receipt: {source_id!r}")
            if source_id in by_id:
                continue
            by_id[source_id] = row
        self.last_raw_row_count = raw_row_count
        self.last_server_total = expected_total
        return [p.raw for p in pages], list(by_id.values())

    def normalize_records(self, rows: list[dict[str, Any]], raw_pages: list[RawPage]) -> KindCollection:
        if not raw_pages:
            raise ValueError("raw_pages are required")
        month = raw_pages[0].params["fromDate"][:7]
        start = date.fromisoformat(raw_pages[0].params["fromDate"])
        end = date.fromisoformat(raw_pages[0].params["toDate"])
        records_by_id: dict[str, DisclosureRecord] = {}
        warnings: list[str] = []
        for row in rows:
            title = str(row.get("공시제목") or "").strip()
            source_id = str(row.get("접수번호") or "")
            if source_id in records_by_id:
                continue
            if title != BASE_TITLE and not title.startswith(BASE_TITLE + "("):
                warnings.append(f"title_mismatch:{source_id}")
            published_date, clock, precision, available_at = parse_disclosure_time(str(row.get("시간") or ""))
            records_by_id[source_id] = DisclosureRecord(
                source=KIND_SOURCE, source_id=source_id, title=title,
                published_date=published_date, published_time=clock,
                time_precision=precision, available_at=available_at,
                source_url=str(row.get("상세URL") or ""),
                company_code=str(row.get("회사코드") or "") or None,
                company_name=str(row.get("회사명") or "") or None,
                market=str(row.get("시장") or "") or None,
                submitter=str(row.get("제출인") or "") or None,
                corrected=bool(row.get("정정")), corrected_later=bool(row.get("이후정정")),
                payload=dict(row),
            )
        records = list(records_by_id.values())
        page_entries = [p.to_dict() for p in raw_pages]
        total = getattr(self, "last_server_total", len(records))
        raw_count = getattr(self, "last_raw_row_count", len(records))
        coverage = CollectionCoverage(
            month=month, from_date=start.isoformat(), to_date=end.isoformat(),
            server_filter={"disclosureType": "02:0341", "reportNm": BASE_TITLE,
                           "marketType": raw_pages[0].params.get("marketType", "")},
            page_size=int(raw_pages[0].params["currentPageSize"]),
            page_count=len(raw_pages), server_total=total, row_count=raw_count,
            unique_count=len(records), duplicate_count=raw_count - len(records), pages=page_entries,
            complete=raw_count == total and raw_count == len(records), warnings=warnings,
            body_expected=len(records), resume_required=bool(records), status="body_in_progress",
        )
        return KindCollection(month=month, records=tuple(records),
                              raw_pages=tuple(raw_pages), coverage=coverage)

    def fetch_bodies(self, collection: KindCollection, cache: SnapshotWriter, *,
                     collection_sha256: str, expected_sha256: str | None = None) -> list[dict[str, Any]]:
        """Fetch original bodies incrementally; valid receipts are never refetched."""
        from krx_kind_data_api import transport as library_transport

        results = []
        existing = cache.body_receipts(collection.month)
        current_hash = cache.load(collection.month).collection_sha256
        for record in collection.records:
            if record.source_id in existing:
                results.append(existing[record.source_id])
                continue
            html, raw = self._fetch_body(record.source_id, library_transport)
            if not raw.url.startswith("https://kind.krx.co.kr/external/"):
                raise KindResponseError(f"KIND body was not resolved for {record.source_id}: {raw.url}")
            if not html.strip():
                raise KindResponseError(f"KIND body was empty for {record.source_id}")
            receipt = cache.write_body(
                collection.month, current_hash, record.source_id, raw.body, url=raw.url,
                content_type=raw.headers.get("Content-Type", ""), expected_sha256=expected_sha256,
            )
            current_hash = cache.load(collection.month).collection_sha256
            existing[record.source_id] = receipt
            results.append(receipt)
        return results

    def _fetch_body(self, source_id: str, library_transport: Any) -> tuple[str, RawPage]:
        """Resolve the viewer shell and current body, with bounded candidates."""
        shell, _ = self._request(
            "GET", library_transport._url("common/disclsviewer.do"),
            params={"method": "search", "acptno": source_id, "docno": "",
                    "viewerhost": "", "viewerport": ""}, encoding="euc-kr",
        )
        options = library_transport._CONTENT_ID_RE.findall(shell)
        candidates = [cid for cid, flag in options if flag == "Y"]
        candidates += [cid for cid, flag in reversed(options) if flag != "Y"]
        candidates = list(dict.fromkeys(candidates))[:self.max_body_candidates]
        if not candidates:
            raise KindResponseError(f"KIND viewer shell has no content candidates for {source_id}")
        last_error: Exception | None = None
        for content_id in candidates:
            resolver, _ = self._request(
                "POST", library_transport._url("common/disclsviewer.do"),
                data={"method": "searchContents", "docNo": content_id}, encoding="euc-kr",
            )
            match = library_transport._DOCPATH_RE.search(resolver)
            if not match:
                continue
            url = match.group(1)
            try:
                body, raw = self._request("GET", url, encoding="utf-8")
            except requests.HTTPError as exc:
                status = exc.response.status_code if exc.response is not None else None
                if status == 404:
                    last_error = exc
                    continue
                raise
            except KindResponseError as exc:
                if "HTTP 404" in str(exc):
                    last_error = exc
                    continue
                raise
            if raw.url.startswith("https://kind.krx.co.kr/external/") and body.strip():
                return body, raw
        if last_error is not None:
            raise KindResponseError(f"KIND original body returned 404 for {source_id}") from last_error
        raise KindResponseError(f"KIND original body could not be resolved for {source_id}")


def load_cached_month(cache_root: str, month: str) -> KindCollection | None:
    from pathlib import Path

    return SnapshotWriter(Path(cache_root)).load(month)
