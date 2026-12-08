"""Incremental TOSS 1m/1d collection with daily gates and atomic monthly Parquet."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from backtest_lab.market_data.toss.client import BAR_COLUMNS, KST, TossClient, TossClientError
from backtest_lab.market_data.toss.models import PriceBar, IntradayDataError

SCHEMA_VERSION = 1
SOURCE = "toss_openapi"
ADJUSTED = False
DAY_STATUSES = {"complete", "partial", "failed_request", "source_unavailable", "holiday", "suspected_suspension"}


class TossDataConflict(RuntimeError):
    """Raised when provider and stored bars disagree; existing files are preserved."""


@dataclass(frozen=True)
class TossLoaderConfig:
    root: Path
    interval: str = "1m"
    request_count: int = 200
    include_holidays: bool = False
    require_full_regular_session: bool = True

    def __post_init__(self) -> None:
        if self.interval not in {"1m", "1d"}:
            raise ValueError("interval must be 1m or 1d")
        if not 1 <= self.request_count <= 200:
            raise ValueError("request_count must be between 1 and 200")

    @property
    def base_dir(self) -> Path:
        return self.root / "toss" / "krx" / self.interval


@dataclass
class TossLoaderReport:
    symbols: list[str]
    start: date
    end: date
    interval: str
    root: str
    requests_count: int
    token_requests_count: int
    retry_count: int
    elapsed_seconds: float
    rate_limit_observations: list[dict[str, Any]]
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    symbols_report: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "source": SOURCE,
            "interval": self.interval,
            "adjusted": ADJUSTED if self.interval == "1m" else "unadjusted",
            "root": self.root,
            "requested": {"symbols": self.symbols, "start": self.start.isoformat(), "end": self.end.isoformat()},
            "requests_count": self.requests_count,
            "token_requests_count": self.token_requests_count,
            "retry_count": self.retry_count,
            "elapsed_seconds": self.elapsed_seconds,
            "observed_request_rate_per_second": (self.requests_count + self.token_requests_count) / self.elapsed_seconds if self.elapsed_seconds > 0 else 0.0,
            "rate_limit_observations": self.rate_limit_observations,
            "artifacts": self.artifacts,
            "conflicts": self.conflicts,
            "errors": self.errors,
            "symbols": self.symbols_report,
        }


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True, default=str)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _read_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _symbol_dir(config: TossLoaderConfig, symbol: str) -> Path:
    if not symbol or symbol in {".", ".."} or any(character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-" for character in symbol):
        raise ValueError("symbol contains unsupported characters")
    return config.base_dir / symbol


def metadata_path(config: TossLoaderConfig, symbol: str, month: str | None = None) -> Path:
    base = _symbol_dir(config, symbol)
    return base / "metadata.json" if month is None else base / f"{month}.metadata.json"


def parquet_path(config: TossLoaderConfig, symbol: str, month: str) -> Path:
    if len(month) != 7 or month[4] != "-":
        raise ValueError("month must use YYYY-MM")
    pd.Timestamp(f"{month}-01")
    return _symbol_dir(config, symbol) / f"{month}.parquet"


def _empty_metadata(symbol: str, month: str, interval: str = "1m") -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    return {
        "schema_version": SCHEMA_VERSION,
        "symbol": symbol,
        "source": SOURCE,
        "interval": interval,
        "adjusted": ADJUSTED if interval == "1m" else "unadjusted",
        "timestamp_semantics": "bar_end" if interval == "1m" else "session_date",
        "timezone": "Asia/Seoul",
        "month": month,
        "created_at_utc": now,
        "updated_at_utc": now,
        "parquet": None,
        "days": {},
        "complete_dates": [],
        "partial_dates": [],
        "missing_dates": [],
        "failed_dates": [],
        "holiday_dates": [],
        "suspected_suspension_dates": [],
        "source_unavailable_dates": [],
        "errors": [],
    }


def load_metadata(config: TossLoaderConfig, symbol: str, month: str) -> dict[str, Any]:
    path = metadata_path(config, symbol, month)
    legacy_path = metadata_path(config, symbol)
    if not path.exists() and legacy_path.exists():
        legacy = _read_json(legacy_path)
        if legacy.get("month") == month:
            path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_json(path, legacy)
    if not path.exists():
        return _empty_metadata(symbol, month, config.interval)
    metadata = _read_json(path)
    if metadata.get("schema_version") != SCHEMA_VERSION or metadata.get("symbol") != symbol or metadata.get("month") != month or metadata.get("interval", "1m") != config.interval:
        raise TossDataConflict(f"Metadata identity mismatch for {symbol}/{month}")
    if metadata.get("source") != SOURCE or metadata.get("timezone", "Asia/Seoul") != "Asia/Seoul":
        raise TossDataConflict(f"Metadata provenance mismatch for {symbol}/{month}")
    if config.interval == "1d" and metadata.get("adjusted") not in {False, True, "unadjusted", "adjusted"}:
        raise TossDataConflict(f"Metadata price basis mismatch for {symbol}/{month}")
    if metadata.get("timestamp_semantics") not in {None, "bar_end" if config.interval == "1m" else "session_date"}:
        raise TossDataConflict(f"Metadata timestamp semantics mismatch for {symbol}/{month}")
    if metadata.get("timezone") not in {None, "Asia/Seoul"}:
        raise TossDataConflict(f"Metadata timezone mismatch for {symbol}/{month}")
    for key in ("complete_dates", "partial_dates", "missing_dates", "failed_dates", "holiday_dates", "suspected_suspension_dates", "source_unavailable_dates", "errors"):
        metadata.setdefault(key, [])
    return metadata


def _refresh_daily_lists(metadata: dict[str, Any]) -> None:
    statuses = metadata["days"]
    metadata["complete_dates"] = sorted(day for day, item in statuses.items() if item["status"] == "complete")
    metadata["partial_dates"] = sorted(day for day, item in statuses.items() if item["status"] == "partial")
    metadata["failed_dates"] = sorted(day for day, item in statuses.items() if item["status"] == "failed_request")
    metadata["holiday_dates"] = sorted(day for day, item in statuses.items() if item["status"] == "holiday")
    metadata["suspected_suspension_dates"] = sorted(day for day, item in statuses.items() if item["status"] == "suspected_suspension")
    metadata["source_unavailable_dates"] = sorted(day for day, item in statuses.items() if item["status"] == "source_unavailable")
    metadata["missing_dates"] = sorted(
        day for day in metadata["expected_session_dates"] if day not in statuses or statuses[day]["status"] == "partial"
    )


def _calendar_business_dates(calendar: Mapping[str, Any], requested: date) -> date | None:
    candidates = ("today", "previousBusinessDay", "nextBusinessDay")
    for key in candidates:
        item = calendar.get(key) or {}
        if pd.Timestamp(item.get("date")).date() == requested:
            return requested if item.get("integrated") else None
    return None


def regular_session_minutes(start_time: str, end_time: str) -> set[tuple[int, int]]:
    start = pd.Timestamp(start_time)
    end = pd.Timestamp(end_time)
    if start.tzinfo is None or end.tzinfo is None or start.utcoffset() != timedelta(hours=9):
        raise IntradayDataError("Calendar session times must use KST")
    return {(value.hour, value.minute) for value in pd.date_range(start + pd.Timedelta(minutes=1), end, freq="min")}


def _day_status(
    bars: list[PriceBar],
    expected_minutes: set[tuple[int, int]],
    *,
    request_failed: bool = False,
    source_unavailable: bool = False,
) -> str:
    if request_failed:
        return "failed_request"
    if source_unavailable:
        return "source_unavailable"
    if not bars:
        return "suspected_suspension"
    if len(bars) == 1 and bars[0].timestamp.hour == 0 and bars[0].timestamp.minute == 0:
        return "complete"
    actual_minutes = {(bar.timestamp.hour, bar.timestamp.minute) for bar in bars}
    return "complete" if actual_minutes == expected_minutes else "partial"


def _bars_frame(bars: Iterable[PriceBar]) -> pd.DataFrame:
    records = []
    interval = None
    for bar in bars:
        interval = bar.interval
        record = {
            "timestamp": bar.timestamp,
            "symbol": bar.symbol,
            "open": bar.open,
            "high": bar.high,
            "low": bar.low,
            "close": bar.close,
            "volume": bar.volume,
            "currency": bar.currency,
            "source": bar.source,
            "adjusted": bar.price_basis if bar.interval == "1d" else False,
        }
        if interval == "1d":
            record["session"] = bar.session
        records.append(record)
    return pd.DataFrame(records, columns=BAR_COLUMNS + (["session"] if interval == "1d" else []))


def _validate_frame(frame: pd.DataFrame, symbol: str, interval: str = "1m") -> pd.DataFrame:
    if interval not in {"1m", "1d"}:
        raise ValueError("interval must be 1m or 1d")
    legacy_columns = [column for column in BAR_COLUMNS if column != "currency"]
    valid_columns = (BAR_COLUMNS, legacy_columns) if interval == "1m" else (BAR_COLUMNS + ["session"], legacy_columns + ["session"], BAR_COLUMNS, legacy_columns)
    if list(frame.columns) not in valid_columns:
        raise TossDataConflict(f"Unexpected raw schema for {symbol}")
    if frame.empty:
        return frame
    if interval == "1d" and list(frame.columns) in (legacy_columns, BAR_COLUMNS):
        if "currency" not in frame:
            frame = frame.assign(currency="KRW")
        if "session" not in frame:
            frame = frame.assign(session=frame["timestamp"].map(lambda value: pd.Timestamp(value).date().isoformat()))
    if interval == "1d":
        frame["adjusted"] = frame["adjusted"].map(lambda value: ("unadjusted" if not value else "adjusted") if isinstance(value, bool) else value)
    timestamps = pd.to_datetime(frame["timestamp"], errors="raise")
    offsets = timestamps.map(lambda value: value.utcoffset())
    if not offsets.eq(timedelta(hours=9)).all():
        raise TossDataConflict(f"Raw timestamps must use KST for {symbol}")
    if interval == "1m" and not (timestamps.dt.second.eq(0) & timestamps.dt.microsecond.eq(0) & timestamps.dt.nanosecond.eq(0)).all():
        raise TossDataConflict(f"Raw 1m timestamps are not minute-aligned for {symbol}")
    if interval == "1d" and not (timestamps.dt.hour.eq(0) & timestamps.dt.minute.eq(0) & timestamps.dt.second.eq(0) & timestamps.dt.microsecond.eq(0) & timestamps.dt.nanosecond.eq(0)).all():
        raise TossDataConflict(f"Raw 1d timestamps are not midnight-aligned for {symbol}")
    if frame["symbol"].nunique() != 1 or frame["symbol"].iloc[0] != symbol:
        raise TossDataConflict(f"Raw symbol mismatch for {symbol}")
    if frame["timestamp"].duplicated().any():
        raise TossDataConflict(f"Duplicate raw timestamps for {symbol}")
    if not frame["timestamp"].is_monotonic_increasing:
        raise TossDataConflict(f"Raw timestamps are not sorted for {symbol}")
    numeric = frame[["open", "high", "low", "close", "volume"]].to_numpy(dtype=float)
    if not pd.Series(numeric.ravel()).map(lambda value: value == value and abs(value) != float("inf")).all():
        raise TossDataConflict(f"Non-finite raw values for {symbol}")
    if (numeric[:, :4] <= 0).any() or (numeric[:, 4] < 0).any():
        raise TossDataConflict(f"Invalid raw price/volume for {symbol}")
    invalid_geometry = (
        (frame["low"] > frame[["open", "close"]].min(axis=1))
        | (frame["high"] < frame[["open", "close"]].max(axis=1))
    )
    if invalid_geometry.any():
        raise TossDataConflict(f"Invalid raw OHLC geometry for {symbol}")
    if not (frame["source"] == SOURCE).all():
        raise TossDataConflict(f"Raw source mismatch for {symbol}")
    if "currency" in frame and not (frame["currency"] == "KRW").all():
        raise TossDataConflict(f"Raw currency mismatch for {symbol}")
    if interval == "1d":
        if not frame["adjusted"].isin(["unadjusted", "adjusted"]).all():
            raise TossDataConflict(f"Raw 1d price basis must be explicit for {symbol}")
        sessions = pd.to_datetime(frame["session"], errors="raise").dt.date
        if not sessions.eq(timestamps.dt.date).all():
            raise TossDataConflict(f"Raw 1d session must match its timestamp date for {symbol}")
    elif not frame["adjusted"].isin([False, "unadjusted"]).all():
        raise TossDataConflict(f"Legacy 1m price basis mismatch for {symbol}")
    return frame


def _read_parquet(path: Path, symbol: str, interval: str = "1m") -> pd.DataFrame:
    frame = pq.read_table(path).to_pandas()
    return _validate_frame(frame, symbol, interval)


def _write_parquet_atomic(path: Path, frame: pd.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    table = pa.Table.from_pandas(frame, preserve_index=False)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    os.close(fd)
    temp = Path(name)
    try:
        pq.write_table(table, temp, compression="zstd")
        with temp.open("r+b") as handle:
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _merge_bars(existing: pd.DataFrame, incoming: pd.DataFrame, symbol: str, force_refresh: bool, interval: str = "1m") -> pd.DataFrame:
    incoming = _validate_frame(incoming, symbol, interval)
    if existing.empty:
        return incoming.sort_values("timestamp").reset_index(drop=True)
    duplicates = existing.merge(incoming, on="timestamp", how="inner", suffixes=("_stored", "_new"))
    if not duplicates.empty:
        comparable = [column for column in BAR_COLUMNS if column != "timestamp"]
        if interval == "1d":
            comparable.append("session")
        different = pd.Series(False, index=duplicates.index)
        for column in comparable:
            left = duplicates[f"{column}_stored"]
            right = duplicates[f"{column}_new"]
            if column in {"open", "high", "low", "close", "volume"}:
                different |= (left - right).abs() > 1e-9
            else:
                different |= left != right
        if different.any():
            conflicts = duplicates.loc[different, "timestamp"].head(3).astype(str).tolist()
            raise TossDataConflict(f"Conflicting stored/provider bars for {symbol}: {conflicts}")
        incoming = incoming.loc[~incoming["timestamp"].isin(duplicates["timestamp"])]
    merged = pd.concat([existing, incoming], ignore_index=True)
    return _validate_frame(merged.sort_values("timestamp").reset_index(drop=True), symbol, interval)


def _commit_month(path: Path, frame: pd.DataFrame, metadata_path_value: Path, metadata: dict[str, Any], previous_parquet: bytes | None) -> None:
    """Publish a month as one recoverable operation; restore data if metadata fails."""
    _write_parquet_atomic(path, frame)
    try:
        _atomic_json(metadata_path_value, metadata)
    except BaseException:
        if previous_parquet is None:
            path.unlink(missing_ok=True)
        else:
            restored = path.with_name(f".{path.name}.restore")
            try:
                with restored.open("wb") as handle:
                    handle.write(previous_parquet)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(restored, path)
            finally:
                restored.unlink(missing_ok=True)
        raise


class TossIncrementalLoader:
    """Fetch only missing/incomplete sessions, merging validated monthly files."""

    def __init__(
        self,
        client: TossClient,
        config: TossLoaderConfig,
        *,
        calendar_provider: Callable[[date], Mapping[str, Any]] | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.client = client
        self.config = config
        self.calendar_provider = calendar_provider or client.krx_calendar
        self.now = now

    def _calendar(self, day: date) -> tuple[bool, set[tuple[int, int]]]:
        calendar = self.calendar_provider(day)
        if _calendar_business_dates(calendar, day) is None:
            return False, set()
        item = calendar["today"]
        regular = (item.get("integrated") or {}).get("regularMarket")
        if self.config.interval == "1d":
            return bool(regular), set()
        if not regular:
            return False, set()
        start = pd.Timestamp(regular["startTime"])
        end = pd.Timestamp(regular["endTime"])
        if self.config.require_full_regular_session and (
            (start.hour, start.minute) != (9, 0) or (end.hour, end.minute) != (15, 30)
        ):
            raise TossClientError(
                f"Unsupported KRX regular-session window for {day}: "
                f"{regular['startTime']}..{regular['endTime']}; "
                "set require_full_regular_session=False only with explicit approval."
            )
        return True, regular_session_minutes(regular["startTime"], regular["endTime"])

    def _fetch_day(self, symbol: str, day: date, expected_minutes: set[int]) -> list[PriceBar]:
        if self.config.interval == "1d":
            return self._fetch_daily_day(symbol, day)
        return self._fetch_intraday_day(symbol, day, expected_minutes)

    def _fetch_intraday_day(self, symbol: str, day: date, expected_minutes: set[tuple[int, int]]) -> list[PriceBar]:
        start = pd.Timestamp(day, tz=KST) + pd.Timedelta(hours=9)
        end = pd.Timestamp(day, tz=KST) + pd.Timedelta(hours=15, minutes=30)
        bars: dict[pd.Timestamp, PriceBar] = {}
        cursor = end.isoformat()
        previous_cursor: pd.Timestamp | None = None
        while True:
            page = self.client.candles(symbol, before=cursor, count=self.config.request_count, interval="1m", adjusted=False)
            for bar in page.candles:
                if start <= bar.timestamp <= end and (bar.timestamp.hour, bar.timestamp.minute) in expected_minutes:
                    if bar.timestamp in bars and bars[bar.timestamp] != bar:
                        raise TossDataConflict(f"Provider pagination returned conflicting duplicate {symbol} {bar.timestamp}")
                    bars[bar.timestamp] = bar
            oldest = min((bar.timestamp for bar in page.candles), default=None)
            if oldest is None or oldest <= start:
                break
            if page.next_before is None:
                break
            next_cursor = pd.Timestamp(page.next_before)
            if next_cursor >= pd.Timestamp(cursor) or (oldest is not None and next_cursor > oldest):
                raise TossClientError("TOSS cursor did not advance within the requested day")
            if next_cursor == previous_cursor:
                raise TossClientError("TOSS cursor repeated")
            previous_cursor = pd.Timestamp(cursor)
            cursor = next_cursor.isoformat()
        return [bars[timestamp] for timestamp in sorted(bars)]

    def _fetch_daily_day(self, symbol: str, day: date) -> list[PriceBar]:
        start = pd.Timestamp(day, tz=KST)
        stop = start + pd.Timedelta(days=1)
        cursor = start.isoformat()
        bars: dict[pd.Timestamp, PriceBar] = {}
        while True:
            page = self.client.candles(symbol, before=cursor, count=self.config.request_count, interval="1d", adjusted=False)
            for bar in page.candles:
                if start <= bar.timestamp < stop:
                    if bar.timestamp in bars and bars[bar.timestamp] != bar:
                        raise TossDataConflict(f"Provider pagination returned conflicting duplicate {symbol} {bar.timestamp}")
                    bars[bar.timestamp] = bar
            if len(bars) > 1:
                raise TossClientError(f"TOSS daily response returned multiple candles for {symbol} {day}")
            oldest = min((bar.timestamp for bar in page.candles), default=None)
            if oldest is None or oldest <= start or len(bars) == 1:
                break
            if page.next_before is None:
                break
            next_cursor = pd.Timestamp(page.next_before)
            if next_cursor >= pd.Timestamp(cursor) or next_cursor > oldest:
                raise TossClientError("TOSS daily cursor did not advance within the requested day")
            cursor = next_cursor.isoformat()
        return [bars[timestamp] for timestamp in sorted(bars)]

    def collect(
        self,
        symbols: Iterable[str],
        start: str | date,
        end: str | date,
        *,
        force_refresh: bool = False,
    ) -> TossLoaderReport:
        symbols = list(dict.fromkeys(str(symbol) for symbol in symbols))
        if not symbols:
            raise ValueError("At least one symbol is required")
        start_date = pd.Timestamp(start).date()
        end_date = pd.Timestamp(end).date()
        if start_date > end_date:
            raise ValueError("start must not be after end")
        started = self.now().timestamp()
        report = TossLoaderReport(
            symbols, start_date, end_date, self.config.interval, str(self.config.root),
            self.client.requests_count, self.client.token_requests_count, self.client.retry_count,
            0.0, list(self.client.rate_limit_observations),
        )
        for symbol in symbols:
            report.symbols_report[symbol] = self._collect_symbol(symbol, start_date, end_date, force_refresh, report)
        report.requests_count = self.client.requests_count
        report.token_requests_count = self.client.token_requests_count
        report.retry_count = self.client.retry_count
        report.rate_limit_observations = list(self.client.rate_limit_observations)
        report.elapsed_seconds = max(0.0, self.now().timestamp() - started)
        return report

    def _collect_symbol(self, symbol: str, start: date, end: date, force_refresh: bool, report: TossLoaderReport) -> dict[str, Any]:
        months = pd.period_range(start, end, freq="M")
        summaries: list[dict[str, Any]] = []
        for period in months:
            month = str(period)
            month_start = max(start, period.start_time.date())
            month_end = min(end, period.end_time.date())
            summaries.append(self._collect_month(symbol, month, month_start, month_end, force_refresh, report))
        return {
            "actual_coverage": [min((item["actual_start"] for item in summaries if item["actual_start"]), default=None), max((item["actual_end"] for item in summaries if item["actual_end"]), default=None)],
            "months": summaries,
        }

    def _collect_month(self, symbol: str, month: str, start: date, end: date, force_refresh: bool, report: TossLoaderReport) -> dict[str, Any]:
        metadata = load_metadata(self.config, symbol, month)
        path = parquet_path(self.config, symbol, month)
        existing = _read_parquet(path, symbol, self.config.interval) if path.exists() else pd.DataFrame(columns=BAR_COLUMNS)
        parquet_hash = sha256_file(path) if path.exists() else None
        data_changed = False
        stored_parquet = metadata.get("parquet") or {}
        metadata_is_stale = (
            bool(stored_parquet)
            and (
                stored_parquet.get("sha256") != parquet_hash
                or stored_parquet.get("record_count") != len(existing)
            )
        )
        if metadata_is_stale:
            metadata["errors"].append("Parquet hash/record count differs from completion metadata; completed days will be revalidated.")
            for day_metadata in metadata["days"].values():
                if day_metadata.get("status") == "complete":
                    day_metadata["status"] = "partial"
                    day_metadata["reason"] = "Stale completion metadata"
        metadata["expected_session_dates"] = sorted(
            day.date().isoformat() for day in pd.date_range(start, end, freq="D") if day.weekday() < 5
        )
        policy = {"require_full_regular_session": self.config.require_full_regular_session, "include_holidays": self.config.include_holidays}
        policy_changed = metadata.get("loader_policy") != policy
        for day_string in metadata["expected_session_dates"]:
            day = pd.Timestamp(day_string).date()
            previous = metadata["days"].get(day_string, {})
            if previous.get("status") == "source_unavailable" and not force_refresh and not policy_changed:
                continue
            if previous.get("status") == "complete" and not force_refresh and not policy_changed:
                continue
            try:
                business_day, expected_minutes = self._calendar(day)
                if not business_day:
                    if not self.config.include_holidays:
                        if previous.get("status") != "holiday":
                            metadata["days"][day_string] = {"status": "holiday", "reason": "TOSS KRX calendar has no integrated session", "checked_at_utc": self.now().isoformat()}
                        continue
                if previous.get("status") == "complete" and not force_refresh:
                    continue
                try:
                    bars = self._fetch_day(symbol, day, expected_minutes)
                    status = _day_status(bars, expected_minutes)
                    if status == "suspected_suspension":
                        metadata["days"][day_string] = {"status": "suspected_suspension", "reason": "Calendar expects a session but provider returned no candles; no-trade, suspension and source unavailability are not inferred", "record_count": 0, "checked_at_utc": self.now().isoformat()}
                        continue
                    if status == "partial":
                        metadata["days"][day_string] = {"status": "partial", "reason": "Not all provider-returned regular-session minute labels are present; no-trade versus unavailable minutes is not inferred", "record_count": len(bars), "checked_at_utc": self.now().isoformat()}
                        if bars:
                            existing = _merge_bars(existing, _bars_frame(bars), symbol, force_refresh, self.config.interval)
                            data_changed = True
                        continue
                    incoming = _bars_frame(bars)
                    existing = _merge_bars(existing, incoming, symbol, force_refresh, self.config.interval)
                    data_changed = True
                    metadata["days"][day_string] = {
                        "status": "complete", "record_count": len(bars), "expected_record_count": 1 if self.config.interval == "1d" else len(expected_minutes),
                        "checked_at_utc": self.now().isoformat(),
                    }
                except TossClientError as exc:
                    status = "source_unavailable" if exc.status_code in {403, 404} or "Unsupported KRX" in str(exc) else "failed_request"
                    metadata["days"][day_string] = {"status": status, "reason": str(exc), "checked_at_utc": self.now().isoformat()}
                    metadata["errors"].append(f"{day_string}: {exc}")
                    report.errors.append(f"{symbol} {day_string}: {exc}")
                except TossDataConflict as exc:
                    report.conflicts.append(f"{symbol} {day_string}: {exc}")
                    report.errors.append(f"{symbol} {day_string}: {exc}")
                    raise
            except TossClientError as exc:
                status = "source_unavailable" if exc.status_code in {403, 404} or "Unsupported KRX" in str(exc) else "failed_request"
                metadata["days"][day_string] = {"status": status, "reason": str(exc), "checked_at_utc": self.now().isoformat()}
                metadata["errors"].append(f"{day_string}: calendar/request failed: {exc}")
                report.errors.append(f"{symbol} {day_string}: {exc}")

        metadata["loader_policy"] = policy
        previous_parquet = metadata.get("parquet") or {}
        existing_changed = data_changed or (
            not existing.empty
            and previous_parquet.get("sha256") != parquet_hash
        )
        should_write_data = not existing.empty and (existing_changed or force_refresh or not previous_parquet)
        if should_write_data:
            existing["month"] = existing["timestamp"].map(lambda value: pd.Timestamp(value).strftime("%Y-%m"))
            existing = existing.loc[existing["month"] == month].drop(columns="month")
        _refresh_daily_lists(metadata)
        previous_metadata = load_metadata(self.config, symbol, month)
        coverage_keys = ("loader_policy", "days", "expected_session_dates", "complete_dates", "partial_dates", "missing_dates", "failed_dates", "holiday_dates", "suspected_suspension_dates", "source_unavailable_dates", "errors")
        coverage_changed = any(
            key not in previous_metadata or metadata[key] != previous_metadata[key]
            for key in coverage_keys
        )
        if coverage_changed or force_refresh:
            metadata["updated_at_utc"] = self.now().isoformat()
        updated_metadata_path = metadata_path(self.config, symbol, month)
        if should_write_data:
            metadata["loader_policy"] = policy
            probe = path.with_name(f".{path.name}.probe")
            try:
                _write_parquet_atomic(probe, existing)
                metadata["parquet"] = {
                    "path": str(path), "bytes": probe.stat().st_size,
                    "sha256": sha256_file(probe), "record_count": len(existing),
                }
                _commit_month(
                    path,
                    existing,
                    updated_metadata_path,
                    metadata,
                    path.read_bytes() if previous_parquet and path.exists() else None,
                )
            finally:
                probe.unlink(missing_ok=True)
            report.artifacts.append(metadata["parquet"])
        elif force_refresh or not updated_metadata_path.exists() or coverage_changed:
            _atomic_json(updated_metadata_path, metadata)
        day_rows = [frame for frame in [existing.loc[existing["timestamp"].map(lambda value: pd.Timestamp(value).date() == pd.Timestamp(day).date())] for day in metadata["complete_dates"]] if not frame.empty]
        complete = pd.concat(day_rows, ignore_index=True) if day_rows else existing.iloc[0:0]
        return {
            "month": month,
            "status": "complete" if not metadata["partial_dates"] and not metadata["missing_dates"] and not metadata["failed_dates"] and not metadata["source_unavailable_dates"] and not metadata["suspected_suspension_dates"] else "incomplete",
            "actual_start": str(complete["timestamp"].min()) if not complete.empty else None,
            "actual_end": str(complete["timestamp"].max()) if not complete.empty else None,
            "record_count": len(existing),
            "complete_dates": metadata["complete_dates"],
            "missing_dates": metadata["missing_dates"],
            "failed_dates": metadata["failed_dates"],
            "holiday_dates": metadata["holiday_dates"],
            "suspected_suspension_dates": metadata["suspected_suspension_dates"],
            "source_unavailable_dates": metadata["source_unavailable_dates"],
            "parquet": metadata["parquet"],
        }


def read_bars(root: str | Path, symbol: str, start: str | date, end: str | date, *, interval: str = "1m") -> pd.DataFrame:
    """Read raw bars through DuckDB without creating a persistent database."""
    import duckdb

    root = Path(root)
    config = TossLoaderConfig(root, interval=interval)
    _symbol_dir(config, symbol)
    start_ts = pd.Timestamp(start, tz=KST)
    end_ts = pd.Timestamp(end, tz=KST) + pd.Timedelta(days=1)
    files = sorted((root / "toss" / "krx" / interval / symbol).glob("*.parquet"))
    if not files:
        raise FileNotFoundError(f"No TOSS Parquet files for {symbol} under {root}")
    connection = duckdb.connect(":memory:")
    try:
        expressions = ["timestamp", "symbol", "open", "high", "low", "close", "volume"]
        expressions.extend(["'KRW' AS currency" if "currency" not in pq.read_schema(path).names else "currency" for path in files[:1]])
        expressions.extend(["source", "adjusted"])
        if interval == "1d":
            expressions.append("session" if "session" in pq.read_schema(files[0]).names else "strftime(timestamp, '%Y-%m-%d') AS session")
        relation = connection.read_parquet([str(path) for path in files])
        frame = connection.execute(
            "SELECT " + ", ".join(expressions) + " "
            "FROM relation WHERE symbol = ? AND timestamp >= ? AND timestamp < ? ORDER BY timestamp",
            [symbol, start_ts.to_pydatetime(), end_ts.to_pydatetime()],
        ).df()
    finally:
        connection.close()
    return _validate_frame(frame.reset_index(drop=True), symbol, interval)
