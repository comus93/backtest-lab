from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any

import pandas as pd
import pytest
import requests

from backtest_lab.market_data.toss import client as client_module
from backtest_lab.market_data.toss.client import (
    CandlePage,
    TossClient,
    TossClientConfig,
    TossClientError,
    TossCredentials,
)
from backtest_lab.market_data.toss.models import IntradayBar, IntradayDataError


class FakeClock:
    def __init__(self) -> None:
        self.value = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.value

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.value += seconds

    def issue_token(self) -> None:
        self.value += 1.0


def response(status: int, payload: Any = None, headers: dict[str, str] | None = None) -> requests.Response:
    result = requests.Response()
    result.status_code = status
    result.headers.update(headers or {})
    result._content = b"" if payload is None else __import__("json").dumps(payload).encode()
    return result


def token_payload(token: str = "access-one", expires_in: int = 3600) -> dict[str, Any]:
    return {"access_token": token, "expires_in": expires_in}


def raw_candle(
    timestamp: str | pd.Timestamp,
    *,
    symbol: str = "069500",
    open_price: float | str = 100,
    high: float | str = 102,
    low: float | str = 99,
    close: float | str = 101,
    volume: float | str = 1000,
    currency: str = "KRW",
) -> dict[str, Any]:
    if isinstance(timestamp, pd.Timestamp):
        timestamp = timestamp.isoformat()
    return {
        "timestamp": timestamp,
        "openPrice": open_price,
        "highPrice": high,
        "lowPrice": low,
        "closePrice": close,
        "volume": volume,
        "currency": currency,
        "symbol": symbol,
    }


def candle_page(timestamps: list[pd.Timestamp], next_before: str | None = None) -> CandlePage:
    return CandlePage(tuple(TossClient.normalize_candle(raw_candle(timestamp), "069500") for timestamp in timestamps), pd.Timestamp(next_before) if next_before else None, None, None, None)


def make_client(transport, clock: FakeClock | None = None, token_factory=token_payload, **config_overrides: Any) -> TossClient:
    clock = clock or FakeClock()

    candle_transport = transport

    def authenticated_transport(method: str, url: str, **kwargs: Any) -> requests.Response:
        if url.endswith("/oauth2/token"):
            return response(200, token_factory())
        return candle_transport(method, url, **kwargs)

    return TossClient(
        TossCredentials("synthetic-id", "synthetic-secret"),
        TossClientConfig(**config_overrides),
        transport=authenticated_transport,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        base_url="https://synthetic.invalid",
    )


def test_token_is_cached_across_calls_and_reissued_before_expiry() -> None:
    clock = FakeClock()
    token_calls: list[str] = []

    def token_factory() -> dict[str, Any]:
        token_calls.append("issued")
        return token_payload(f"token-{len(token_calls)}", expires_in=120)

    client = make_client(lambda *args, **kwargs: response(200, {"result": {"candles": []}}), clock, token_factory=token_factory)
    client.candles("069500")
    client.candles("069500")
    assert len(token_calls) == 1
    assert client.token_requests_count == 1
    clock.value += 100
    client.candles("069500")
    assert len(token_calls) == 2
    assert client.token_requests_count == 2


def test_token_reissue_on_401_is_bounded_and_uses_replacement_token() -> None:
    clock = FakeClock()
    auth_tokens: list[str] = []
    token_calls = 0

    def token_factory() -> dict[str, Any]:
        nonlocal token_calls
        token_calls += 1
        return token_payload(f"token-{token_calls}")

    def transport(method: str, url: str, **kwargs: Any) -> requests.Response:
        auth_tokens.append(kwargs["headers"]["Authorization"])
        if auth_tokens == ["Bearer token-1"]:
            return response(401, {"message": "expired"})
        return response(200, {"result": {"candles": []}})

    client = make_client(transport, clock, token_factory=token_factory)
    assert client.candles("069500").candles == ()
    assert auth_tokens == ["Bearer token-1", "Bearer token-2"]
    assert client.token_requests_count == 2


def test_second_401_after_reissue_does_not_retry_forever() -> None:
    clock = FakeClock()

    def transport(method: str, url: str, **kwargs: Any) -> requests.Response:
        if url.endswith("/oauth2/token"):
            return response(200, token_payload())
        return response(401)

    client = make_client(transport, clock)
    with pytest.raises(TossClientError, match="401"):
        client.candles("069500")
    assert client.requests_count == 2
    assert client.token_requests_count == 2


