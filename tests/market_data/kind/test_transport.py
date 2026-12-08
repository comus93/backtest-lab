from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
import requests

from backtest_lab.market_data.kind.transport import (
    KindBlockedError,
    KindResponseError,
    SequentialGate,
    check_response,
    gate,
    install_transport_policy,
    request_with_policy,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        self.now += delay


def response(status: int = 200, body: bytes = b"<html><table></table></html>",
             content_type: str = "text/html") -> requests.Response:
    result = requests.Response()
    result.status_code = status
    result._content = body
    result.encoding = "utf-8"
    result.headers["Content-Type"] = content_type
    return result


def test_gate_spaces_actual_starts_and_serializes_threads() -> None:
    clock = FakeClock()
    limiter = SequentialGate(clock=clock, sleep=clock.sleep)
    limiter.before_request()
    clock.now = 0.2
    limiter.before_request()
    assert limiter.starts == pytest.approx([0.0, 1.3])
    assert clock.sleeps == pytest.approx([1.1])


def test_requests_do_not_overlap_even_when_starts_are_spaced(monkeypatch) -> None:
    from backtest_lab.market_data.kind import transport

    install_transport_policy()
    clock = FakeClock()
    monkeypatch.setattr(transport, "gate", SequentialGate(clock=clock, sleep=clock.sleep))
    entered = threading.Event()
    release = threading.Event()
    second_entered = threading.Event()
    calls = []

    def send(session, request, **kwargs):
        calls.append(request.url)
        if len(calls) == 1:
            entered.set()
            assert release.wait(2)
        else:
            second_entered.set()
        return response()

    monkeypatch.setattr(transport, "_original_send", send)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(requests.get, "https://kind.krx.co.kr/first")
            assert entered.wait(2)
            second = pool.submit(requests.get, "https://kind.krx.co.kr/second")
            assert not second_entered.wait(0.1)
            release.set()
            assert first.result().status_code == 200
            assert second.result().status_code == 200
    finally:
        release.set()
    assert len(calls) == 2


def test_gate_rejects_unsafe_interval() -> None:
    with pytest.raises(ValueError):
        SequentialGate(interval=1.29)


@pytest.mark.parametrize("status", [401, 403, 407, 429, 451])
def test_block_status_stops_immediately(monkeypatch, status: int) -> None:
    monkeypatch.setattr(gate, "_blocked", False)
    with pytest.raises(KindBlockedError):
        check_response(response(status=status))
    assert gate._blocked is True
    with pytest.raises(KindBlockedError):
        gate.before_request()


@pytest.mark.parametrize("body", [
    "<html><title>접근이 차단되었습니다</title></html>".encode(),
    b"<html><body>Too many requests</body></html>",
    "<html><body>비정상적인 접근으로 이용이 제한되었습니다</body></html>".encode(),
])
def test_http_200_block_html_stops_without_retry(monkeypatch, body: bytes) -> None:
    monkeypatch.setattr(gate, "_blocked", False)
    with pytest.raises(KindBlockedError):
        check_response(response(body=body))
    assert gate._blocked is True


def test_http_200_error_page_is_not_accepted() -> None:
    with pytest.raises(KindResponseError):
        check_response(response(body="<html><title>시스템 오류가 발생했습니다</title></html>".encode()))


def test_network_retry_is_bounded_and_each_retry_uses_global_gate(monkeypatch) -> None:
    install_transport_policy()
    clock = FakeClock()
    limiter = SequentialGate(clock=clock, sleep=clock.sleep)
    monkeypatch.setattr("backtest_lab.market_data.kind.transport.gate", limiter)
    calls = []

    class Session(requests.Session):
        def send(self, request, **kwargs):
            calls.append(request.url)
            if len(calls) < 3:
                raise requests.ConnectionError("temporary")
            return response()

        def request(self, method, url, **kwargs):
            limiter.before_request()
            return super().request(method, url, **kwargs)

    result = request_with_policy(Session(), "GET", "https://kind.krx.co.kr/test",
                                 timeout=1, retries=2,
                                 backoff=lambda attempt: clock.sleep(0))
    assert result.status_code == 200
    assert len(calls) == 3
    assert limiter.starts == pytest.approx([0.0, 1.3, 2.6])


def test_exhausted_network_retry_raises(monkeypatch) -> None:
    monkeypatch.setattr(gate, "_blocked", False)
    limiter = SequentialGate(clock=FakeClock(), sleep=lambda _: None)
    monkeypatch.setattr("backtest_lab.market_data.kind.transport.gate", limiter)

    class Session(requests.Session):
        def send(self, request, **kwargs):
            raise requests.Timeout("temporary")

    with pytest.raises(Exception, match="after 3 attempts"):
        request_with_policy(Session(), "GET", "https://kind.krx.co.kr/test",
                            timeout=1, retries=2, backoff=lambda _: None)


def test_redirect_hops_use_same_global_gate(monkeypatch) -> None:
    install_transport_policy()
    clock = FakeClock()
    limiter = SequentialGate(clock=clock, sleep=clock.sleep)
    monkeypatch.setattr("backtest_lab.market_data.kind.transport.gate", limiter)
    starts = []

    class Adapter(requests.adapters.BaseAdapter):
        def send(self, request, **kwargs):
            starts.append(clock())
            result = response()
            result.url = request.url
            result.request = request
            if request.url.endswith("/first"):
                result.status_code = 302
                result.headers["Location"] = "https://kind.krx.co.kr/second"
            return result

        def close(self):
            pass

    with requests.Session() as session:
        session.mount("https://", Adapter())
        result = request_with_policy(session, "GET", "https://kind.krx.co.kr/first",
                                     timeout=1, retries=0)
    assert result.url.endswith("/second")
    assert len(starts) == 2
    assert starts[1] - starts[0] == pytest.approx(1.3)


def test_block_is_not_retried_and_stops_later_requests(monkeypatch) -> None:
    install_transport_policy()
    limiter = SequentialGate(clock=FakeClock(), sleep=lambda _: None)
    monkeypatch.setattr("backtest_lab.market_data.kind.transport.gate", limiter)
    calls = []

    class Adapter(requests.adapters.BaseAdapter):
        def send(self, request, **kwargs):
            calls.append(request.url)
            result = response(status=403, body=b"forbidden")
            result.url = request.url
            result.request = request
            return result

        def close(self):
            pass

    with requests.Session() as session:
        session.mount("https://", Adapter())
        with pytest.raises(KindBlockedError):
            request_with_policy(session, "GET", "https://kind.krx.co.kr/blocked",
                                timeout=1, retries=2)
        with pytest.raises(KindBlockedError):
            request_with_policy(session, "GET", "https://kind.krx.co.kr/later",
                                timeout=1, retries=2)
    assert calls == ["https://kind.krx.co.kr/blocked"]
