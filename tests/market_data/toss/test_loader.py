from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import pandas as pd
import pytest

from backtest_lab.market_data.toss.client import BAR_COLUMNS, CandlePage, TossClientError
from backtest_lab.market_data.toss.models import IntradayBar
from backtest_lab.market_data.toss.loader import (
    SOURCE,
    TossDataConflict,
    TossIncrementalLoader,
    TossLoaderConfig,
    load_metadata,
    metadata_path,
    parquet_path,
    read_bars,
    sha256_file,
)

SYMBOL = "069500"
MONDAY = date(2025, 1, 6)
TUESDAY = date(2025, 1, 7)
WEDNESDAY = date(2025, 1, 8)


def stamp(day: date, minute: int) -> pd.Timestamp:
    return pd.Timestamp(f"{day.isoformat()} 09:{minute:02d}", tz="Asia/Seoul")


def bar(day: date, minute: int, close: float = 100.0) -> IntradayBar:
    return IntradayBar(SYMBOL, stamp(day, minute), close - 1, close + 1, close - 2, close, 1000)


def session(*days: date, close: float = 100.0) -> list[IntradayBar]:
    return [bar(day, minute, close) for day in days for minute in (1, 2, 3)]


def calendar(day: date, *, business: bool = True) -> dict[str, Any]:
    return {
        "today": {
            "date": day.isoformat(),
            "integrated": {"regularMarket": {
                "startTime": f"{day.isoformat()}T09:00:00+09:00",
                "endTime": f"{day.isoformat()}T09:03:00+09:00",
            }} if business else None,
        },
        "previousBusinessDay": {"date": "2025-01-03", "integrated": True},
        "nextBusinessDay": {"date": "2025-01-09", "integrated": True},
    }


class FakeClient:
    def __init__(self, pages: dict[date, list[list[IntradayBar]]] | None = None) -> None:
        self.pages = pages or {}
        self.calls: list[tuple[str, date]] = []
        self.requests_count = 0
        self.token_requests_count = 0
        self.retry_count = 0
        self.rate_limit_observations: list[dict[str, Any]] = []

    def candles(self, symbol: str, *, before: str, count: int, interval: str, adjusted: bool) -> CandlePage:
        assert symbol == SYMBOL
        assert count == 200
        assert interval == "1m"
        assert adjusted is False
        day = pd.Timestamp(before).date()
        self.calls.append((symbol, day))
        self.requests_count += 1
        pages = self.pages.get(day, [session(day)])
        day_calls = sum(1 for _, called_day in self.calls if called_day == day)
        if day_calls > len(pages):
            raise AssertionError(f"unexpected extra page for {day}")
        page_bars = pages[day_calls - 1]
        next_before = (min(bar.timestamp for bar in page_bars) - pd.Timedelta(minutes=1)) if day_calls < len(pages) else None
        return CandlePage(tuple(page_bars), next_before, None, None, None)

    def krx_calendar(self, day: date) -> dict[str, Any]:
        return calendar(day)


def make_loader(tmp_path: Path, client: FakeClient, calendar_provider=None) -> TossIncrementalLoader:
    return TossIncrementalLoader(
        client,  # type: ignore[arg-type]
        TossLoaderConfig(tmp_path, require_full_regular_session=False),
        calendar_provider=calendar_provider,
        now=lambda: datetime(2025, 1, 9, tzinfo=timezone.utc),
    )


def collect(loader: TossIncrementalLoader, start: date, end: date, **kwargs: Any):
    return loader.collect([SYMBOL], start, end, **kwargs)


def raw_frame() -> pd.DataFrame:
    from backtest_lab.market_data.toss.loader import _bars_frame

    return _bars_frame(session(MONDAY))


def test_loader_writes_expected_raw_layout_complete_metadata_and_bar_end(tmp_path: Path) -> None:
    client = FakeClient()
    loader = make_loader(tmp_path, client)
    report = collect(loader, MONDAY, MONDAY)
    month = "2025-01"
    expected = tmp_path / "toss" / "krx" / "1m" / SYMBOL
    assert (expected / f"{month}.parquet").is_file()
    assert (expected / f"{month}.metadata.json").is_file()
    metadata = load_metadata(loader.config, SYMBOL, month)
    assert metadata["source"] == SOURCE
    assert metadata["timestamp_semantics"] == "bar_end"
    assert metadata["timezone"] == "Asia/Seoul"
    assert metadata["days"][MONDAY.isoformat()]["status"] == "complete"
    assert metadata["complete_dates"] == [MONDAY.isoformat()]
    assert metadata["partial_dates"] == []
    assert metadata["parquet"]["record_count"] == 3
    frame = pd.read_parquet(expected / f"{month}.parquet")
    assert list(frame.columns) == BAR_COLUMNS
    assert frame["timestamp"].dt.strftime("%H:%M").tolist() == ["09:01", "09:02", "09:03"]
    assert report.to_dict()["source"] == SOURCE
    assert report.symbols_report[SYMBOL]["months"][0]["actual_start"].endswith("09:01:00+09:00")
    assert not list(expected.glob("*.tmp"))
    assert not list(expected.glob(".*.tmp"))


