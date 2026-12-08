from __future__ import annotations

from datetime import date, datetime, timezone

import pandas as pd
import pytest

from backtest_lab.market_data.toss.client import CandlePage, TossClient, TossClientConfig, TossCredentials
from backtest_lab.market_data.toss.loader import TossIncrementalLoader, TossLoaderConfig, load_metadata, read_bars
from backtest_lab.market_data.toss.models import PriceBar
from backtest_lab.market_data.toss.reader import read_toss_bars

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

    def __init__(self, candles: list[dict[str, object]]) -> None:
        self.candles = candles

    def json(self) -> dict[str, object]:
        return {"result": {"candles": self.candles}}


def test_daily_client_normalizes_midnight_kst_and_validates_alignment() -> None:
    class TokenResponse:
        status_code = 200
        headers: dict[str, str] = {}

        def json(self) -> dict[str, object]:
            return {"access_token": "synthetic-token", "expires_in": 3600}

    def transport(method: str, url: str, **kwargs: object) -> object:
        return TokenResponse() if url.endswith("/oauth2/token") else Response([raw_candle(MONDAY)])

    client = TossClient(
        TossCredentials("synthetic", "synthetic"),
        TossClientConfig(),
        transport=transport,
    )
    bars = client.candles(SYMBOL, before=pd.Timestamp(MONDAY, tz="Asia/Seoul"), interval="1d").candles
    assert bars[0].timestamp == pd.Timestamp(MONDAY, tz="Asia/Seoul")
    assert (bars[0].open, bars[0].close, bars[0].volume) == (70000, 70500, 10000000)

    bad = raw_candle(MONDAY)
    bad["timestamp"] = f"{MONDAY.isoformat()}T15:30:00+09:00"
    with pytest.raises(ValueError, match="midnight-aligned"):
        TossClient.normalize_candle(bad, SYMBOL, interval="1d")


class DailyClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []
        self.requests_count = 0
        self.token_requests_count = 0
        self.retry_count = 0
        self.rate_limit_observations: list[dict[str, object]] = []

    def candles(self, symbol: str, *, before: str, count: int, interval: str, adjusted: bool) -> CandlePage:
        assert (interval, adjusted) == ("1d", False)
        day = pd.Timestamp(before).date()
        self.calls.append((symbol, day.isoformat(), interval))
        self.requests_count += 1
        return CandlePage((PriceBar(symbol, pd.Timestamp(day, tz="Asia/Seoul"), 70000, 71000, 69000, 70500, 10000000, interval="1d", session=day.isoformat(), source="toss_openapi", price_basis="unadjusted"),), None, None, None, None)

    def krx_calendar(self, day: date) -> dict[str, object]:
        return {
            "today": {
                "date": day.isoformat(),
                "integrated": {
                    "regularMarket": {
                        "startTime": f"{day.isoformat()}T09:00:00+09:00",
                        "endTime": f"{day.isoformat()}T15:30:00+09:00",
                    }
                },
            }
        }


def daily_loader(tmp_path, client: DailyClient) -> TossIncrementalLoader:
    return TossIncrementalLoader(
        client,  # type: ignore[arg-type]
        TossLoaderConfig(tmp_path, interval="1d"),
        now=lambda: datetime(2025, 1, 8, tzinfo=timezone.utc),
    )


def test_daily_collection_is_incremental_independent_and_hash_verified(tmp_path) -> None:
    minute_sentinel = tmp_path / "toss" / "krx" / "1m" / SYMBOL / "2025-01.parquet"
    minute_sentinel.parent.mkdir(parents=True)
    minute_sentinel.write_bytes(b"existing-1m-cache-must-not-change")
    client = DailyClient()
    loader = daily_loader(tmp_path, client)
    report = loader.collect([SYMBOL], MONDAY, TUESDAY)
    assert report.errors == []
    assert client.calls == [(SYMBOL, MONDAY.isoformat(), "1d"), (SYMBOL, TUESDAY.isoformat(), "1d")]
    metadata_file = tmp_path / "toss" / "krx" / "1d" / SYMBOL / "2025-01.metadata.json"
    parquet_file = metadata_file.with_name("2025-01.parquet")
    assert metadata_file.is_file() and parquet_file.is_file()
    metadata = load_metadata(loader.config, SYMBOL, "2025-01")
    assert metadata["timestamp_semantics"] == "session_date"
    assert metadata["complete_dates"] == [MONDAY.isoformat(), TUESDAY.isoformat()]
    assert metadata["parquet"]["sha256"] == __import__("hashlib").sha256(parquet_file.read_bytes()).hexdigest()
    assert not (tmp_path / "toss" / "krx" / "1m" / SYMBOL / "2025-01.metadata.json").exists()
    assert minute_sentinel.read_bytes() == b"existing-1m-cache-must-not-change"

    parquet_bytes = parquet_file.read_bytes()
    metadata_bytes = metadata_file.read_bytes()
    rerun = loader.collect([SYMBOL], MONDAY, TUESDAY)
    assert rerun.errors == [] and len(client.calls) == 2
    assert parquet_file.read_bytes() == parquet_bytes
    assert metadata_file.read_bytes() == metadata_bytes

    extended = loader.collect([SYMBOL], MONDAY, date(2025, 1, 8))
    assert extended.errors == []
    assert client.calls[-1] == (SYMBOL, "2025-01-08", "1d")
    frame = read_bars(tmp_path, SYMBOL, MONDAY, date(2025, 1, 8), interval="1d")
    assert len(frame) == 3
    assert list(read_toss_bars(tmp_path, [SYMBOL], MONDAY.isoformat(), date(2025, 1, 8).isoformat(), interval="1d").columns) == [
        "symbol", "timestamp", "open", "high", "low", "close", "volume", "interval", "session", "source", "currency", "price_basis"
    ]
