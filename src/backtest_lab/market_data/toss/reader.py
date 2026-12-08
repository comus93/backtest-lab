"""Provider-neutral reader boundary over immutable TOSS raw Parquet."""

from __future__ import annotations

from pathlib import Path
from typing import Iterable

import pandas as pd

from backtest_lab.market_data.toss.loader import read_bars
from backtest_lab.market_data.toss.models import IntradayBar, PriceBar


class TossParquetReader:
    """Read immutable TOSS Parquet through legacy and interval-neutral ports."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def read_bars(self, symbols: Iterable[str], start: str, end: str, *, interval: str = "1m") -> Iterable[PriceBar]:
        if interval == "1d":
            yield from self.read_prices(symbols, start, end, interval="1d")
            return
        for symbol in symbols:
            frame = read_bars(self.root, symbol, start, end)
            for row in frame.itertuples(index=False):
                yield IntradayBar(
                    symbol=row.symbol,
                    timestamp=pd.Timestamp(row.timestamp),
                    open=float(row.open),
                    high=float(row.high),
                    low=float(row.low),
                    close=float(row.close),
                    volume=float(row.volume),
                )

    def read_prices(self, symbols: Iterable[str], start: str, end: str, *, interval: str = "1d") -> Iterable[PriceBar]:
        """Yield neutral bars with interval, session, source and price basis."""
        if interval not in {"1m", "1d"}:
            raise ValueError("interval must be 1m or 1d")
        for symbol in symbols:
            frame = read_bars(self.root, symbol, start, end, interval=interval)
            for row in frame.itertuples(index=False):
                yield PriceBar(
                    symbol=row.symbol,
                    timestamp=pd.Timestamp(row.timestamp),
                    open=float(row.open),
                    high=float(row.high),
                    low=float(row.low),
                    close=float(row.close),
                    volume=float(row.volume),
                    interval=interval,
                    session=getattr(row, "session", None),
                    source=row.source,
                    currency=row.currency,
                    price_basis=("unadjusted" if not row.adjusted else "adjusted") if interval == "1d" and isinstance(row.adjusted, bool) else row.adjusted,
                )


def read_toss_bars(root: str | Path, symbols: Iterable[str], start: str, end: str, *, interval: str = "1m") -> pd.DataFrame:
    """Return normalized long-form bars, defaulting to the historical 1m port."""
    if interval not in {"1m", "1d"}:
        raise ValueError("interval must be 1m or 1d")
    frames = [read_bars(root, symbol, start, end, interval=interval) for symbol in symbols]
    columns = ["symbol", "timestamp", "open", "high", "low", "close", "volume", "interval", "session", "source", "currency", "price_basis"]
    if not frames:
        return pd.DataFrame(columns=columns)
    normalized = []
    for frame in frames:
        frame = frame.copy()
        frame["interval"] = interval
        frame["session"] = frame["session"] if "session" in frame else frame["timestamp"].map(lambda value: pd.Timestamp(value).date().isoformat())
        frame["price_basis"] = frame["adjusted"].map(lambda value: ("unadjusted" if not value else "adjusted") if isinstance(value, bool) else value)
        normalized.append(frame.loc[:, columns])
    return pd.concat(normalized, ignore_index=True)
