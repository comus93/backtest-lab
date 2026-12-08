"""Provider-neutral OHLCV records used by TOSS price adapters.

The historical ``IntradayBar`` name is retained so existing 1m imports remain
source-compatible; the model itself is interval-agnostic.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

import numpy as np
import pandas as pd


class IntradayDataError(ValueError):
    """Raised when provider data cannot safely satisfy the price contract."""


@dataclass(frozen=True)
class PriceBar:
    """Provider-neutral OHLCV with explicit session and provenance.

    ``timestamp`` is a bar-end instant for ``1m`` and a midnight session-date
    label for ``1d``. ``session`` identifies that candle's trading session.
    ``price_basis`` is the provider's requested adjustment basis, not a claim
    that its adjustment methodology has been independently verified.
    """

    symbol: str
    timestamp: pd.Timestamp
    open: float
    high: float
    low: float
    close: float
    volume: float
    interval: str = "1m"
    session: str | None = None
    source: str = "toss_openapi"
    currency: str = "KRW"
    price_basis: str | bool = "unadjusted"

    def __post_init__(self) -> None:
        timestamp = pd.Timestamp(self.timestamp)
        if timestamp.tzinfo is None:
            raise IntradayDataError("timestamp must include an explicit UTC offset")
        if timestamp.utcoffset() != timedelta(hours=9):
            raise IntradayDataError("timestamp must use the KST +09:00 offset")
        if self.interval not in {"1m", "1d"}:
            raise IntradayDataError("interval must be 1m or 1d")
        if self.interval == "1m" and (
            timestamp.second or timestamp.microsecond or timestamp.nanosecond
        ):
            raise IntradayDataError("1m timestamp must be minute-aligned")
        if self.interval == "1d" and (
            timestamp.hour or timestamp.minute or timestamp.second
            or timestamp.microsecond or timestamp.nanosecond
        ):
            raise IntradayDataError("1d timestamp must be midnight-aligned")
        session = self.session or (
            timestamp.date().isoformat() if self.interval == "1d"
            else (timestamp - pd.Timedelta(days=1) if timestamp.time() < pd.Timestamp("09:00").time() else timestamp.date()).isoformat()
        )
        if pd.Timestamp(session).date() > timestamp.date():
            raise IntradayDataError("session must not follow the bar timestamp")
        if not self.symbol or not self.source or not self.currency:
            raise IntradayDataError("symbol, source and currency are required")
        object.__setattr__(self, "timestamp", timestamp)
        object.__setattr__(self, "session", session)
        values = np.asarray(
            [self.open, self.high, self.low, self.close, self.volume], dtype=float
        )
        if not np.isfinite(values).all():
            raise IntradayDataError("OHLCV values must be finite")
        if (values[:4] <= 0).any():
            raise IntradayDataError("OHLC prices must be positive")
        if self.volume < 0:
            raise IntradayDataError("volume must be non-negative")
        if not (
            self.low <= min(self.open, self.close)
            and max(self.open, self.close) <= self.high
        ):
            raise IntradayDataError("invalid OHLC geometry")


@dataclass(frozen=True, kw_only=True)
class IntradayBar(PriceBar):
    """Legacy 1m name retained for existing imports and positional callers."""

    interval: str = "1m"
    source: str = "toss_openapi"
    currency: str = "KRW"
    price_basis: str | bool = "unadjusted"

    def __post_init__(self) -> None:
        if self.interval != "1m":
            raise IntradayDataError("IntradayBar retains the legacy 1m contract")
        if self.source != "toss_openapi" or self.currency != "KRW":
            raise IntradayDataError("IntradayBar retains the legacy TOSS provenance")
        if self.price_basis not in (False, True, "unadjusted", "adjusted"):
            raise IntradayDataError("IntradayBar retains the legacy TOSS provenance")
        super().__post_init__()