def test_holiday_does_not_fetch_candles(tmp_path: Path) -> None:
    client = FakeClient()
    loader = make_loader(tmp_path, client, lambda day: calendar(day, business=False))
    report = collect(loader, MONDAY, MONDAY)
    assert client.calls == []
    metadata = load_metadata(loader.config, SYMBOL, "2025-01")
    assert metadata["days"][MONDAY.isoformat()]["status"] == "holiday"
    assert metadata["holiday_dates"] == [MONDAY.isoformat()]
    assert report.symbols_report[SYMBOL]["months"][0]["status"] == "complete"


def test_partial_day_is_saved_and_only_partial_day_is_refetched(tmp_path: Path) -> None:
    client = FakeClient({MONDAY: [[bar(MONDAY, 1), bar(MONDAY, 2)]], TUESDAY: [session(TUESDAY)]})
    loader = make_loader(tmp_path, client)
    report = collect(loader, MONDAY, MONDAY)
    assert report.symbols_report[SYMBOL]["months"][0]["status"] == "incomplete"
    metadata = load_metadata(loader.config, SYMBOL, "2025-01")
    assert metadata["days"][MONDAY.isoformat()]["status"] == "partial"
    assert metadata["partial_dates"] == [MONDAY.isoformat()]
    assert metadata["missing_dates"] == [MONDAY.isoformat()]
    assert pd.read_parquet(parquet_path(loader.config, SYMBOL, "2025-01"))["timestamp"].tolist() == [stamp(MONDAY, 1), stamp(MONDAY, 2)]
    client.pages[MONDAY] = [session(MONDAY)]
    client.calls.clear()
    report = collect(loader, MONDAY, TUESDAY)
    assert client.calls == [(SYMBOL, MONDAY), (SYMBOL, TUESDAY)]
    assert len(pd.read_parquet(parquet_path(loader.config, SYMBOL, "2025-01"))) == 6
    assert load_metadata(loader.config, SYMBOL, "2025-01")["complete_dates"] == [MONDAY.isoformat(), TUESDAY.isoformat()]


def test_idempotent_rerun_uses_zero_requests_and_preserves_artifacts(tmp_path: Path) -> None:
    client = FakeClient()
    loader = make_loader(tmp_path, client)
    collect(loader, MONDAY, MONDAY)
    parquet = parquet_path(loader.config, SYMBOL, "2025-01")
    metadata_file = metadata_path(loader.config, SYMBOL, "2025-01")
    parquet_bytes = parquet.read_bytes()
    metadata_bytes = metadata_file.read_bytes()
    requests_before = client.requests_count
    report = collect(loader, MONDAY, MONDAY)
    assert report.requests_count == requests_before
    assert client.requests_count == requests_before
    assert len(client.calls) == 1
    assert parquet.read_bytes() == parquet_bytes
    assert metadata_file.read_bytes() == metadata_bytes


def test_incremental_extension_fetches_only_missing_day(tmp_path: Path) -> None:
    client = FakeClient()
    loader = make_loader(tmp_path, client)
    collect(loader, MONDAY, TUESDAY)
    calls_before = len(client.calls)
    report = collect(loader, MONDAY, WEDNESDAY)
    assert client.calls[calls_before:] == [(SYMBOL, WEDNESDAY)]
    assert report.requests_count == 3
    assert load_metadata(loader.config, SYMBOL, "2025-01")["complete_dates"] == [MONDAY.isoformat(), TUESDAY.isoformat(), WEDNESDAY.isoformat()]


