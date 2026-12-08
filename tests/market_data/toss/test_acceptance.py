from __future__ import annotations

import json
from dataclasses import asdict
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from backtest_lab.market_data.toss.client import CandlePage, TossClient, TossCredentials
from backtest_lab.market_data.toss.loader import (
    BAR_COLUMNS,
    SCHEMA_VERSION,
    SOURCE,
    TossDataConflict,
    TossIncrementalLoader,
    TossLoaderConfig,
    load_metadata,
    metadata_path,
    read_bars,
)
from backtest_lab.market_data.toss.models import IntradayBar, PriceBar
from backtest_lab.market_data.toss.reader import TossParquetReader

SYMBOL = "005930"
MONDAY = date(2025, 1, 6)
TUESDAY = date(2025, 1, 7)


def raw_candle(day: date) -> dict[str, object]:
    return {
        "timestamp": pd.Timestamp(day, tz="Asia/Seoul").isoformat(),
        "openPrice": "70000",
        "highPrice": "71000",
        "lowPrice": "69000",
        "closePrice": "70500",
        "volume": "10000000",
        "currency": "KRW",
    }


class Response:
    status_code = 200
    headers: dict[str, str] = {}

    def __init__(self, candles: list[dict[str, object]], next_before: str | None = None) -> None:
        self.candles = candles
        self.next_before = next_before

    def json(self) -> dict[str, object]:
        return {"result": {"candles": self.candles, "nextBefore": self.next_before}}


class DailyClient:
    def __init__(self, pages: dict[date, list[list[PriceBar]]] | None = None) -> None:
        self.pages = pages or {}
        self.calls: list[tuple[str, str, str, bool]] = []
        self.requests_count = 0
        self.token_requests_count = 0
        self.retry_count = 0
        self.rate_limit_observations: list[dict[str, object]] = []

    def candles(self, symbol: str, *, before: str, count: int, interval: str, adjusted: bool) -> CandlePage:
        day = pd.Timestamp(before).date()
        self.calls.append((symbol, day.isoformat(), interval, adjusted))
        self.requests_count += 1
        pages = self.pages.get(day, [[daily_bar(day)]])
        day_calls = sum(1 for item in self.calls if item[0] == symbol and item[1] == day.isoformat())
        bars = pages[min(day_calls - 1, len(pages) - 1)]
        next_before = (min(bar.timestamp for bar in bars) - pd.Timedelta(days=1)).isoformat() if day_calls < len(pages) else None
        return CandlePage(tuple(bars), pd.Timestamp(next_before) if next_before else None, None, None, None)

    def krx_calendar(self, day: date) -> dict[str, object]:
        return {
            "today": {
                "date": day.isoformat(),
                "integrated": {"regularMarket": {
                    "startTime": f"{day.isoformat()}T09:00:00+09:00",
                    "endTime": f"{day.isoformat()}T15:30:00+09:00",
                }},
            },
        }


def daily_bar(day: date, close: float = 70500.0) -> PriceBar:
    return PriceBar(
        SYMBOL, pd.Timestamp(day, tz="Asia/Seoul"), 70000, max(71000, close), 69000, close, 10_000_000,
        interval="1d", session=day.isoformat(), source=SOURCE, price_basis="unadjusted",
    )


def make_loader(tmp_path: Path, client: DailyClient, **kwargs: object) -> TossIncrementalLoader:
    return TossIncrementalLoader(
        client,  # type: ignore[arg-type]
        TossLoaderConfig(tmp_path, interval="1d", **kwargs),
        now=lambda: datetime(2025, 1, 9, tzinfo=timezone.utc),
    )


def test_daily_client_normalizes_raw_response_as_neutral_price() -> None:
    class TokenResponse:
        status_code = 200
        headers: dict[str, str] = {}

        def json(self) -> dict[str, object]:
            return {"access_token": "synthetic-token", "expires_in": 3600}

    def transport(method: str, url: str, **kwargs: object) -> object:
        return TokenResponse() if url.endswith("/oauth2/token") else Response([raw_candle(MONDAY)])

    client = TossClient(TossCredentials("synthetic", "synthetic"), transport=transport)
    bar = client.candles(SYMBOL, before=pd.Timestamp(MONDAY, tz="Asia/Seoul"), interval="1d").candles[0]
    assert isinstance(bar, PriceBar)
    assert asdict(bar) == {
        "symbol": SYMBOL,
        "timestamp": pd.Timestamp(MONDAY, tz="Asia/Seoul"),
        "open": 70000.0,
        "high": 71000.0,
        "low": 69000.0,
        "close": 70500.0,
        "volume": 10_000_000.0,
        "interval": "1d",
        "session": MONDAY.isoformat(),
        "source": SOURCE,
        "currency": "KRW",
        "price_basis": "unadjusted",
    }



