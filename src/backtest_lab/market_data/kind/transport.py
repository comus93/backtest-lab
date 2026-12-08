"""Process-global, serialized HTTP policy for every KIND request.

The wrapper is installed at ``requests.Session.send``. Redirect hops, retries,
library calls, body requests and direct ``requests`` calls therefore all pass
through the same 1.3 second start gate. Block signals stop the gate immediately.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from typing import Any

import requests


class KindTransportError(RuntimeError):
    """Base error for a KIND transport failure."""


class KindBlockedError(KindTransportError):
    """An access-denied, rate-limit or service-block signal; never retried."""


class KindResponseError(KindTransportError):
    """A response did not contain acceptable KIND content."""


class KindPaginationError(KindTransportError):
    """The server's page metadata or total cannot be reconciled."""


_BLOCK_STATUS = {401, 403, 407, 429, 451}
_TRANSIENT_ERRORS = (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError)
_BLOCK_PATTERN = re.compile(
    r"접근이\s*차단|접근\s*제한|이용이\s*제한|이용\s*제한|서비스\s*제한|"
    r"비정상적인\s*접근|자동\s*접근|로봇|too\s+many\s+requests|"
    r"access\s+denied|forbidden|rate\s*limit|service\s+unavailable|"
    r"captcha|보안\s*문자",
    re.IGNORECASE,
)


class SequentialGate:
    """Serialize requests and separate actual HTTP starts across all threads."""

    def __init__(self, interval: float = 1.3, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        if interval < 1.3:
            raise ValueError("KIND request interval must be at least 1.3 seconds")
        self.interval = interval
        self.clock = clock
        self.sleep = sleep
        self._lock = threading.Lock()
        self._last_start: float | None = None
        self._blocked = False
        self.starts: list[float] = []

    def before_request(self) -> None:
        with self._lock:
            if self._blocked:
                raise KindBlockedError("KIND transport is stopped after an access/limit signal")
            now = self.clock()
            if self._last_start is not None:
                delay = self.interval - (now - self._last_start)
                if delay > 0:
                    self.sleep(delay)
                    now = self.clock()
            self._last_start = now
            self.starts.append(now)

    def stop(self) -> None:
        with self._lock:
            self._blocked = True


gate = SequentialGate()
_installed = False
_install_lock = threading.Lock()
_send_lock = threading.RLock()
_original_send: Callable[..., requests.Response] | None = None


def install_transport_policy() -> None:
    """Install the process-global HTTP gate once. Safe to call repeatedly."""
    global _installed, _original_send
    with _install_lock:
        if _installed:
            return
        _original_send = requests.Session.send

        def guarded_send(session: requests.Session, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
            import sys

            with _send_lock:
                sys.modules[__name__].gate.before_request()
                response = _original_send(session, request, **kwargs)
                check_response(response)
                return response

        requests.Session.send = guarded_send
        _installed = True


def _decode(body: bytes, encoding: str | None) -> str:
    return body.decode(encoding or "utf-8", errors="replace")


def check_response(response: requests.Response) -> None:
    """Stop immediately on denied/limited statuses and HTTP-200 block/error HTML."""
    body = response.content or b""
    if response.status_code in _BLOCK_STATUS:
        gate.stop()
        raise KindBlockedError(f"KIND HTTP {response.status_code}; transport stopped")
    if response.status_code >= 400:
        return
    if not body:
        raise KindResponseError("KIND returned an empty HTTP response")
    text = _decode(body, response.encoding)[:20000]
    if _BLOCK_PATTERN.search(text):
        gate.stop()
        raise KindBlockedError("KIND returned a service-limit/access-block page; transport stopped")
    content_type = response.headers.get("Content-Type", "").lower()
    if "html" in content_type and re.search(
        r"<title>[^<]*(오류|에러|error|일시\s*장애)</title>|"
        r"(시스템\s*오류|일시적\s*장애|요청을\s*처리할\s*수\s*없습니다)",
        text, re.IGNORECASE,
    ):
        raise KindResponseError("KIND HTTP 200 contained an error page")


def request_with_policy(
    session: requests.Session,
    method: str,
    url: str,
    *,
    timeout: float,
    retries: int = 2,
    backoff: Callable[[int], None] | None = None,
    responses: list[requests.Response] | None = None,
    **kwargs: Any,
) -> requests.Response:
    """Retry only transient network failures; every HTTP start remains gated.

    ``responses`` receives every response, including redirects and failed
    attempts, so callers can retain exact response bytes without a second read.
    """
    if not 0 <= retries <= 3:
        raise ValueError("KIND retries must be between 0 and 3")
    install_transport_policy()
    hooks = dict(kwargs.pop("hooks", None) or {})
    previous = hooks.get("response", [])
    if callable(previous):
        previous = [previous]
    else:
        previous = list(previous)

    def record(response: requests.Response, *_: Any, **__: Any) -> requests.Response:
        if responses is not None:
            responses.append(response)
        return response

    hooks["response"] = [*previous, record]
    kwargs["hooks"] = hooks
    for attempt in range(retries + 1):
        try:
            return session.request(method, url, timeout=timeout, **kwargs)
        except KindBlockedError:
            raise
        except _TRANSIENT_ERRORS as exc:
            if attempt >= retries:
                raise KindTransportError(
                    f"KIND network failure after {attempt + 1} attempts: {url}"
                ) from exc
            if backoff is None:
                time.sleep(min(2 ** attempt, 8))
            else:
                backoff(attempt + 1)