def test_newest_first_contract_and_inclusive_cursor_progress() -> None:
    clock = FakeClock()
    stamps = [pd.Timestamp("2025-01-02 15:30", tz="Asia/Seoul") - pd.Timedelta(minutes=i) for i in range(3)]
    calls: list[dict[str, Any]] = []

    class StubClient(TossClient):
        def candles(self, symbol: str, **kwargs: Any) -> CandlePage:
            calls.append(kwargs)
            if len(calls) == 1:
                return candle_page(stamps, (stamps[-1] - pd.Timedelta(minutes=1)).isoformat())
            return candle_page([stamps[-1] - pd.Timedelta(minutes=1)])

    client = StubClient(TossCredentials("id", "secret"), transport=lambda *args, **kwargs: response(200), monotonic=clock.monotonic, sleep=clock.sleep)
    pages = list(client.iter_candles("069500", before=stamps[0], stop_at=stamps[0] - pd.Timedelta(minutes=10)))
    assert len(pages) == 2
    assert [bar.timestamp for bar in pages[0]] == stamps
    assert [bar.timestamp for bar in pages[1]] == [stamps[-1] - pd.Timedelta(minutes=1)]
    assert pd.Timestamp(calls[1]["before"]) == stamps[-1] - pd.Timedelta(minutes=1)


@pytest.mark.parametrize("timestamps", [
    [pd.Timestamp("2025-01-02 15:29", tz="Asia/Seoul"), pd.Timestamp("2025-01-02 15:30", tz="Asia/Seoul")],
    [pd.Timestamp("2025-01-02 15:30", tz="Asia/Seoul"), pd.Timestamp("2025-01-02 15:30", tz="Asia/Seoul")],
])
def test_candles_reject_not_newest_first_or_duplicate_timestamps(timestamps: list[pd.Timestamp]) -> None:
    client = make_client(lambda *args, **kwargs: response(200, {"result": {"candles": [raw_candle(stamp) for stamp in timestamps]}}))
    with pytest.raises(TossClientError, match="unique and newest-first"):
        client.candles("069500")


@pytest.mark.parametrize("next_before", [
    pd.Timestamp("2025-01-02 15:30", tz="Asia/Seoul"),
    pd.Timestamp("2025-01-02 15:29:30", tz="Asia/Seoul"),
])
def test_cursor_must_strictly_advance_and_not_exceed_oldest(next_before: pd.Timestamp) -> None:
    cursor = pd.Timestamp("2025-01-02 15:30", tz="Asia/Seoul")
    oldest = pd.Timestamp("2025-01-02 15:29", tz="Asia/Seoul")
    calls: list[Any] = []

    class StubClient(TossClient):
        def candles(self, symbol: str, **kwargs: Any) -> CandlePage:
            calls.append(kwargs)
            return candle_page([oldest], next_before.isoformat())

    client = StubClient(TossCredentials("id", "secret"), transport=lambda *args, **kwargs: response(200))
    with pytest.raises(TossClientError, match="nextBefore"):
        list(client.iter_candles("069500", before=cursor, stop_at=oldest - pd.Timedelta(minutes=1)))
    assert len(calls) == 1


def test_overlapping_page_yields_only_fresh_candles_and_stops() -> None:
    timestamp = pd.Timestamp("2025-01-02 15:29", tz="Asia/Seoul")
    calls = 0

    class StubClient(TossClient):
        def candles(self, symbol: str, **kwargs: Any) -> CandlePage:
            nonlocal calls
            calls += 1
            if calls > 3:
                raise AssertionError("pagination did not stop")
            if calls == 1:
                return candle_page([timestamp, timestamp - pd.Timedelta(minutes=1)], (timestamp - pd.Timedelta(minutes=2)).isoformat())
            return candle_page([timestamp - pd.Timedelta(minutes=1), timestamp - pd.Timedelta(minutes=2)])

    client = StubClient(TossCredentials("id", "secret"), transport=lambda *args, **kwargs: response(200))
    pages = list(client.iter_candles("069500", before=timestamp, stop_at=timestamp - pd.Timedelta(minutes=2)))
    assert [len(page) for page in pages] == [2, 1]
    assert pages[1][0].timestamp == timestamp - pd.Timedelta(minutes=2)
    assert calls == 2


