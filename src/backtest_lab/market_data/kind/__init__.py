from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any

import requests

from backtest_lab.market_data.kind.cache import CACHE_VERSION, CacheError, SnapshotWriter
from backtest_lab.market_data.kind.client import KindClient
from backtest_lab.market_data.kind.models import KindCollection
from backtest_lab.market_data.kind.transport import (
    KindBlockedError,
    KindResponseError,
    KindTransportError,
    install_transport_policy,
)


@dataclass(frozen=True)
class CollectionOptions:
    """A server-filtered KIND month. Empty market_type means all markets."""

    month: str
    cache_root: Path
    refresh: bool = False
    market_type: str = ""
    include_bodies: bool = True
    page_size: int = 100

    def __post_init__(self) -> None:
        year, month = self.month.split("-")
        date(int(year), int(month), 1)
        if self.month != f"{int(year):04d}-{int(month):02d}":
            raise ValueError("month must be YYYY-MM")
        if not 1 <= self.page_size <= 100:
            raise ValueError("page_size must be between 1 and 100")


def _error_type(exc: BaseException) -> str:
    return type(exc).__name__


def collect_month(options: CollectionOptions, *, client: KindClient | None = None) -> KindCollection:
    """Collect one month with atomic list snapshots and explicit body resume.

    A complete cached month is reused without HTTP. Body-only resume verifies
    every cached hash and fetches only missing sources. A failed body request is
    recorded in the manifest and re-raised; the next call resumes. ``refresh``
    explicitly replaces the list snapshot only after replacement collection.
    """
    install_transport_policy()
    start = date.fromisoformat(f"{options.month}-01")
    end = date(start.year + (start.month == 12), start.month % 12 + 1, 1)
    cache = SnapshotWriter(options.cache_root, CACHE_VERSION)
    client = client or KindClient.from_environment()
    cached = cache.load(options.month) if not options.refresh else None
    if cached is not None:
        if options.include_bodies and cached.coverage.resume_required:
            return _resume_bodies(cached, cache, client)
        return cached

    raw_pages, rows = client.fetch_month(
        start, end, market_type=options.market_type, page_size=options.page_size,
    )
    collection = client.normalize_records(rows, raw_pages)
    collection_sha256 = cache.write(options.month, collection, replace=options.refresh)
    collection = replace(collection, collection_sha256=collection_sha256,
                         list_sha256=collection_sha256)
    if options.include_bodies:
        return _resume_bodies(collection, cache, client)
    return collection


def _resume_bodies(collection: KindCollection, cache: SnapshotWriter,
                   client: KindClient) -> KindCollection:
    existing = cache.body_receipts(collection.month)
    if len(existing) == len(collection.records):
        cache.mark_bodies_complete(collection.month, collection.collection_sha256)
        return cache.load(collection.month) or collection
    list_hash = collection.list_snapshot_sha256
    try:
        client.fetch_bodies(
            collection, cache, collection_sha256=list_hash, expected_sha256=list_hash,
        )
        current = cache.load(collection.month)
        if current is not None:
            cache.mark_bodies_complete(collection.month, current.collection_sha256)
    except KindBlockedError as exc:
        current = cache.load(collection.month)
        if current is not None:
            completed = cache.body_receipts(collection.month)
            pending = [row.source_id for row in collection.records if row.source_id not in completed]
            cache.record_failure(
                collection.month, current.collection_sha256, phase="body",
                source_id=pending[0] if pending else None,
                error_type=_error_type(exc), message=str(exc),
                resume="resolve the KIND access block, then call collect_month with the same cache root",
            )
        raise
    except (KindTransportError, KindResponseError, requests.RequestException, CacheError, ValueError) as exc:
        current = cache.load(collection.month)
        if current is not None:
            completed = cache.body_receipts(collection.month)
            pending = [row.source_id for row in collection.records if row.source_id not in completed]
            cache.record_failure(
                collection.month, current.collection_sha256, phase="body",
                source_id=pending[0] if pending else None,
                error_type=_error_type(exc), message=str(exc),
                resume="call collect_month with the same cache root and include_bodies=True",
            )
        raise
    return cache.load(collection.month) or collection


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Collect KIND investment-warning advance notices")
    parser.add_argument("month", help="YYYY-MM, inclusive disclosure month")
    parser.add_argument("--cache-root", type=Path, required=True)
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--market-type", default="", choices=("", "1", "2"))
    parser.add_argument("--page-size", type=int, default=100)
    parser.add_argument("--no-bodies", action="store_true")
    args = parser.parse_args()
    result = collect_month(CollectionOptions(**{**vars(args), "include_bodies": not args.no_bodies}))
    print(json.dumps(asdict(result.coverage), ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
