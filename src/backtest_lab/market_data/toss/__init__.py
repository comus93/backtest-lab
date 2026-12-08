"""TOSS market-data ingestion and provider-neutral Parquet reads."""

from backtest_lab.market_data.toss.client import (
    TossClient,
    TossClientConfig,
    TossClientError,
    TossCredentials,
    credentials_from_windows_user_env,
)
from backtest_lab.market_data.toss.models import IntradayBar, IntradayDataError, PriceBar
from backtest_lab.market_data.toss.reader import TossParquetReader, read_toss_bars

def __getattr__(name: str):
    if name in {"TossIncrementalLoader", "TossLoaderConfig", "TossLoaderReport"}:
        from backtest_lab.market_data.toss import loader

        return getattr(loader, name)
    raise AttributeError(name)


__all__ = [
    "IntradayBar",
    "IntradayDataError",
    "PriceBar",
    "TossClient",
    "TossClientConfig",
    "TossClientError",
    "TossCredentials",
    "TossIncrementalLoader",
    "TossLoaderConfig",
    "TossLoaderReport",
    "TossParquetReader",
    "credentials_from_windows_user_env",
    "read_toss_bars",
]
