"""Official TOSS OAuth2/candle transport with conservative bounded pacing."""

from __future__ import annotations

import os
import random
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Mapping

import pandas as pd
import requests

from backtest_lab.market_data.toss.models import PriceBar, IntradayDataError

BASE_URL = "https://openapi.tossinvest.com"
TOKEN_PATH = "/oauth2/token"
CANDLES_PATH = "/api/v1/candles"
CALENDAR_PATH = "/api/v1/market-calendar/KR"
KST = pd.Timestamp("2000-01-01", tz="Asia/Seoul").tzinfo
CANDLE_FIELDS = ("timestamp", "openPrice", "highPrice", "lowPrice", "closePrice", "volume", "currency")
BAR_COLUMNS = ["timestamp", "symbol", "open", "high", "low", "close", "volume", "currency", "source", "adjusted"]


class TossClientError(RuntimeError):
    """Raised after bounded retries or on an invalid provider response."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class TossCredentials:
    client_id: str
    client_secret: str


def _windows_user_variable(name: str) -> str:
    if os.name != "nt":
        raise TossClientError("Windows User environment credentials are only supported on Windows.")
    script = f'[Environment]::GetEnvironmentVariable("{name}","User")'
    try:
        value = subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise TossClientError(f"Could not read Windows User environment variable {name}.") from exc
    if not value:
        raise TossClientError(f"Missing Windows User environment variable {name}.")
    return value


def credentials_from_windows_user_env() -> TossCredentials:
    """Read credentials from User scope only; never accept or log alternate sources."""
    return TossCredentials(_windows_user_variable("TOSS_CLIENT_ID"), _windows_user_variable("TOSS_CLIENT_SECRET"))


@dataclass(frozen=True)
class TossClientConfig:
    requests_per_second: float = 1.0
    max_retries: int = 5
    timeout_seconds: float = 30.0
    max_backoff_seconds: float = 30.0

    def __post_init__(self) -> None:
        if self.requests_per_second <= 0:
            raise ValueError("requests_per_second must be positive")
        if self.max_retries < 0:
            raise ValueError("max_retries must be non-negative")
        if self.timeout_seconds <= 0 or self.max_backoff_seconds <= 0:
            raise ValueError("timeouts must be positive")


@dataclass(frozen=True)
class CandlePage:
    candles: tuple[PriceBar, ...]
    next_before: pd.Timestamp | None
    rate_limit: int | None
    rate_remaining: int | None
    rate_reset_seconds: float | None


class TossClient:
    """Thread-safe token cache and candle/calendar HTTP client."""

    def __init__(
        self,
        credentials: TossCredentials | None = None,
        config: TossClientConfig | None = None,
        *,
        transport: Callable[..., requests.Response] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        base_url: str = BASE_URL,
    ) -> None:
        self.credentials = credentials or credentials_from_windows_user_env()
        self.config = config or TossClientConfig()
        self._transport = transport or requests.request
        self._sleep = sleep
        self._monotonic = monotonic
        self.base_url = base_url.rstrip("/")
        self._lock = threading.Lock()
        self._token_lock = threading.Lock()
        self._next_request_at = 0.0
        self._access_token: str | None = None
        self._expires_at = 0.0
        self.requests_count = 0
        self.token_requests_count = 0
        self.retry_count = 0
        self.rate_limit_observations: list[dict[str, Any]] = []

    def _pace(self, minimum_interval: float) -> None:
        with self._lock:
            now = self._monotonic()
            wait = max(0.0, self._next_request_at - now)
            self._next_request_at = max(now, self._next_request_at) + minimum_interval
        if wait:
            self._sleep(wait)

    @staticmethod
    def _header_int(headers: Mapping[str, str], name: str) -> int | None:
        value = headers.get(name) or headers.get(name.lower())
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    def _observe_rate_limit(self, headers: Mapping[str, str]) -> tuple[int | None, float | None]:
        limit = self._header_int(headers, "X-RateLimit-Limit")
        remaining = self._header_int(headers, "X-RateLimit-Remaining")
        reset = self._header_int(headers, "X-RateLimit-Reset")
        if any(value is not None for value in (limit, remaining, reset)):
            self.rate_limit_observations.append(
                {"limit": limit, "remaining": remaining, "reset_seconds": reset}
            )
        return limit, float(reset) if reset is not None else None

    def _issue_token(self) -> None:
        with self._token_lock:
            if self._access_token is not None and self._monotonic() < self._expires_at:
                return
            self._issue_token_locked()

    def _issue_token_locked(self) -> None:
        for attempt in range(self.config.max_retries + 1):
            self._pace(1.0 / self.config.requests_per_second)
            self.token_requests_count += 1
            try:
                response = self._transport(
                    "POST",
                    f"{self.base_url}{TOKEN_PATH}",
                    data={
                        "grant_type": "client_credentials",
                        "client_id": self.credentials.client_id,
                        "client_secret": self.credentials.client_secret,
                    },
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    timeout=self.config.timeout_seconds,
                )
            except requests.RequestException as exc:
                if attempt >= self.config.max_retries:
                    raise TossClientError("TOSS token request failed at transport level.") from exc
                self.retry_count += 1
                self._sleep(min(self.config.max_backoff_seconds, 2**attempt) + random.random() * 0.1)
                continue
            _, reset = self._observe_rate_limit(response.headers)
            remaining = self._header_int(response.headers, "X-RateLimit-Remaining")
            if response.status_code == 200:
                if remaining == 0 and reset is not None and reset > 0:
                    with self._lock:
                        self._next_request_at = max(self._next_request_at, self._monotonic() + reset)
                break
            retryable = response.status_code == 429 or response.status_code >= 500
            if retryable and attempt < self.config.max_retries:
                self.retry_count += 1
                self._sleep(self._retry_after(response, reset))
                continue
            raise TossClientError(
                f"TOSS token request failed with HTTP {response.status_code}.",
                status_code=response.status_code,
            )
        else:
            raise AssertionError("unreachable")
        try:
            payload = response.json()
            access_token = payload["access_token"]
            expires_in = int(payload["expires_in"])
        except (ValueError, KeyError, TypeError) as exc:
            raise TossClientError("TOSS token response is missing access_token/expires_in.") from exc
        if not access_token:
            raise TossClientError("TOSS token response contained an empty access token.")
        with self._lock:
            self._access_token = access_token
            self._expires_at = self._monotonic() + max(0.0, expires_in - 30.0)

    def _token(self) -> str:
        with self._lock:
            if self._access_token is not None and self._monotonic() < self._expires_at:
                return self._access_token
        self._issue_token()
        with self._lock:
            assert self._access_token is not None
            return self._access_token

    def _retry_after(self, response: requests.Response, reset: float | None) -> float:
        value = response.headers.get("Retry-After")
        if value:
            try:
                return max(0.0, float(value))
            except ValueError:
                try:
                    return max(0.0, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
                except (TypeError, ValueError, OverflowError):
                    pass
        return max(reset or 0.0, 1.0 / self.config.requests_per_second)

    def _request(self, method: str, path: str, *, params: Mapping[str, Any] | None = None, reauthenticate: bool = True) -> requests.Response:
        token = self._token()
        for attempt in range(self.config.max_retries + 1):
            self._pace(1.0 / self.config.requests_per_second)
            self.requests_count += 1
            try:
                response = self._transport(
                    method,
                    f"{self.base_url}{path}",
                    params=params,
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=self.config.timeout_seconds,
                )
            except requests.RequestException as exc:
                if attempt >= self.config.max_retries:
                    raise TossClientError(f"TOSS {path} transport failed after bounded retries.") from exc
                self.retry_count += 1
                self._sleep(min(self.config.max_backoff_seconds, 2**attempt) + random.random() * 0.1)
                continue

            limit, reset = self._observe_rate_limit(response.headers)
            remaining = self._header_int(response.headers, "X-RateLimit-Remaining")
            if response.status_code == 200:
                if remaining == 0 and reset is not None and reset > 0:
                    with self._lock:
                        self._next_request_at = max(self._next_request_at, self._monotonic() + reset)
                return response
            if response.status_code == 401 and reauthenticate:
                # TOSS invalidates the previous token when a replacement is issued.
                with self._lock:
                    self._access_token = None
                self._issue_token()
                token = self._token()
                return self._request(method, path, params=params, reauthenticate=False)
            retryable = response.status_code == 429 or response.status_code >= 500
            if retryable and attempt < self.config.max_retries:
                self.retry_count += 1
                self._sleep(self._retry_after(response, reset))
                if limit and limit > 0:
                    # A reduced advertised burst is respected on the next request.
                    self.config = TossClientConfig(
                        requests_per_second=min(self.config.requests_per_second, float(limit)),
                        max_retries=self.config.max_retries,
                        timeout_seconds=self.config.timeout_seconds,
                        max_backoff_seconds=self.config.max_backoff_seconds,
                    )
                continue
            raise TossClientError(f"TOSS {path} failed with HTTP {response.status_code}.", status_code=response.status_code)
        raise AssertionError("unreachable")

    @staticmethod
    def _parse_timestamp(value: Any) -> pd.Timestamp:
        try:
            timestamp = pd.Timestamp(value)
        except (TypeError, ValueError) as exc:
            raise IntradayDataError(f"Invalid TOSS candle timestamp: {value!r}") from exc
        if timestamp.tzinfo is None or timestamp.utcoffset() != timedelta(hours=9):
            raise IntradayDataError("TOSS candle timestamp must use KST +09:00")
        return timestamp

    @classmethod
    def normalize_candle(cls, raw: Mapping[str, Any], symbol: str, *, interval: str = "1m", price_basis: str = "unadjusted") -> PriceBar:
        if interval not in {"1m", "1d"}:
            raise ValueError("interval must be 1m or 1d")
        if price_basis not in {"unadjusted", "adjusted"}:
            raise ValueError("price_basis must be unadjusted or adjusted")
        missing = [field for field in CANDLE_FIELDS if field not in raw]
        if missing:
            raise IntradayDataError(f"TOSS candle missing fields: {missing}")
        timestamp = cls._parse_timestamp(raw["timestamp"])
        if interval == "1m" and (timestamp.second or timestamp.microsecond or timestamp.nanosecond):
            raise IntradayDataError("TOSS 1m candle timestamp is not minute-aligned")
        if interval == "1d" and (timestamp.hour or timestamp.minute or timestamp.second or timestamp.microsecond or timestamp.nanosecond):
            raise IntradayDataError("TOSS 1d candle timestamp is not midnight-aligned")
        try:
            open_price = float(raw["openPrice"])
            high = float(raw["highPrice"])
            low = float(raw["lowPrice"])
            close = float(raw["closePrice"])
            volume = float(raw["volume"])
        except (TypeError, ValueError) as exc:
            raise IntradayDataError("TOSS candle OHLCV values must be decimal numbers") from exc
        if raw["currency"] != "KRW":
            raise IntradayDataError(f"Expected KRW candle, got {raw['currency']!r}")
        if interval == "1d":
            return PriceBar(
                symbol, timestamp, open_price, high, low, close, volume,
                interval="1d", session=timestamp.date().isoformat(),
                price_basis=price_basis,
            )
        return PriceBar(symbol, timestamp, open_price, high, low, close, volume, price_basis=price_basis == "adjusted")

    def candles(
        self,
        symbol: str,
        *,
        before: str | pd.Timestamp | None = None,
        count: int = 200,
        interval: str = "1m",
        adjusted: bool = False,
    ) -> CandlePage:
        if interval not in {"1m", "1d"}:
            raise ValueError("interval must be 1m or 1d")
        if not 1 <= count <= 200:
            raise ValueError("count must be between 1 and 200")
        params: dict[str, Any] = {"symbol": symbol, "interval": interval, "count": count, "adjusted": str(adjusted).lower()}
        if before is not None:
            timestamp = pd.Timestamp(before)
            if timestamp.tzinfo is None:
                raise ValueError("before must include a timezone")
            params["before"] = timestamp.isoformat()
        response = self._request("GET", CANDLES_PATH, params=params)
        try:
            result = response.json()["result"]
            raw_candles = result["candles"]
        except (ValueError, KeyError, TypeError) as exc:
            raise TossClientError("TOSS candle response does not contain result.candles") from exc
        if not isinstance(raw_candles, list) or len(raw_candles) > 200:
            raise TossClientError("TOSS candle response has an invalid candles array")
        bars = tuple(self.normalize_candle(raw, symbol, interval=interval, price_basis="adjusted" if adjusted else "unadjusted") for raw in raw_candles)
        timestamps = [bar.timestamp for bar in bars]
        if timestamps != sorted(timestamps, reverse=True) or len(timestamps) != len(set(timestamps)):
            raise TossClientError("TOSS candles must be unique and newest-first")
        next_before = result.get("nextBefore")
        if next_before is not None:
            next_before = self._parse_timestamp(next_before)
        return CandlePage(bars, next_before, None, None, None)

    def iter_candles(
        self,
        symbol: str,
        *,
        before: str | pd.Timestamp,
        stop_at: str | pd.Timestamp,
        count: int = 200,
        interval: str = "1m",
        adjusted: bool = False,
    ):
        """Yield newest-first pages without advancing before the cursor changes."""
        cursor = pd.Timestamp(before)
        stop = pd.Timestamp(stop_at)
        seen_cursors: set[pd.Timestamp] = set()
        seen_timestamps: set[pd.Timestamp] = set()
        while True:
            if cursor in seen_cursors:
                raise TossClientError("TOSS pagination cursor did not advance")
            seen_cursors.add(cursor)
            page = self.candles(symbol, before=cursor, count=count, interval=interval, adjusted=adjusted)
            fresh = [bar for bar in page.candles if bar.timestamp not in seen_timestamps]
            seen_timestamps.update(bar.timestamp for bar in page.candles)
            if fresh:
                yield fresh
            oldest = min((bar.timestamp for bar in page.candles), default=None)
            if oldest is None:
                return
            if oldest <= stop:
                return
            if page.next_before is None:
                return
            next_cursor = page.next_before
            if next_cursor >= cursor or next_cursor > oldest:
                raise TossClientError("TOSS nextBefore must not exceed the oldest returned candle")
            cursor = next_cursor

    def krx_calendar(self, day: date) -> dict[str, Any]:
        response = self._request("GET", CALENDAR_PATH, params={"date": day.isoformat()})
        try:
            result = response.json()["result"]
            if pd.Timestamp(result["today"]["date"]).date() != day:
                raise TossClientError("TOSS calendar response date mismatch")
            return result
        except (ValueError, KeyError, TypeError) as exc:
            raise TossClientError("TOSS calendar response is invalid") from exc