def test_force_refresh_refetches_complete_day_and_conflicts_preserve_files(tmp_path: Path) -> None:
    client = FakeClient()
    loader = make_loader(tmp_path, client)
    collect(loader, MONDAY, MONDAY)
    parquet = parquet_path(loader.config, SYMBOL, "2025-01")
    metadata_file = metadata_path(loader.config, SYMBOL, "2025-01")
    parquet_bytes = parquet.read_bytes()
    metadata_bytes = metadata_file.read_bytes()
    client.calls.clear()
    report = collect(loader, MONDAY, MONDAY, force_refresh=True)
    assert report.requests_count == 2
    assert client.calls == [(SYMBOL, MONDAY)]
    client.pages[MONDAY] = [session(MONDAY, close=200)]
    client.calls.clear()
    parquet_bytes = parquet.read_bytes()
    metadata_bytes = metadata_file.read_bytes()
    with pytest.raises(TossDataConflict, match="Conflicting stored/provider bars"):
        collect(loader, MONDAY, MONDAY, force_refresh=True)
    assert parquet.read_bytes() == parquet_bytes
    assert metadata_file.read_bytes() == metadata_bytes
    assert not list(parquet.parent.glob("*.tmp"))
    assert not list(metadata_file.parent.glob(".*.tmp"))


def test_atomic_parquet_write_failure_leaves_original_and_no_temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from backtest_lab.market_data.toss import loader as loader_module

    client = FakeClient()
    loader = make_loader(tmp_path, client)
    collect(loader, MONDAY, MONDAY)
    path = parquet_path(loader.config, SYMBOL, "2025-01")
    original = path.read_bytes()

    def fail_replace(*args: Any) -> None:
        raise OSError("synthetic replace failure")

    monkeypatch.setattr(loader_module.os, "replace", fail_replace)
    with pytest.raises(OSError, match="synthetic replace failure"):
        loader_module._write_parquet_atomic(path, raw_frame())
    assert path.read_bytes() == original
    assert not list(path.parent.glob(".*.tmp"))


def test_atomic_metadata_write_failure_leaves_original_and_no_temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from backtest_lab.market_data.toss import loader as loader_module

    client = FakeClient()
    loader = make_loader(tmp_path, client)
    collect(loader, MONDAY, MONDAY)
    path = metadata_path(loader.config, SYMBOL, "2025-01")
    original = path.read_bytes()

    def fail_replace(*args: Any) -> None:
        raise OSError("synthetic replace failure")

    monkeypatch.setattr(loader_module.os, "replace", fail_replace)
    with pytest.raises(OSError, match="synthetic replace failure"):
        loader_module._atomic_json(path, {"synthetic": True})
    assert path.read_bytes() == original
    assert not list(path.parent.glob(".*.tmp"))


def test_failed_request_is_recorded_and_retried_on_later_run(tmp_path: Path) -> None:
    class FailingClient(FakeClient):
        def candles(self, *args: Any, **kwargs: Any) -> CandlePage:
            raise TossClientError("synthetic bounded failure", status_code=500)

    client = FailingClient()
    loader = make_loader(tmp_path, client)
    report = collect(loader, MONDAY, MONDAY)
    assert report.errors
    metadata = load_metadata(loader.config, SYMBOL, "2025-01")
    assert metadata["days"][MONDAY.isoformat()]["status"] == "failed_request"
    assert metadata["failed_dates"] == [MONDAY.isoformat()]
    assert report.symbols_report[SYMBOL]["months"][0]["status"] == "incomplete"


def test_stale_metadata_without_parquet_refetches_and_recovers(tmp_path: Path) -> None:
    client = FakeClient()
    loader = make_loader(tmp_path, client)
    collect(loader, MONDAY, MONDAY)
    parquet_path(loader.config, SYMBOL, "2025-01").unlink()
    client.calls.clear()
    requests_before = client.requests_count
    report = collect(loader, MONDAY, MONDAY)
    summary = report.symbols_report[SYMBOL]["months"][0]
    assert summary["status"] == "complete"
    assert report.requests_count == requests_before + 1
    assert summary["actual_start"] is not None
    assert parquet_path(loader.config, SYMBOL, "2025-01").is_file()
    metadata = load_metadata(loader.config, SYMBOL, "2025-01")
    assert metadata["parquet"]["sha256"] == sha256_file(parquet_path(loader.config, SYMBOL, "2025-01"))
    assert any("stale" in error.lower() or "differs" in error.lower() for error in metadata["errors"])