def test_daily_cache_records_neutral_schema_coverage_and_provenance(tmp_path: Path) -> None:
    client = DailyClient()
    loader = make_loader(tmp_path, client)
    loader.collect([SYMBOL], MONDAY, TUESDAY)
    path = tmp_path / "toss" / "krx" / "1d" / SYMBOL / "2025-01.parquet"
    metadata = load_metadata(loader.config, SYMBOL, "2025-01")
    frame = pd.read_parquet(path)
    assert list(frame.columns) == BAR_COLUMNS + ["session"]
    assert metadata["schema_version"] == SCHEMA_VERSION
    assert metadata["source"] == SOURCE
    assert metadata["interval"] == "1d"
    assert metadata["adjusted"] == "unadjusted"
    assert metadata["timestamp_semantics"] == "session_date"
    assert metadata["timezone"] == "Asia/Seoul"
    assert metadata["expected_session_dates"] == [MONDAY.isoformat(), TUESDAY.isoformat()]
    assert metadata["complete_dates"] == [MONDAY.isoformat(), TUESDAY.isoformat()]
    assert metadata["missing_dates"] == []
    assert metadata["days"][MONDAY.isoformat()]["record_count"] == 1
    assert metadata["parquet"]["record_count"] == 2
    assert len(metadata["parquet"]["sha256"]) == 64
    bars = list(TossParquetReader(tmp_path).read_prices([SYMBOL], MONDAY.isoformat(), TUESDAY.isoformat()))
    assert [bar.interval for bar in bars] == ["1d", "1d"]
    assert [bar.session for bar in bars] == [MONDAY.isoformat(), TUESDAY.isoformat()]
    assert [bar.price_basis for bar in bars] == ["unadjusted", "unadjusted"]
    assert [bar.source for bar in bars] == [SOURCE, SOURCE]


def test_daily_pagination_uses_inclusive_cursor_without_duplicate_rows(tmp_path: Path) -> None:
    monday = daily_bar(MONDAY)
    tuesday = daily_bar(TUESDAY)
    # Real P0 behavior: a cursor at midnight includes that day's candle and the
    # next page repeats the boundary candle. The loader must reconcile it.
    client = DailyClient({
        TUESDAY: [[tuesday, monday]],
        MONDAY: [[monday]],
    })
    loader = make_loader(tmp_path, client)
    report = loader.collect([SYMBOL], MONDAY, TUESDAY)
    assert report.errors == []
    assert client.calls == [(SYMBOL, MONDAY.isoformat(), "1d", False), (SYMBOL, TUESDAY.isoformat(), "1d", False)]
    assert len(read_bars(tmp_path, SYMBOL, MONDAY, TUESDAY, interval="1d")) == 2


def test_daily_client_iteration_reconciles_inclusive_boundary() -> None:
    class TokenResponse:
        status_code = 200
        headers: dict[str, str] = {}

        def json(self) -> dict[str, object]:
            return {"access_token": "synthetic-token", "expires_in": 3600}

    monday = raw_candle(MONDAY)
    tuesday = raw_candle(TUESDAY)
    pages = iter([
        Response([tuesday, monday], pd.Timestamp(MONDAY, tz="Asia/Seoul").isoformat()),
        Response([monday]),
    ])

    def transport(method: str, url: str, **kwargs: object) -> object:
        return TokenResponse() if url.endswith("/oauth2/token") else next(pages)

    client = TossClient(
        TossCredentials("synthetic", "synthetic"),
        transport=transport,
        sleep=lambda seconds: None,
        monotonic=lambda: 0.0,
    )
    bars = [
        bar
        for page in client.iter_candles(
            SYMBOL,
            before=pd.Timestamp(TUESDAY, tz="Asia/Seoul"),
            stop_at=pd.Timestamp(MONDAY, tz="Asia/Seoul"),
            interval="1d",
        )
        for bar in page
    ]
    assert [bar.timestamp for bar in bars] == [daily_bar(TUESDAY).timestamp, daily_bar(MONDAY).timestamp]