@pytest.mark.parametrize("count", [0, 201])
def test_count_bounds_are_validated_before_transport(count: int) -> None:
    called = False

    def transport(*args: Any, **kwargs: Any) -> requests.Response:
        nonlocal called
        called = True
        return response(200)

    client = make_client(transport)
    with pytest.raises(ValueError, match="count"):
        client.candles("069500", count=count)
    assert not called


@pytest.mark.parametrize("field,value", [
    ("timestamp", "2025-01-02T15:30:00"),
    ("timestamp", "2025-01-02T06:30:00Z"),
    ("timestamp", "2025-01-02T15:30:30+09:00"),
    ("timestamp", "not-a-timestamp"),
    ("openPrice", "bad"),
    ("volume", None),
    ("currency", "USD"),
])
def test_candle_validation_rejects_invalid_values(field: str, value: Any) -> None:
    raw = raw_candle("2025-01-02T15:30:00+09:00")
    raw[field] = value
    with pytest.raises(IntradayDataError):
        TossClient.normalize_candle(raw, "069500")


@pytest.mark.parametrize("field,value", [
    ("openPrice", float("nan")),
    ("highPrice", float("inf")),
    ("volume", -1),
    ("lowPrice", 105),
])
def test_candle_validation_rejects_nonfinite_and_impossible_ohlcv(field: str, value: Any) -> None:
    raw = raw_candle("2025-01-02T15:30:00+09:00")
    raw[field] = value
    with pytest.raises(IntradayDataError):
        TossClient.normalize_candle(raw, "069500")


def test_valid_bar_end_timestamp_and_decimal_strings_are_preserved() -> None:
    bar = TossClient.normalize_candle(raw_candle("2025-01-02T15:30:00+09:00", open_price="100.5", high="102", low="99", close="101.25", volume="5000"), "069500")
    assert bar.timestamp == pd.Timestamp("2025-01-02 15:30", tz="Asia/Seoul")
    assert (bar.open, bar.high, bar.low, bar.close, bar.volume) == (100.5, 102.0, 99.0, 101.25, 5000.0)


@pytest.mark.parametrize("status", [429, 500, 503])
def test_retryable_status_honors_retry_after_and_is_bounded(status: int) -> None:
    clock = FakeClock()
    calls = 0

    def transport(method: str, url: str, **kwargs: Any) -> requests.Response:
        nonlocal calls
        calls += 1
        if url.endswith("/oauth2/token"):
            return response(200, token_payload())
        if method == "GET" and calls == 1:
            return response(status, headers={"Retry-After": "7", "X-RateLimit-Limit": "1", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "9"})
        return response(200, {"result": {"candles": []}})

    client = make_client(transport, clock, max_retries=1)
    client.candles("069500")
    assert 7.0 in clock.sleeps
    assert client.retry_count == 1
    assert client.requests_count == 2
    assert client.rate_limit_observations[0]["remaining"] == 0


@pytest.mark.parametrize("status", [429, 500])
def test_persistent_retryable_status_exhausts_bounded_attempts(status: int) -> None:
    clock = FakeClock()

    def transport(method: str, url: str, **kwargs: Any) -> requests.Response:
        if url.endswith("/oauth2/token"):
            return response(200, token_payload())
        return response(status, headers={"Retry-After": "1"})

    client = make_client(transport, clock, max_retries=2)
    with pytest.raises(TossClientError, match=f"HTTP {status}"):
        client.candles("069500")
    assert client.requests_count == 3
    assert client.retry_count == 2
    assert clock.sleeps[-2:] == [1.0, 1.0]


def test_retry_after_falls_back_to_rate_limit_reset() -> None:
    clock = FakeClock()
    calls = 0

    def transport(method: str, url: str, **kwargs: Any) -> requests.Response:
        nonlocal calls
        calls += 1
        if url.endswith("/oauth2/token"):
            return response(200, token_payload())
        if method == "GET" and calls == 1:
            return response(429, headers={"X-RateLimit-Limit": "2", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "4"})
        return response(200, {"result": {"candles": []}})

    client = make_client(transport, clock, max_retries=1)
    client.candles("069500")
    assert 4.0 in clock.sleeps
    assert client.config.requests_per_second == 1.0