def test_wrong_hour_bars_with_matching_minutes_are_partial(tmp_path: Path) -> None:
    expected = {(9, 1), (9, 2), (9, 3)}
    wrong_hour = [
        IntradayBar(SYMBOL, pd.Timestamp(f"{MONDAY.isoformat()} 10:{minute:02d}", tz="Asia/Seoul"), 99, 102, 98, 101, 1000)
        for minute in (1, 2, 3)
    ]
    from backtest_lab.market_data.toss.loader import _day_status

    assert _day_status(wrong_hour, expected) == "partial"


@pytest.mark.parametrize("symbol", [".", ".."])
def test_loader_rejects_dot_symbols(tmp_path: Path, symbol: str) -> None:
    from backtest_lab.market_data.toss.loader import _symbol_dir

    with pytest.raises(ValueError, match="symbol"):
        _symbol_dir(TossLoaderConfig(tmp_path), symbol)


@pytest.mark.parametrize("symbol", [".", ".."])
def test_reader_rejects_dot_symbols_before_filesystem_access(tmp_path: Path, symbol: str) -> None:
    with pytest.raises(ValueError, match="symbol"):
        read_bars(tmp_path, symbol, MONDAY, MONDAY)


def test_month_commit_metadata_failure_rolls_back_prior_artifacts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from backtest_lab.market_data.toss import loader as loader_module

    client = FakeClient()
    loader = make_loader(tmp_path, client)
    collect(loader, MONDAY, MONDAY)
    parquet = parquet_path(loader.config, SYMBOL, "2025-01")
    metadata_file = metadata_path(loader.config, SYMBOL, "2025-01")
    prior_parquet = parquet.read_bytes()
    prior_metadata = metadata_file.read_bytes()
    client.pages[TUESDAY] = [session(TUESDAY)]
    client.calls.clear()
    real_atomic_json = loader_module._atomic_json

    def fail_metadata(path: Path, payload: Any) -> None:
        if path == metadata_file:
            raise OSError("synthetic metadata commit failure")
        real_atomic_json(path, payload)

    monkeypatch.setattr(loader_module, "_atomic_json", fail_metadata)
    with pytest.raises(OSError, match="synthetic metadata commit failure"):
        collect(loader, MONDAY, TUESDAY)
    assert parquet.read_bytes() == prior_parquet
    assert metadata_file.read_bytes() == prior_metadata
    assert not list(parquet.parent.glob(".*.tmp"))
    assert not list(parquet.parent.glob(".*.restore"))
    assert not list(parquet.parent.glob(".*.probe"))


@pytest.mark.parametrize("require_full,expected_status", [
    (True, "source_unavailable"),
    (False, "complete"),
])
def test_delayed_open_policy(tmp_path: Path, require_full: bool, expected_status: str) -> None:
    client = FakeClient()
    loader = TossIncrementalLoader(
        client,  # type: ignore[arg-type]
        TossLoaderConfig(tmp_path, require_full_regular_session=require_full),
        calendar_provider=lambda day: {
            "today": {
                "date": day.isoformat(),
                "integrated": {"regularMarket": {
                    "startTime": f"{day.isoformat()}T09:01:00+09:00",
                    "endTime": f"{day.isoformat()}T09:03:00+09:00",
                }},
            },
        },
        now=lambda: datetime(2025, 1, 9, tzinfo=timezone.utc),
    )
    report = collect(loader, MONDAY, MONDAY)
    metadata = load_metadata(loader.config, SYMBOL, "2025-01")
    assert metadata["days"][MONDAY.isoformat()]["status"] == expected_status
    if require_full:
        assert client.calls == []
        assert report.errors
        assert metadata["source_unavailable_dates"] == [MONDAY.isoformat()]
    else:
        assert client.calls == [(SYMBOL, MONDAY)]
        assert metadata["complete_dates"] == [MONDAY.isoformat()]


def test_duckdb_query_filters_inclusive_dates_and_symbol(tmp_path: Path) -> None:
    client = FakeClient()
    loader = make_loader(tmp_path, client)
    collect(loader, MONDAY, TUESDAY)
    frame = read_bars(tmp_path, SYMBOL, MONDAY, TUESDAY)
    assert len(frame) == 6
    assert frame["timestamp"].is_monotonic_increasing
    assert frame["timestamp"].min() == stamp(MONDAY, 1)
    assert frame["timestamp"].max() == stamp(TUESDAY, 3)
    one_day = read_bars(tmp_path, SYMBOL, TUESDAY, TUESDAY)
    assert len(one_day) == 3
    assert one_day["timestamp"].dt.date.unique().tolist() == [TUESDAY]
    with pytest.raises(FileNotFoundError):
        read_bars(tmp_path, "999999", MONDAY, TUESDAY)
