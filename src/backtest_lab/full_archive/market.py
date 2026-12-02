"""Read-only Market input snapshots for FULL Runs.

Two sources are supported and deliberately kept separate:

* ``stock.db`` (MCSVR): ``global_price`` + ``global_ticker`` are read through
  one explicit read-only transaction.  The ticker mapping is supplied by the
  caller; nothing is inferred from a symbol name.
* A frozen Run snapshot: the immutable ``source_snapshot/*.csv`` files declared
  by a legacy Run manifest.  The original timestamp, OHLC, volume and action
  columns are preserved, ``Close`` is used as the Runtime input, and no
  ``AdjClose`` column is fabricated when the source does not provide one.

Both paths produce the same :class:`MarketSnapshot`; its deterministic
``input_hash`` covers the selected range, basis, calendar and every normalized
price row.
"""

from __future__ import annotations

import csv
import datetime as _dt
import hashlib
import json
import math
import os
import sqlite3
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

DEFAULT_STOCK_DB = Path(
    os.environ.get("BACKTEST_LAB_STOCK_DB", r"D:\WORKSPACE\DB\stock.db")
)
HASH_SCHEMA = "backtest-lab-market-snapshot-v1"

_STOCK_COLUMNS = ("Date", "Open", "High", "Low", "Close", "AdjClose", "Volume")
_FROZEN_REQUIRED = ("timestamp", "Open", "High", "Low", "Close")
_FROZEN_KNOWN = {
    "timestamp",
    "Open",
    "High",
    "Low",
    "Close",
    "AdjClose",
    "Adj Close",
    "Volume",
    "Dividends",
    "Stock Splits",
    "Capital Gains",
}
_DATE_FORMAT = "%Y-%m-%d"
_GEOMETRY_TOLERANCE = 16 * sys.float_info.epsilon


class MarketError(Exception):
    """Base class for Market input failures."""


class MarketMappingError(MarketError):
    """The explicit ticker/market mapping is missing or conflicting."""


class MarketCoverageError(MarketError):
    """The requested range is not covered by the source."""


class MarketValidationError(MarketError):
    """The source contains NULL, duplicate, non-finite or invalid prices."""


class MarketBasisError(MarketError):
    """The requested price basis is inconsistent or would mix bases."""


# ---------------------------------------------------------------------------
# Value records


@dataclass(frozen=True)
class PriceBasis:
    """Declared close/OHLC basis for one complete multi-asset snapshot.

    ``close_basis`` and ``ohlc_basis`` must agree: a snapshot never combines a
    raw close with adjusted OHLC (or the reverse).  ``adjustment`` records how
    adjusted OHLC was obtained, so the source values and used values stay
    distinguishable.
    """

    close_basis: str
    ohlc_basis: str
    adjustment: str
    label: str

    def __post_init__(self) -> None:
        if self.close_basis not in {"raw", "adjusted"}:
            raise MarketBasisError("close_basis must be 'raw' or 'adjusted'")
        if self.ohlc_basis not in {"raw", "adjusted"}:
            raise MarketBasisError("ohlc_basis must be 'raw' or 'adjusted'")
        if self.close_basis != self.ohlc_basis:
            raise MarketBasisError(
                "close and OHLC bases must match; mixing bases is not allowed"
            )
        if self.adjustment not in {"none", "adj_close_ratio", "source_adjusted"}:
            raise MarketBasisError(
                "adjustment must be 'none', 'adj_close_ratio' or 'source_adjusted'"
            )
        if not self.label or not isinstance(self.label, str):
            raise MarketBasisError("price basis label is required")
        if self.close_basis == "raw" and self.adjustment != "none":
            raise MarketBasisError("raw prices must use adjustment='none'")
        if self.close_basis == "adjusted" and self.adjustment == "none":
            raise MarketBasisError(
                "adjusted prices must declare how the adjustment was obtained"
            )

    @classmethod
    def raw(cls) -> "PriceBasis":
        return cls("raw", "raw", "none", "raw_ohlc")

    @classmethod
    def adjusted_ratio(cls) -> "PriceBasis":
        return cls(
            "adjusted",
            "adjusted",
            "adj_close_ratio",
            "adj_close_ratio_adjusted_ohlc",
        )

    @classmethod
    def source_adjusted(cls, label: str = "source_adjusted_ohlc") -> "PriceBasis":
        return cls("adjusted", "adjusted", "source_adjusted", label)

    def as_dict(self) -> dict[str, str]:
        return {
            "close_basis": self.close_basis,
            "ohlc_basis": self.ohlc_basis,
            "adjustment": self.adjustment,
            "label": self.label,
        }


RAW_PRICE_BASIS = PriceBasis.raw()
ADJUSTED_RATIO_PRICE_BASIS = PriceBasis.adjusted_ratio()
FROZEN_PRICE_BASIS = PriceBasis.source_adjusted("yahoo_auto_adjusted_ohlc")