def test_daily_missing_day_is_recorded_and_recovered_without_fetching_complete_days(tmp_path: Path) -> None:
    client = DailyClient({TUESDAY: [[]]})
    loader = make_loader(tmp_path, client)
    report = loader.collect([SYMBOL], MONDAY, TUESDAY)
    summary = report.symbols_report[SYMBOL]["months"][0]
    assert summary["status"] == "incomplete"
    metadata = load_metadata(loader.config, SYMBOL, "2025-01")
    assert metadata["days"][TUESDAY.isoformat()]["status"] == "suspected_suspension"
    assert metadata["complete_dates"] == [MONDAY.isoformat()]
    assert metadata["missing_dates"] == []
    assert metadata["suspected_suspension_dates"] == [TUESDAY.isoformat()]
    client.pages[TUESDAY] = [[daily_bar(TUESDAY)]]
    client.calls.clear()
    report = loader.collect([SYMBOL], MONDAY, TUESDAY)
    assert report.errors == []
    assert client.calls == [(SYMBOL, TUESDAY.isoformat(), "1d", False)]
    assert load_metadata(loader.config, SYMBOL, "2025-01")["complete_dates"] == [MONDAY.isoformat(), TUESDAY.isoformat()]


def test_daily_conflict_preserves_prior_artifacts(tmp_path: Path) -> None:
    client = DailyClient()
    loader = make_loader(tmp_path, client)
    loader.collect([SYMBOL], MONDAY, MONDAY)
    path = tmp_path / "toss" / "krx" / "1d" / SYMBOL / "2025-01.parquet"
    metadata_file = metadata_path(loader.config, SYMBOL, "2025-01")
    parquet_bytes = path.read_bytes()
    metadata_bytes = metadata_file.read_bytes()
    client.pages[MONDAY] = [[daily_bar(MONDAY, close=80000)]]
    with pytest.raises(TossDataConflict, match="Conflicting stored/provider bars"):
        loader.collect([SYMBOL], MONDAY, MONDAY, force_refresh=True)
    assert path.read_bytes() == parquet_bytes
    assert metadata_file.read_bytes() == metadata_bytes


def test_daily_metadata_write_failure_rolls_back_parquet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from backtest_lab.market_data.toss import loader as loader_module

    client = DailyClient()
    loader = make_loader(tmp_path, client)
    loader.collect([SYMBOL], MONDAY, MONDAY)
    path = tmp_path / "toss" / "krx" / "1d" / SYMBOL / "2025-01.parquet"
    metadata_file = metadata_path(loader.config, SYMBOL, "2025-01")
    parquet_bytes = path.read_bytes()
    metadata_bytes = metadata_file.read_bytes()
    real_atomic_json = loader_module._atomic_json

    def fail_metadata(path: Path, payload: dict[str, object]) -> None:
        if path == metadata_file:
            raise OSError("synthetic metadata commit failure")
        real_atomic_json(path, payload)

    monkeypatch.setattr(loader_module, "_atomic_json", fail_metadata)
    with pytest.raises(OSError, match="synthetic metadata commit failure"):
        loader.collect([SYMBOL], MONDAY, TUESDAY)
    assert path.read_bytes() == parquet_bytes
    assert metadata_file.read_bytes() == metadata_bytes
    assert not list(path.parent.glob(".*.tmp"))
    assert not list(path.parent.glob(".*.restore"))
    assert not list(path.parent.glob(".*.probe"))


def test_daily_stale_parquet_hash_forces_day_revalidation(tmp_path: Path) -> None:
    client = DailyClient()
    loader = make_loader(tmp_path, client)
    loader.collect([SYMBOL], MONDAY, MONDAY)
    path = tmp_path / "toss" / "krx" / "1d" / SYMBOL / "2025-01.parquet"
    frame = pd.read_parquet(path)
    frame.loc[0, "close"] = 1.0
    frame.loc[0, "low"] = 1.0
    frame.to_parquet(path, index=False)
    client.calls.clear()
    with pytest.raises(TossDataConflict, match="Conflicting stored/provider bars"):
        loader.collect([SYMBOL], MONDAY, MONDAY)