def test_empty_iter_candles_page_terminates_cleanly() -> None:
    client = make_client(lambda *args, **kwargs: response(200, {"result": {"candles": []}}))
    pages = list(client.iter_candles(
        "069500",
        before=pd.Timestamp("2025-01-02 15:30", tz="Asia/Seoul"),
        stop_at=pd.Timestamp("2025-01-02 15:00", tz="Asia/Seoul"),
    ))
    assert pages == []
    assert client.requests_count == 1


def test_successful_zero_remaining_delays_next_request_until_reset() -> None:
    clock = FakeClock()
    calls = 0

    def transport(method: str, url: str, **kwargs: Any) -> requests.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return response(200, {"result": {"candles": []}}, {
                "X-RateLimit-Limit": "10",
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": "5",
            })
        return response(200, {"result": {"candles": []}})

    client = make_client(transport, clock)
    client.candles("069500")
    first_request_time = clock.value
    client.candles("069500")
    assert clock.value - first_request_time == 5.0
    assert 5.0 in clock.sleeps


def test_retry_after_above_max_backoff_is_honored() -> None:
    clock = FakeClock()
    calls = 0

    def transport(method: str, url: str, **kwargs: Any) -> requests.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return response(429, headers={"Retry-After": "45"})
        return response(200, {"result": {"candles": []}})

    client = make_client(transport, clock, max_retries=1, max_backoff_seconds=1)
    client.candles("069500")
    assert 45.0 in clock.sleeps
    assert client.retry_count == 1


def test_token_429_retries_and_honors_retry_after() -> None:
    clock = FakeClock()
    token_calls = 0

    def transport(method: str, url: str, **kwargs: Any) -> requests.Response:
        nonlocal token_calls
        if url.endswith("/oauth2/token"):
            token_calls += 1
            if token_calls == 1:
                return response(429, headers={"Retry-After": "6"})
            return response(200, token_payload())
        return response(200, {"result": {"candles": []}})

    client = TossClient(
        TossCredentials("id", "secret"),
        TossClientConfig(max_retries=1),
        transport=transport,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )
    client.candles("069500")
    assert token_calls == 2
    assert client.token_requests_count == 2
    assert client.retry_count == 1
    assert 6.0 in clock.sleeps


def test_concurrent_first_token_issuance_is_single_flight() -> None:
    import threading

    clock = FakeClock()
    token_started = threading.Event()
    release_token = threading.Event()
    start = threading.Barrier(9)
    token_calls = 0
    errors: list[BaseException] = []
    call_lock = threading.Lock()

    def transport(method: str, url: str, **kwargs: Any) -> requests.Response:
        nonlocal token_calls
        if url.endswith("/oauth2/token"):
            with call_lock:
                token_calls += 1
            token_started.set()
            if not release_token.wait(2):
                raise AssertionError("token release timed out")
            return response(200, token_payload())
        return response(200, {"result": {"candles": []}})

    client = TossClient(
        TossCredentials("id", "secret"),
        transport=transport,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )

    def request() -> None:
        try:
            start.wait(timeout=2)
            client.candles("069500")
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=request) for _ in range(8)]
    for thread in threads:
        thread.start()
    start.wait(timeout=2)
    assert token_started.wait(2)
    threading.Timer(0.05, release_token.set).start()
    for thread in threads:
        thread.join(timeout=3)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    assert token_calls == 1
    assert client.token_requests_count == 1


def test_credentials_are_read_only_from_windows_user_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    commands: list[list[str]] = []

    class Completed:
        def __init__(self, value: str) -> None:
            self.stdout = value

    def run(command: list[str], **kwargs: Any) -> Completed:
        commands.append(command)
        return Completed("synthetic-id" if "TOSS_CLIENT_ID" in command[-1] else "synthetic-secret")

    monkeypatch.setattr(client_module.os, "name", "nt")
    monkeypatch.setattr(client_module.subprocess, "run", run)
    credentials = client_module.credentials_from_windows_user_env()
    assert credentials == TossCredentials("synthetic-id", "synthetic-secret")
    assert all('"User"' in command[-1] for command in commands)
    assert all("Process" not in command[-1] and "Machine" not in command[-1] for command in commands)


def test_calendar_response_date_mismatch_is_rejected() -> None:
    client = make_client(lambda *args, **kwargs: response(200, {"result": {"today": {"date": "2025-01-03"}}}))
    with pytest.raises(TossClientError, match="calendar"):
        client.krx_calendar(date(2025, 1, 2))