@dataclass(frozen=True)
class AssetMapping:
    """Explicit Market identity for one asset.

    ``ticker`` is the exact ``global_price.ticker``/``global_ticker.Symbol``.
    ``asset_key`` is the stable Run/Catalog identity (for example ``US:SPY``).
    """

    asset_key: str
    symbol: str
    ticker: str
    market: str
    currency: str
    exchange: str | None = None
    calendar: str | None = None

    def __post_init__(self) -> None:
        for name in ("asset_key", "symbol", "ticker", "market", "currency"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise MarketMappingError(f"AssetMapping.{name} is required")
            if "\x00" in value:
                raise MarketMappingError(f"AssetMapping.{name} contains NUL")
        if self.exchange is not None and not self.exchange.strip():
            raise MarketMappingError("AssetMapping.exchange must not be blank")


@dataclass(frozen=True)
class PriceBar:
    timestamp: str
    open: float | None
    high: float | None
    low: float | None
    close: float
    adj_close: float | None
    volume: float | None
    dividends: float | None = None
    stock_splits: float | None = None
    capital_gains: float | None = None
    extras_json: str | None = None

    def as_input_row(self, asset_id: str) -> dict[str, Any]:
        return {
            "asset_id": asset_id,
            "timestamp": self.timestamp,
            "close": self.close,
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "volume": self.volume,
            "adj_close": self.adj_close,
            "dividends": self.dividends,
            "stock_splits": self.stock_splits,
            "capital_gains": self.capital_gains,
            "extras_json": self.extras_json,
        }


@dataclass(frozen=True)
class PriceSeries:
    asset_key: str
    symbol: str
    market: str
    currency: str
    source: str
    source_symbol: str
    price_basis: str
    calendar: str | None
    rows: tuple[PriceBar, ...]

    @property
    def coverage_start(self) -> str | None:
        return self.rows[0].timestamp if self.rows else None

    @property
    def coverage_end(self) -> str | None:
        return self.rows[-1].timestamp if self.rows else None

    def asset_record(self, asset_id: str) -> dict[str, Any]:
        return {
            "asset_id": asset_id,
            "asset_key": self.asset_key,
            "symbol": self.symbol,
            "market": self.market,
            "currency": self.currency,
            "source": self.source,
            "source_symbol": self.source_symbol,
            "price_basis": self.price_basis,
            "calendar": self.calendar,
        }


@dataclass(frozen=True)
class SourceFileRecord:
    source_id: str
    locator: str
    role: str
    sha256: str | None
    bytes: int | None
    rows: int | None
    details_json: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "locator": self.locator,
            "role": self.role,
            "sha256": self.sha256,
            "bytes": self.bytes,
            "rows": self.rows,
            "details_json": self.details_json,
        }


@dataclass(frozen=True)
class MarketSnapshot:
    source: str
    locator: str
    price_basis: PriceBasis
    calendar: str | None
    start_date: str
    end_date: str
    series: tuple[PriceSeries, ...]
    input_hash: str
    manifest_hash: str | None = None
    source_files: tuple[SourceFileRecord, ...] = ()

    @property
    def asset_keys(self) -> tuple[str, ...]:
        return tuple(series.asset_key for series in self.series)

    def _ordered_series(self) -> tuple[PriceSeries, ...]:
        return tuple(sorted(self.series, key=lambda series: series.asset_key))

    def _asset_ids(self, asset_ids: Mapping[str, str] | None) -> dict[str, str]:
        ordered = self._ordered_series()
        keys = [series.asset_key for series in ordered]
        if asset_ids is None:
            result = {key: key for key in keys}
        else:
            missing = sorted(set(keys) - set(asset_ids))
            extra = sorted(set(asset_ids) - set(keys))
            if missing or extra:
                raise MarketMappingError(
                    f"asset_id mapping mismatch; missing={missing}, unexpected={extra}"
                )
            result = {key: str(asset_ids[key]) for key in keys}
        if any(not value or "\x00" in value for value in result.values()):
            raise MarketMappingError("asset_id values must be non-empty")
        if len(set(result.values())) != len(result):
            raise MarketMappingError("asset_id values must be unique")
        return result

    def asset_records(
        self, asset_ids: Mapping[str, str] | None = None
    ) -> list[dict[str, Any]]:
        ids = self._asset_ids(asset_ids)
        return [
            series.asset_record(ids[series.asset_key])
            for series in self._ordered_series()
        ]

    def iter_input_price_rows(
        self, asset_ids: Mapping[str, str] | None = None
    ) -> Iterable[dict[str, Any]]:
        ids = self._asset_ids(asset_ids)
        for series in self._ordered_series():
            asset_id = ids[series.asset_key]
            for bar in series.rows:
                yield bar.as_input_row(asset_id)

    def source_file_records(self) -> list[dict[str, Any]]:
        records = []
        for record in self.source_files:
            row = record.as_dict()
            if not row["details_json"]:
                row["details_json"] = "{}"
            records.append(row)
        return records

    def as_writer_inputs(
        self, asset_ids: Mapping[str, str] | None = None
    ) -> dict[str, list[dict[str, Any]]]:
        """Return plain dict rows for ``RunWriter.initialize``.

        Rows are in deterministic ``asset_key`` order.  The writer allocates
        Run-local ``asset_pk`` values sequentially in that order and maps each
        logical ``asset_id`` to its integer key; ``input_prices`` therefore
        carry ``asset_id``, not a pre-assigned integer.
        """

        return {
            "assets": self.asset_records(asset_ids),
            "input_prices": list(self.iter_input_price_rows(asset_ids)),
            "source_files": self.source_file_records(),
        }


# ---------------------------------------------------------------------------
# Shared validation / hashing