def test_legacy_1m_import_positional_contract_is_unchanged() -> None:
    bar = IntradayBar(SYMBOL, pd.Timestamp("2025-01-06 15:30", tz="Asia/Seoul"), 99, 103, 98, 100, 1000)
    assert isinstance(bar, PriceBar)
    assert bar.interval == "1m"
    assert bar.session == "2025-01-06"
    assert bar.source == SOURCE
    assert bar.price_basis == "unadjusted"


def test_legacy_daily_frame_without_currency_or_session_is_accepted(tmp_path: Path) -> None:
    path = tmp_path / "toss" / "krx" / "1d" / SYMBOL / "2025-01.parquet"
    path.parent.mkdir(parents=True)
    frame = pd.DataFrame([{
        "timestamp": pd.Timestamp(MONDAY, tz="Asia/Seoul"),
        "symbol": SYMBOL,
        "open": 70000.0,
        "high": 71000.0,
        "low": 69000.0,
        "close": 70500.0,
        "volume": 10_000_000.0,
        "source": SOURCE,
        "adjusted": False,
    }])
    frame.to_parquet(path, index=False)
    loaded = read_bars(tmp_path, SYMBOL, MONDAY, MONDAY, interval="1d")
    assert loaded["session"].tolist() == [MONDAY.isoformat()]
    assert loaded["currency"].tolist() == ["KRW"]
    assert loaded["adjusted"].tolist() == ["unadjusted"]


def test_daily_rejects_ambiguous_price_basis(tmp_path: Path) -> None:
    path = tmp_path / "toss" / "krx" / "1d" / SYMBOL / "2025-01.parquet"
    path.parent.mkdir(parents=True)
    frame = pd.DataFrame([{
        "timestamp": pd.Timestamp(MONDAY, tz="Asia/Seoul"),
        "symbol": SYMBOL,
        "open": 70000.0,
        "high": 71000.0,
        "low": 69000.0,
        "close": 70500.0,
        "volume": 10_000_000.0,
        "currency": "KRW",
        "source": SOURCE,
        "adjusted": "unknown",
        "session": MONDAY.isoformat(),
    }])
    frame.to_parquet(path, index=False)
    with pytest.raises(TossDataConflict, match="price basis"):
        read_bars(tmp_path, SYMBOL, MONDAY, MONDAY, interval="1d")


def test_neutral_price_schema_rejects_non_kst_and_ambiguous_session() -> None:
    with pytest.raises(ValueError, match="explicit UTC offset"):
        PriceBar(SYMBOL, pd.Timestamp("2025-01-06"), 1, 2, 0.5, 1.5, 10, interval="1d")
    with pytest.raises(ValueError, match="session"):
        PriceBar(
            SYMBOL, pd.Timestamp(MONDAY, tz="Asia/Seoul"), 1, 2, 0.5, 1.5, 10,
            interval="1d", session=TUESDAY.isoformat(),
        )


def test_daily_real_sample_from_p0_is_bounded_and_deterministic() -> None:
    evidence_path = Path("C:/Users/comus/.agentdock/tmp/p0-03-toss-poc/additional.json")
    if not evidence_path.exists():
        pytest.skip("Approved local P0 Toss price evidence is not mounted")
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    sample = next(item for item in evidence if item["symbol"] == "070300" and "bars" in item)
    assert sample["interval"] == "1d"
    assert sample["adjusted"] is False
    assert sample["next_before"] == "2026-11-16 00:00:00+09:00"
    assert len(sample["bars"]) == 15
    bars = tuple(
        PriceBar(
            sample["symbol"], pd.Timestamp(bar["timestamp"]), bar["open"], bar["high"], bar["low"], bar["close"], bar["volume"],
            interval="1d", session=pd.Timestamp(bar["timestamp"]).date().isoformat(), source=SOURCE, price_basis="unadjusted",
        )
        for bar in sample["bars"]
    )
    frame = pd.DataFrame([asdict(bar) for bar in bars])
    assert frame["timestamp"].is_monotonic_decreasing
    assert frame["timestamp"].dt.strftime("%H:%M").eq("00:00").all()
    assert frame["session"].nunique() == len(frame)
    assert frame["source"].eq(SOURCE).all()
    assert frame["price_basis"].eq("unadjusted").all()
