from __future__ import annotations

import pandas as pd

from backtest_lab.market_data.toss.loader import SOURCE, TossLoaderConfig
from backtest_lab.market_data.toss.reader import TossParquetReader, read_toss_bars
from backtest_lab.market_data.toss.models import IntradayBar


def write_synthetic(root, symbol: str, day: str, minutes: tuple[int, ...]) -> None:
    from backtest_lab.market_data.toss.loader import _bars_frame

    bars = [IntradayBar(symbol, pd.Timestamp(f"{day} 15:{minute:02d}", tz="Asia/Seoul"), 99, 103, 98, 100 + minute, 1000 + minute) for minute in minutes]
    frame = _bars_frame(bars)
    path = root / "toss" / "krx" / "1m" / symbol / f"{day[:7]}.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_parquet(path, index=False)


def append_synthetic(root, symbol: str, day: str, minutes: tuple[int, ...]) -> None:
    path = root / "toss" / "krx" / "1m" / symbol / f"{day[:7]}.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    frame = pd.read_parquet(path) if path.exists() else pd.DataFrame()
    extra = pd.DataFrame([
        {
            "timestamp": pd.Timestamp(f"{day} 15:{minute:02d}", tz="Asia/Seoul"),
            "symbol": symbol,
            "open": 99.0,
            "high": 103.0,
            "low": 98.0,
            "close": float(100 + minute),
            "volume": float(1000 + minute),
            "currency": "KRW",
            "source": SOURCE,
            "adjusted": False,
        }
        for minute in minutes
    ])
    pd.concat([frame, extra], ignore_index=True).to_parquet(path, index=False)


def test_reader_returns_normalized_bars_for_requested_symbols_and_range(tmp_path) -> None:
    write_synthetic(tmp_path, "069500", "2025-01-06", (1, 2, 3))
    append_synthetic(tmp_path, "069500", "2025-01-07", (1, 2))
    write_synthetic(tmp_path, "114800", "2025-01-06", (1,))
    bars = list(TossParquetReader(tmp_path).read_bars(["069500", "114800"], "2025-01-06", "2025-01-06"))
    assert len(bars) == 4
    assert {bar.symbol for bar in bars} == {"069500", "114800"}
    assert all(isinstance(bar, IntradayBar) for bar in bars)
    assert all(bar.timestamp.utcoffset().total_seconds() == 9 * 3600 for bar in bars)
    assert [(bar.open, bar.close, bar.volume) for bar in bars if bar.symbol == "069500"] == [(99, 101, 1001), (99, 102, 1002), (99, 103, 1003)]


def test_normalized_reader_frame_uses_existing_long_form_contract(tmp_path) -> None:
    write_synthetic(tmp_path, "069500", "2025-01-06", (1, 2))
    frame = read_toss_bars(tmp_path, ["069500"], "2025-01-06", "2025-01-06")
    assert list(frame.columns) == ["symbol", "timestamp", "open", "high", "low", "close", "volume", "interval", "session", "source", "currency", "price_basis"]
    assert frame["interval"].tolist() == ["1m", "1m"]
    assert frame["session"].tolist() == ["2025-01-06", "2025-01-06"]
    assert frame["source"].tolist() == ["toss_openapi", "toss_openapi"]
    assert frame["currency"].tolist() == ["KRW", "KRW"]
    assert frame["price_basis"].tolist() == ["unadjusted", "unadjusted"]
    assert len(frame) == 2
    assert frame["timestamp"].dt.strftime("%H:%M").tolist() == ["15:01", "15:02"]
    assert frame["volume"].tolist() == [1001, 1002]


def test_empty_iterable_yields_no_bars_without_touching_disk(tmp_path) -> None:
    assert list(TossParquetReader(tmp_path).read_bars([], "2025-01-06", "2025-01-06")) == []
    assert read_toss_bars(tmp_path, [], "2025-01-06", "2025-01-06").empty