def _parse_date(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise MarketValidationError(f"{field_name} is missing")
    text = value.strip()
    try:
        parsed = _dt.datetime.strptime(text, _DATE_FORMAT)
    except ValueError as exc:
        raise MarketValidationError(
            f"{field_name} must be a YYYY-MM-DD date: {text[:40]!r}"
        ) from exc
    if parsed.date().isoformat() != text:
        raise MarketValidationError(
            f"{field_name} must use canonical YYYY-MM-DD form: {text[:40]!r}"
        )
    return parsed.date().isoformat()


def _finite(value: Any, field_name: str, *, positive: bool = False) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MarketValidationError(f"{field_name} must be numeric")
    number = float(value)
    if not math.isfinite(number):
        raise MarketValidationError(f"{field_name} must be finite")
    if positive and number <= 0:
        raise MarketValidationError(f"{field_name} must be positive")
    return number


def _optional_finite(value: Any, field_name: str, *, positive: bool = False) -> float | None:
    if value is None:
        return None
    return _finite(value, field_name, positive=positive)


def _check_geometry(
    timestamp: str,
    open_value: float,
    high: float,
    low: float,
    close: float,
    *,
    context: str,
) -> None:
    high_bound = max(open_value, close, low)
    low_bound = min(open_value, close, high)
    if high < high_bound and not math.isclose(
        high, high_bound, rel_tol=_GEOMETRY_TOLERANCE, abs_tol=0.0
    ):
        raise MarketValidationError(
            f"{context}: invalid OHLC geometry at {timestamp} (High < OHLC max)"
        )
    if low > low_bound and not math.isclose(
        low, low_bound, rel_tol=_GEOMETRY_TOLERANCE, abs_tol=0.0
    ):
        raise MarketValidationError(
            f"{context}: invalid OHLC geometry at {timestamp} (Low > OHLC min)"
        )


def _check_bars(series: PriceSeries, *, context: str) -> None:
    if not series.rows:
        raise MarketCoverageError(f"{context}: no price rows")
    seen: set[str] = set()
    previous: str | None = None
    for bar in series.rows:
        if bar.timestamp in seen:
            raise MarketValidationError(
                f"{context}: duplicate timestamp {bar.timestamp}"
            )
        seen.add(bar.timestamp)
        if previous is not None and bar.timestamp <= previous:
            raise MarketValidationError(
                f"{context}: timestamps are not strictly ascending at {bar.timestamp}"
            )
        previous = bar.timestamp
        if bar.close is None or bar.open is None or bar.high is None or bar.low is None:
            raise MarketValidationError(
                f"{context}: NULL OHLC/close at {bar.timestamp}"
            )
        for name, value in (
            ("Open", bar.open),
            ("High", bar.high),
            ("Low", bar.low),
            ("Close", bar.close),
        ):
            if not math.isfinite(value) or value <= 0:
                raise MarketValidationError(
                    f"{context}: {name} must be finite and positive at {bar.timestamp}"
                )
        if bar.volume is not None:
            if not math.isfinite(bar.volume) or bar.volume < 0:
                raise MarketValidationError(
                    f"{context}: Volume must be finite and non-negative at {bar.timestamp}"
                )
        for name, value in (
            ("AdjClose", bar.adj_close),
            ("Dividends", bar.dividends),
            ("Stock Splits", bar.stock_splits),
            ("Capital Gains", bar.capital_gains),
        ):
            if value is not None and not math.isfinite(value):
                raise MarketValidationError(
                    f"{context}: {name} must be finite at {bar.timestamp}"
                )
        if bar.adj_close is not None and bar.adj_close <= 0:
            raise MarketValidationError(
                f"{context}: AdjClose must be positive at {bar.timestamp}"
            )
        _check_geometry(
            bar.timestamp,
            bar.open,
            bar.high,
            bar.low,
            bar.close,
            context=context,
        )


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def compute_snapshot_hash(
    series: Sequence[PriceSeries],
    *,
    source: str,
    price_basis: PriceBasis,
    calendar: str | None,
    start_date: str,
    end_date: str,
) -> str:
    """Deterministic hash of the normalized, selected input series."""

    digest = hashlib.sha256()
    header = {
        "schema": HASH_SCHEMA,
        "source": source,
        "price_basis": price_basis.as_dict(),
        "calendar": calendar,
        "start_date": start_date,
        "end_date": end_date,
    }
    digest.update(_canonical_json(header).encode("ascii") + b"\n")
    for item in sorted(series, key=lambda value: value.asset_key):
        metadata = {
            "asset_key": item.asset_key,
            "symbol": item.symbol,
            "market": item.market,
            "currency": item.currency,
            "source": item.source,
            "source_symbol": item.source_symbol,
            "price_basis": item.price_basis,
            "calendar": item.calendar,
        }
        digest.update(_canonical_json(metadata).encode("ascii") + b"\n")
        for bar in item.rows:
            digest.update(
                _canonical_json(
                    [
                        bar.timestamp,
                        bar.open,
                        bar.high,
                        bar.low,
                        bar.close,
                        bar.adj_close,
                        bar.volume,
                        bar.dividends,
                        bar.stock_splits,
                        bar.capital_gains,
                        bar.extras_json,
                    ]
                ).encode("ascii")
                + b"\n"
            )
    return digest.hexdigest()


def _validate_mappings(
    mappings: Sequence[AssetMapping],
) -> list[AssetMapping]:
    if not mappings:
        raise MarketMappingError("at least one explicit AssetMapping is required")
    seen_keys: set[str] = set()
    seen_tickers: dict[str, str] = {}
    result: list[AssetMapping] = []
    for mapping in mappings:
        if not isinstance(mapping, AssetMapping):
            raise MarketMappingError("mappings must contain AssetMapping values")
        if mapping.asset_key in seen_keys:
            raise MarketMappingError(
                f"duplicate asset_key mapping: {mapping.asset_key!r}"
            )
        seen_keys.add(mapping.asset_key)
        previous = seen_tickers.get(mapping.ticker)
        if previous is not None and previous != mapping.asset_key:
            raise MarketMappingError(
                f"ticker {mapping.ticker!r} is mapped to both {previous!r} and "
                f"{mapping.asset_key!r}"
            )
        seen_tickers[mapping.ticker] = mapping.asset_key
        result.append(mapping)
    return sorted(result, key=lambda item: item.asset_key)


def _validate_common_calendar(
    series: Sequence[PriceSeries],
    *,
    expected_calendar: Sequence[str] | None,
    require_common_calendar: bool,
) -> str | None:
    calendars = [tuple(bar.timestamp for bar in item.rows) for item in series]
    common = all(calendar == calendars[0] for calendar in calendars[1:])
    if require_common_calendar and not common:
        raise MarketValidationError(
            "asset calendars differ; a common multi-asset calendar is required"
        )
    if expected_calendar is not None:
        expected = tuple(expected_calendar)
        for item, calendar in zip(series, calendars):
            if calendar != expected:
                raise MarketValidationError(
                    f"{item.asset_key}: calendar does not match the expected calendar"
                )
    labels = {item.calendar for item in series}
    if len(labels) > 1:
        raise MarketValidationError(
            "asset calendar labels differ; declare one consistent calendar"
        )
    return next(iter(labels)) if labels else None


# ---------------------------------------------------------------------------
# stock.db read path


def install_statement_timeout(
    connection: sqlite3.Connection, timeout_seconds: float
) -> None:
    """Abort one runaway statement after ``timeout_seconds`` of wall time.

    The trace callback resets the deadline when a new statement starts, so
    Python work between statements never consumes the budget.  The hook is
    opt-in: callers that do not request a timeout keep the historical reader
    behavior unchanged.
    """

    limit = max(0.001, float(timeout_seconds))
    deadline = [time.monotonic() + limit]

    def _reset(_statement: str | None = None) -> None:
        deadline[0] = time.monotonic() + limit

    def _expired() -> int:
        return 1 if time.monotonic() >= deadline[0] else 0

    connection.set_trace_callback(_reset)
    connection.set_progress_handler(_expired, 10_000)


def connect_readonly(
    db_path: str | Path, *, timeout_seconds: float | None = None
) -> sqlite3.Connection:
    """Open ``stock.db`` through a read-only URI with ``query_only`` set.

    ``timeout_seconds`` opts into a statement-level wall-clock timeout and the
    matching busy timeout; omitting it preserves the historical 5s lock wait
    with no statement timeout.
    """

    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(f"Market database does not exist: {path}")
    uri = path.resolve().as_uri() + "?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True, isolation_level=None)
    except sqlite3.Error as exc:
        raise MarketError(f"cannot open Market database read-only: {exc}") from exc
    connection.execute("PRAGMA query_only=ON")
    if timeout_seconds is None:
        connection.execute("PRAGMA busy_timeout=5000")
    else:
        connection.execute(f"PRAGMA busy_timeout={int(timeout_seconds * 1000)}")
        install_statement_timeout(connection, timeout_seconds)
    return connection


def _mapping_check(
    connection: sqlite3.Connection, mapping: AssetMapping
) -> None:
    rows = connection.execute(
        "SELECT Symbol,country,Exchange,Name FROM global_ticker WHERE Symbol=?",
        (mapping.ticker,),
    ).fetchall()
    if not rows:
        raise MarketMappingError(
            f"ticker {mapping.ticker!r} is absent from global_ticker"
        )
    countries = {
        str(row[1]).strip().upper()
        for row in rows
        if row[1] is not None and str(row[1]).strip()
    }
    exchanges = {
        str(row[2]).strip()
        for row in rows
        if row[2] is not None and str(row[2]).strip()
    }
    if not countries:
        raise MarketMappingError(
            f"ticker {mapping.ticker!r} has no country in global_ticker"
        )
    if len(countries) != 1:
        raise MarketMappingError(
            f"ticker {mapping.ticker!r} has conflicting countries in global_ticker: "
            f"{sorted(countries)}"
        )
    country = next(iter(countries))
    if mapping.market.strip().upper() != country:
        raise MarketMappingError(
            f"ticker {mapping.ticker!r} market mismatch: mapping={mapping.market!r}, "
            f"global_ticker country={country!r}"
        )
    if len(exchanges) > 1:
        raise MarketMappingError(
            f"ticker {mapping.ticker!r} has conflicting exchanges in global_ticker: "
            f"{sorted(exchanges)}"
        )
    if mapping.exchange is not None:
        if not exchanges or mapping.exchange.casefold() not in {
            value.casefold() for value in exchanges
        }:
            raise MarketMappingError(
                f"ticker {mapping.ticker!r} exchange mismatch: mapping="
                f"{mapping.exchange!r}, global_ticker={sorted(exchanges)}"
            )


def _read_stock_series(
    connection: sqlite3.Connection,
    mapping: AssetMapping,
    *,
    start_date: str,
    end_date: str,
    basis: PriceBasis,
) -> PriceSeries:
    _mapping_check(connection, mapping)
    rows = connection.execute(
        "SELECT Date,Open,High,Low,Close,AdjClose,Volume FROM global_price "
        "WHERE ticker=? AND Date BETWEEN ? AND ? ORDER BY Date",
        (mapping.ticker, start_date, end_date),
    ).fetchall()
    if not rows:
        raise MarketCoverageError(
            f"{mapping.ticker}: no global_price rows for {start_date}..{end_date}"
        )
    actual_start = str(rows[0][0])
    actual_end = str(rows[-1][0])
    if actual_start > start_date or actual_end < end_date:
        raise MarketCoverageError(
            f"{mapping.ticker}: coverage {actual_start}..{actual_end} does not "
            f"cover {start_date}..{end_date}"
        )

    bars: list[PriceBar] = []
    seen_dates: set[str] = set()
    null_ohlc = 0
    null_adj = 0
    for row in rows:
        timestamp = _parse_date(row[0], f"{mapping.ticker}.Date")
        if timestamp in seen_dates:
            raise MarketValidationError(
                f"{mapping.ticker}: duplicate global_price Date {timestamp}"
            )
        seen_dates.add(timestamp)
        raw_open = _finite(row[1], f"{mapping.ticker}.Open")
        raw_high = _finite(row[2], f"{mapping.ticker}.High")
        raw_low = _finite(row[3], f"{mapping.ticker}.Low")
        raw_close = _finite(row[4], f"{mapping.ticker}.Close")
        adj_close = _finite(row[5], f"{mapping.ticker}.AdjClose")
        volume = _finite(row[6], f"{mapping.ticker}.Volume")
        if None in (raw_open, raw_high, raw_low, raw_close):
            null_ohlc += 1
            continue
        if basis.close_basis == "adjusted" and adj_close is None:
            null_adj += 1
            continue
        if volume is not None and volume < 0:
            raise MarketValidationError(
                f"{mapping.ticker}: negative Volume at {timestamp}"
            )

        if basis.close_basis == "raw":
            open_value, high, low, close = raw_open, raw_high, raw_low, raw_close
            extras_json = None
        else:
            assert adj_close is not None
            if raw_close <= 0:
                raise MarketValidationError(
                    f"{mapping.ticker}: non-positive raw Close at {timestamp}"
                )
            ratio = adj_close / raw_close
            if not math.isfinite(ratio) or ratio <= 0:
                raise MarketValidationError(
                    f"{mapping.ticker}: invalid AdjClose/Close ratio at {timestamp}"
                )
            open_value = raw_open * ratio
            high = raw_high * ratio
            low = raw_low * ratio
            close = adj_close
            extras_json = _canonical_json(
                {
                    "raw_open": raw_open,
                    "raw_high": raw_high,
                    "raw_low": raw_low,
                    "raw_close": raw_close,
                }
            )

        bars.append(
            PriceBar(
                timestamp=timestamp,
                open=open_value,
                high=high,
                low=low,
                close=close,
                adj_close=adj_close,
                volume=volume,
                extras_json=extras_json,
            )
        )
    if null_ohlc:
        raise MarketValidationError(
            f"{mapping.ticker}: {null_ohlc} rows contain NULL Open/High/Low/Close"
        )
    if null_adj:
        raise MarketValidationError(
            f"{mapping.ticker}: {null_adj} rows contain NULL AdjClose required by "
            f"basis {basis.label}"
        )
    series = PriceSeries(
        asset_key=mapping.asset_key,
        symbol=mapping.symbol,
        market=mapping.market,
        currency=mapping.currency,
        source="stock.db",
        source_symbol=mapping.ticker,
        price_basis=basis.label,
        calendar=mapping.calendar,
        rows=tuple(bars),
    )
    _check_bars(series, context=f"{mapping.ticker} global_price")
    return series


def read_market(
    db_path: str | Path,
    mappings: Sequence[AssetMapping],
    *,
    start_date: str,
    end_date: str,
    price_basis: PriceBasis = RAW_PRICE_BASIS,
    expected_calendar: Sequence[str] | None = None,
    require_common_calendar: bool = False,
    start_dates: Mapping[str, str] | None = None,
    timeout_seconds: float | None = None,
) -> MarketSnapshot:
    """Read explicit tickers from ``stock.db`` in one read transaction.

    ``start_dates`` optionally maps a ticker to its own first session (for
    assets that list later than the shared window start); every series is
    still read inside the same ``BEGIN``/``COMMIT`` snapshot.
    ``timeout_seconds`` applies a statement-level timeout to every query of
    the snapshot read (opt-in; omitted keeps the historical behavior).
    """

    if not isinstance(price_basis, PriceBasis):
        raise MarketBasisError("price_basis must be a PriceBasis")
    if price_basis.adjustment == "source_adjusted":
        raise MarketBasisError(
            "stock.db exposes raw OHLC/Close plus AdjClose; use the raw or "
            "adj_close_ratio basis instead of source_adjusted"
        )
    start = _parse_date(start_date, "start_date")
    end = _parse_date(end_date, "end_date")
    if end < start:
        raise MarketValidationError("end_date precedes start_date")
    ordered = _validate_mappings(mappings)
    per_ticker_start: dict[str, str] = {}
    if start_dates is not None:
        if not isinstance(start_dates, Mapping):
            raise MarketValidationError("start_dates must be a mapping")
        known = {mapping.ticker for mapping in ordered}
        unknown = sorted(set(start_dates) - known)
        if unknown:
            raise MarketValidationError(
                f"start_dates names unknown tickers: {unknown}"
            )
        for ticker, value in start_dates.items():
            per_ticker_start[str(ticker)] = _parse_date(
                value, f"start_dates[{ticker!r}]"
            )
    effective_start = {
        mapping.ticker: per_ticker_start.get(mapping.ticker, start)
        for mapping in ordered
    }
    for ticker, value in effective_start.items():
        if value > end:
            raise MarketValidationError(
                f"start_dates[{ticker!r}]={value} is after end_date {end}"
            )
    connection = connect_readonly(db_path, timeout_seconds=timeout_seconds)
    try:
        connection.execute("BEGIN")
        readings = [
            _read_stock_series(
                connection,
                mapping,
                start_date=effective_start[mapping.ticker],
                end_date=end,
                basis=price_basis,
            )
            for mapping in ordered
        ]
        rows_total = sum(len(item.rows) for item in readings)
        details = _canonical_json(
            {
                "tables": ["global_price", "global_ticker"],
                "tickers": [mapping.ticker for mapping in ordered],
                "rows": rows_total,
                "read_transaction": True,
                "read_only": True,
            }
        )
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()

    calendar = _validate_common_calendar(
        readings,
        expected_calendar=expected_calendar,
        require_common_calendar=require_common_calendar,
    )
    snapshot_start = min(effective_start.values())
    input_hash = compute_snapshot_hash(
        readings,
        source="stock.db",
        price_basis=price_basis,
        calendar=calendar,
        start_date=snapshot_start,
        end_date=end,
    )
    path = Path(db_path)
    source_files = (
        SourceFileRecord(
            source_id="stock.db",
            locator=path.resolve().as_posix(),
            role="market",
            sha256=None,
            bytes=path.stat().st_size if path.is_file() else None,
            rows=sum(len(item.rows) for item in readings),
            details_json=details,
        ),
    )
    return MarketSnapshot(
        source="stock.db",
        locator=path.resolve().as_posix(),
        price_basis=price_basis,
        calendar=calendar,
        start_date=snapshot_start,
        end_date=end,
        series=tuple(readings),
        input_hash=input_hash,
        manifest_hash=None,
        source_files=source_files,
    )


# ---------------------------------------------------------------------------
# Frozen Run snapshot path


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _load_manifest(path: Path) -> dict[str, Any]:
    if path.is_dir():
        path = path / "manifest.json"
    if not path.is_file():
        raise MarketValidationError(f"frozen snapshot manifest is missing: {path}")
    if path.stat().st_size > 50_000_000:
        raise MarketValidationError("frozen snapshot manifest is unexpectedly large")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MarketValidationError("frozen snapshot manifest is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise MarketValidationError("frozen snapshot manifest must be an object")
    return payload


def _manifest_inputs(manifest: Mapping[str, Any]) -> list[dict[str, Any]]:
    inputs = manifest.get("inputs")
    if isinstance(inputs, list):
        return [dict(item) for item in inputs if isinstance(item, Mapping)]
    if isinstance(inputs, Mapping):
        files = inputs.get("files")
        if isinstance(files, list):
            return [dict(item) for item in files if isinstance(item, Mapping)]
    raise MarketValidationError("frozen manifest has no per-symbol inputs")


def _snapshot_directory(
    manifest: Mapping[str, Any],
    *,
    manifest_path: Path,
    override: str | Path | None,
) -> Path:
    if override is not None:
        directory = Path(override)
        if not directory.is_absolute():
            directory = Path.cwd() / directory
        if not directory.is_dir():
            raise MarketValidationError(
                f"frozen snapshot directory is missing: {directory}"
            )
        return directory
    snapshot = manifest.get("source_snapshot")
    raw = snapshot.get("snapshot_directory") if isinstance(snapshot, Mapping) else None
    candidates: list[Path] = []
    if isinstance(raw, str) and raw.strip():
        candidate = Path(raw)
        candidates.append(candidate if candidate.is_absolute() else Path.cwd() / candidate)
    candidates.append(manifest_path.parent / "source_snapshot")
    if manifest_path.parent.name == "research":
        candidates.append(manifest_path.parent.parent / "source_snapshot")
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    raise MarketValidationError(
        f"frozen snapshot directory not found for {manifest_path}"
    )


def _snapshot_file_entry(
    manifest: Mapping[str, Any],
    *,
    symbol: str,
    input_entry: Mapping[str, Any],
    snapshot_dir: Path,
) -> tuple[Path, Mapping[str, Any] | None]:
    source_path = input_entry.get("source_path")
    source_name = Path(str(source_path)).name if isinstance(source_path, str) else None
    snapshot = manifest.get("source_snapshot")
    entries = snapshot.get("files") if isinstance(snapshot, Mapping) else None
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            names = {
                Path(str(value)).name
                for value in (entry.get("path"), entry.get("archived_path"))
                if isinstance(value, str) and value.strip()
            }
            if (source_name and source_name in names) or f"{symbol}.csv" in names:
                return snapshot_dir / f"{symbol}.csv", entry
    for candidate in (
        snapshot_dir / f"{symbol}.csv",
        snapshot_dir / source_name if source_name else snapshot_dir / f"{symbol}.csv",
    ):
        if candidate.is_file():
            return candidate, None
    raise MarketValidationError(
        f"frozen snapshot CSV for {symbol!r} is missing under {snapshot_dir}"
    )


def _csv_float(value: Any, field_name: str, *, positive: bool = False) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        number = float(text)
    except ValueError as exc:
        raise MarketValidationError(
            f"{field_name} is not numeric: {text[:40]!r}"
        ) from exc
    if not math.isfinite(number):
        raise MarketValidationError(f"{field_name} is not finite")
    if positive and number <= 0:
        raise MarketValidationError(f"{field_name} must be positive")
    return number


def _read_frozen_csv(
    path: Path,
    mapping: AssetMapping,
    *,
    basis: PriceBasis,
    calendar: str | None,
) -> tuple[PriceSeries, int]:
    try:
        with path.open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            if not reader.fieldnames:
                raise MarketValidationError(f"{path.name} has no header")
            fieldnames = list(reader.fieldnames)
            missing = [name for name in _FROZEN_REQUIRED if name not in fieldnames]
            if missing:
                raise MarketValidationError(
                    f"{path.name} is missing required columns: {missing}"
                )
            bars: list[PriceBar] = []
            for line_number, row in enumerate(reader, start=2):
                timestamp = _parse_date(
                    row.get("timestamp"), f"{path.name}:{line_number}.timestamp"
                )
                open_value = _csv_float(
                    row.get("Open"), f"{path.name}:{line_number}.Open", positive=True
                )
                high = _csv_float(
                    row.get("High"), f"{path.name}:{line_number}.High", positive=True
                )
                low = _csv_float(
                    row.get("Low"), f"{path.name}:{line_number}.Low", positive=True
                )
                close = _csv_float(
                    row.get("Close"), f"{path.name}:{line_number}.Close", positive=True
                )
                if None in (open_value, high, low, close):
                    raise MarketValidationError(
                        f"{path.name}:{line_number}: NULL OHLC/Close"
                    )
                adj_column = "AdjClose" if "AdjClose" in fieldnames else "Adj Close"
                adj_close = (
                    _csv_float(
                        row.get(adj_column),
                        f"{path.name}:{line_number}.{adj_column}",
                        positive=True,
                    )
                    if adj_column in fieldnames
                    else None
                )
                volume = _csv_float(
                    row.get("Volume"), f"{path.name}:{line_number}.Volume"
                )
                if volume is not None and volume < 0:
                    raise MarketValidationError(
                        f"{path.name}:{line_number}: negative Volume"
                    )
                dividends = _csv_float(
                    row.get("Dividends"), f"{path.name}:{line_number}.Dividends"
                )
                stock_splits = _csv_float(
                    row.get("Stock Splits"), f"{path.name}:{line_number}.Stock Splits"
                )
                capital_gains = _csv_float(
                    row.get("Capital Gains"), f"{path.name}:{line_number}.Capital Gains"
                )
                extras = {
                    name: row.get(name)
                    for name in fieldnames
                    if name not in _FROZEN_KNOWN
                }
                extras_json = _canonical_json(extras) if extras else None
                bars.append(
                    PriceBar(
                        timestamp=timestamp,
                        open=open_value,
                        high=high,
                        low=low,
                        close=close,
                        adj_close=adj_close,
                        volume=volume,
                        dividends=dividends,
                        stock_splits=stock_splits,
                        capital_gains=capital_gains,
                        extras_json=extras_json,
                    )
                )
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise MarketValidationError(f"cannot read frozen snapshot {path}: {exc}") from exc
    series = PriceSeries(
        asset_key=mapping.asset_key,
        symbol=mapping.symbol,
        market=mapping.market,
        currency=mapping.currency,
        source="frozen_snapshot",
        source_symbol=mapping.ticker,
        price_basis=basis.label,
        calendar=calendar,
        rows=tuple(bars),
    )
    _check_bars(series, context=path.name)
    return series, len(fieldnames)


def _mapping_for_frozen(
    *,
    symbol: str,
    asset_mappings: Mapping[str, AssetMapping] | None,
    market: str | None,
    currency: str | None,
    calendar: str | None,
    input_entry: Mapping[str, Any],
) -> AssetMapping:
    if asset_mappings is not None:
        mapping = asset_mappings.get(symbol)
        if mapping is None:
            raise MarketMappingError(
                f"frozen manifest symbol {symbol!r} has no explicit AssetMapping"
            )
        if not isinstance(mapping, AssetMapping):
            raise MarketMappingError("asset_mappings values must be AssetMapping")
        if mapping.symbol != symbol:
            raise MarketMappingError(
                f"AssetMapping.symbol {mapping.symbol!r} disagrees with manifest "
                f"symbol {symbol!r}"
            )
        return mapping
    if not market or not currency:
        raise MarketMappingError(
            "explicit market and currency are required for frozen snapshot symbols "
            "without asset_mappings"
        )
    ticker = input_entry.get("source_symbol") or input_entry.get("ticker") or symbol
    if not isinstance(ticker, str) or not ticker.strip():
        ticker = symbol
    return AssetMapping(
        asset_key=f"{market}:{symbol}",
        symbol=symbol,
        ticker=ticker,
        market=market,
        currency=currency,
        calendar=calendar,
    )


def load_frozen_snapshot(
    manifest_path: str | Path,
    *,
    asset_mappings: Mapping[str, AssetMapping] | None = None,
    market: str | None = None,
    currency: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    calendar: str | None = None,
    price_basis: PriceBasis = FROZEN_PRICE_BASIS,
    snapshot_dir: str | Path | None = None,
    verify_hashes: bool = True,
    require_common_calendar: bool = True,
    expected_calendar: Sequence[str] | None = None,
) -> MarketSnapshot:
    """Load a frozen legacy Run snapshot without any Market database access."""

    if not isinstance(price_basis, PriceBasis):
        raise MarketBasisError("price_basis must be a PriceBasis")
    if price_basis.adjustment != "source_adjusted":
        raise MarketBasisError(
            "frozen CSVs contain one provided close/OHLC basis; use "
            "PriceBasis.source_adjusted()"
        )
    manifest_file = Path(manifest_path)
    if manifest_file.is_dir():
        manifest_file = manifest_file / "manifest.json"
    manifest = _load_manifest(manifest_file)
    manifest_hash = _sha256_file(manifest_file)

    snapshot = manifest.get("source_snapshot")
    if isinstance(snapshot, Mapping):
        byte_for_byte = snapshot.get("byte_for_byte")
        if byte_for_byte is not None and byte_for_byte is not True:
            raise MarketValidationError(
                "frozen source_snapshot is not declared byte-for-byte"
            )
    directory = _snapshot_directory(
        manifest, manifest_path=manifest_file, override=snapshot_dir
    )
    inputs = _manifest_inputs(manifest)
    if not inputs:
        raise MarketValidationError("frozen manifest contains no inputs")

    symbols: list[str] = []
    for item in inputs:
        symbol = item.get("symbol") or item.get("asset")
        if not isinstance(symbol, str) or not symbol.strip():
            raise MarketValidationError("frozen manifest input has no symbol")
        if symbol in symbols:
            raise MarketValidationError(
                f"frozen manifest has duplicate input symbol {symbol!r}"
            )
        symbols.append(symbol)
    if asset_mappings is not None:
        extra = sorted(set(asset_mappings) - set(symbols))
        if extra:
            raise MarketMappingError(
                f"asset_mappings contain symbols absent from the manifest: {extra}"
            )

    readings: list[PriceSeries] = []
    source_files: list[SourceFileRecord] = [
        SourceFileRecord(
            source_id="manifest.json",
            locator=manifest_file.resolve().as_posix(),
            role="manifest",
            sha256=manifest_hash,
            bytes=manifest_file.stat().st_size,
            rows=None,
            details_json=_canonical_json(
                {"schema_version": manifest.get("schema_version")}
            ),
        )
    ]
    full_start: str | None = None
    full_end: str | None = None
    used_mappings: list[AssetMapping] = []
    seen_snapshot_paths: set[Path] = set()
    for item in inputs:
        symbol = str(item.get("symbol") or item.get("asset"))
        csv_path, snapshot_entry = _snapshot_file_entry(
            manifest,
            symbol=symbol,
            input_entry=item,
            snapshot_dir=directory,
        )
        if not csv_path.is_file():
            raise MarketValidationError(f"frozen snapshot CSV is missing: {csv_path}")
        actual_bytes = csv_path.stat().st_size
        actual_sha = _sha256_file(csv_path) if verify_hashes else None
        declared_bytes = item.get("bytes")
        if (
            declared_bytes is not None
            and int(declared_bytes) != actual_bytes
            and verify_hashes
        ):
            raise MarketValidationError(
                f"{csv_path.name}: byte count mismatch; manifest={declared_bytes}, "
                f"actual={actual_bytes}"
            )
        declared_sha = item.get("sha256")
        if (
            verify_hashes
            and isinstance(declared_sha, str)
            and declared_sha.strip().lower() != actual_sha
        ):
            raise MarketValidationError(f"{csv_path.name}: SHA-256 mismatch")
        if snapshot_entry is not None and verify_hashes:
            entry_bytes = snapshot_entry.get("bytes")
            entry_sha = snapshot_entry.get("sha256")
            if entry_bytes is not None and int(entry_bytes) != actual_bytes:
                raise MarketValidationError(
                    f"{csv_path.name}: source_snapshot byte count mismatch"
                )
            if (
                isinstance(entry_sha, str)
                and entry_sha.strip().lower() != actual_sha
            ):
                raise MarketValidationError(
                    f"{csv_path.name}: source_snapshot SHA-256 mismatch"
                )
        mapping = _mapping_for_frozen(
            symbol=symbol,
            asset_mappings=asset_mappings,
            market=market,
            currency=currency,
            calendar=calendar,
            input_entry=item,
        )
        used_mappings.append(mapping)
        series, column_count = _read_frozen_csv(
            csv_path,
            mapping,
            basis=price_basis,
            calendar=calendar or mapping.calendar,
        )
        declared_rows = item.get("rows")
        if declared_rows is not None and int(declared_rows) != len(series.rows):
            raise MarketValidationError(
                f"{csv_path.name}: row count mismatch; manifest={declared_rows}, "
                f"actual={len(series.rows)}"
            )
        declared_start = item.get("coverage_start")
        declared_end = item.get("coverage_end")
        if declared_start is not None:
            declared_start = _parse_date(
                declared_start, f"{symbol}.coverage_start"
            )
            if series.coverage_start != declared_start:
                raise MarketValidationError(
                    f"{csv_path.name}: coverage start {series.coverage_start} != "
                    f"manifest {declared_start}"
                )
        if declared_end is not None:
            declared_end = _parse_date(declared_end, f"{symbol}.coverage_end")
            if series.coverage_end != declared_end:
                raise MarketValidationError(
                    f"{csv_path.name}: coverage end {series.coverage_end} != "
                    f"manifest {declared_end}"
                )
        if series.coverage_start is None or series.coverage_end is None:
            raise MarketCoverageError(f"{csv_path.name}: empty snapshot")
        full_start = (
            series.coverage_start
            if full_start is None
            else min(full_start, series.coverage_start)
        )
        full_end = (
            series.coverage_end
            if full_end is None
            else max(full_end, series.coverage_end)
        )
        readings.append(series)
        seen_snapshot_paths.add(csv_path.resolve())
        source_files.append(
            SourceFileRecord(
                source_id=f"snapshot/{csv_path.name}",
                locator=csv_path.resolve().as_posix(),
                role="input_prices",
                sha256=actual_sha,
                bytes=actual_bytes,
                rows=len(series.rows),
                details_json=_canonical_json(
                    {
                        "symbol": symbol,
                        "asset_key": mapping.asset_key,
                        "columns": column_count,
                    }
                ),
            )
        )

    snapshot_meta = manifest.get("source_snapshot")
    snapshot_entries = (
        snapshot_meta.get("files") if isinstance(snapshot_meta, Mapping) else None
    )
    if isinstance(snapshot_entries, list):
        for entry in snapshot_entries:
            if not isinstance(entry, Mapping):
                continue
            names = [
                Path(str(value)).name
                for value in (entry.get("path"), entry.get("archived_path"))
                if isinstance(value, str) and value.strip()
            ]
            candidate = next(
                (directory / name for name in names if (directory / name).is_file()),
                None,
            )
            if candidate is None or candidate.resolve() in seen_snapshot_paths:
                continue
            if candidate.suffix.lower() == ".csv":
                continue
            actual_bytes = candidate.stat().st_size
            actual_sha = _sha256_file(candidate) if verify_hashes else None
            declared_sha = entry.get("sha256")
            if (
                verify_hashes
                and isinstance(declared_sha, str)
                and declared_sha.strip().lower() != actual_sha
            ):
                raise MarketValidationError(
                    f"{candidate.name}: source_snapshot SHA-256 mismatch"
                )
            source_files.append(
                SourceFileRecord(
                    source_id=f"snapshot/{candidate.name}",
                    locator=candidate.resolve().as_posix(),
                    role="provenance",
                    sha256=actual_sha,
                    bytes=actual_bytes,
                    rows=None,
                    details_json="{}",
                )
            )

    assert full_start is not None and full_end is not None
    start = _parse_date(start_date, "start_date") if start_date else full_start
    end = _parse_date(end_date, "end_date") if end_date else full_end
    if end < start:
        raise MarketValidationError("end_date precedes start_date")
    if start < full_start or end > full_end:
        raise MarketCoverageError(
            f"frozen snapshot coverage {full_start}..{full_end} does not cover "
            f"{start}..{end}"
        )
    for index, series in enumerate(readings):
        selected = tuple(
            bar for bar in series.rows if start <= bar.timestamp <= end
        )
        if not selected:
            raise MarketCoverageError(
                f"{series.asset_key}: no rows in requested range {start}..{end}"
            )
        readings[index] = replace(series, rows=selected)

    _validate_mappings(used_mappings)
    if len({series.asset_key for series in readings}) != len(readings):
        raise MarketMappingError("frozen snapshot has duplicate asset keys")
    ordered = tuple(sorted(readings, key=lambda series: series.asset_key))
    _validate_common_calendar(
        ordered,
        expected_calendar=expected_calendar,
        require_common_calendar=require_common_calendar,
    )
    labels = {item.calendar for item in ordered}
    resolved_calendar = next(iter(labels)) if len(labels) == 1 else None
    input_hash = compute_snapshot_hash(
        ordered,
        source="frozen_snapshot",
        price_basis=price_basis,
        calendar=resolved_calendar,
        start_date=start,
        end_date=end,
    )
    return MarketSnapshot(
        source="frozen_snapshot",
        locator=manifest_file.resolve().as_posix(),
        price_basis=price_basis,
        calendar=resolved_calendar,
        start_date=start,
        end_date=end,
        series=tuple(ordered),
        input_hash=input_hash,
        manifest_hash=manifest_hash,
        source_files=tuple(source_files),
    )
