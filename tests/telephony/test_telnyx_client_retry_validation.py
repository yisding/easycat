"""Regression tests for TelnyxCallControlClient retry-parameter validation.

``TelnyxCallControlClient.__init__`` validates ``timeout_s`` with
``is_finite_number`` but checks ``retry_backoff_s`` and ``max_retries`` only
with ``< 0``. ``float("nan") < 0`` is ``False``, so a NaN backoff is accepted,
and a non-integer ``max_retries`` (``1.5``, ``True``) also passes. The bad
value then surfaces mid-call instead of at construction:

- NaN backoff: the first transient (429/5xx) failure computes
  ``min(nan, _MAX_RETRY_BACKOFF_S)``, which is ``nan`` because every
  comparison with NaN is false, and calls ``asyncio.sleep(nan)``. On Python
  3.13+ that raises ``ValueError: Invalid delay: NaN``, so the command fails
  with a bare ``ValueError`` instead of retrying or raising
  ``TelnyxApiError``; on 3.11/3.12 the NaN timer corrupts the loop's timer
  heap ordering.
- ``max_retries=1.5``: every command raises ``TypeError`` from
  ``range(1 + 1.5)`` before any request is sent.

The xfails are strict: a fix that validates at construction flips them to
failures, and the markers should then be removed.
"""

from __future__ import annotations

import asyncio
import math
import unittest.mock
from typing import Any

import pytest

aiohttp = pytest.importorskip("aiohttp")

from easycat.telephony.telnyx_client import (  # noqa: E402
    TelnyxCallControlClient,
)


class _FakeResponse:
    def __init__(self, status: int = 200, body: Any = None) -> None:
        self.status = status
        self._body = {} if body is None else body

    async def json(self, content_type: Any = None) -> Any:
        return self._body


class _ResponseContext:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response

    async def __aenter__(self) -> _FakeResponse:
        return self._response

    async def __aexit__(self, *exc_info: object) -> bool:
        return False


class _Session:
    def __init__(self, responses: list[_FakeResponse]) -> None:
        self.posts = 0
        self.closed = False
        self._responses = list(responses)

    def post(self, url: str, json: dict[str, Any] | None = None) -> _ResponseContext:
        self.posts += 1
        response = self._responses.pop(0) if self._responses else _FakeResponse()
        return _ResponseContext(response)

    async def close(self) -> None:
        self.closed = True


def _attach(client: TelnyxCallControlClient, session: _Session) -> None:
    async def ensure_session() -> _Session:
        return session

    client._ensure_session = ensure_session  # type: ignore[method-assign]


# ── Constructor validation (bug: accepted today) ──────────────────


@pytest.mark.xfail(
    strict=True,
    reason="retry_backoff_s is checked with `< 0` only, so NaN is accepted",
)
def test_nan_retry_backoff_is_rejected_at_construction() -> None:
    with pytest.raises(ValueError, match="retry_backoff_s"):
        TelnyxCallControlClient("key-123", retry_backoff_s=float("nan"))


@pytest.mark.xfail(
    strict=True,
    reason="max_retries is checked with `< 0` only, so non-integers are accepted",
)
@pytest.mark.parametrize("max_retries", [1.5, True, float("nan")])
def test_non_integer_max_retries_is_rejected_at_construction(max_retries: Any) -> None:
    with pytest.raises(ValueError, match="max_retries"):
        TelnyxCallControlClient("key-123", max_retries=max_retries)


# ── Runtime consequence of the accepted NaN backoff ────────────────


@pytest.mark.xfail(
    strict=True,
    reason="a NaN retry_backoff_s makes the retry loop call asyncio.sleep(nan)",
)
async def test_nan_backoff_never_requests_a_non_finite_sleep() -> None:
    """The retry loop must never hand ``asyncio.sleep`` a non-finite delay.

    What ``asyncio.sleep(nan)`` does depends on the interpreter: Python 3.13+
    raises ``ValueError: Invalid delay: NaN`` (the command fails with that
    instead of retrying or raising ``TelnyxApiError``); on 3.11/3.12 the NaN
    deadline breaks the event loop's timer-heap ordering, so the sleep may
    fire at once or hang until unrelated timers run. Recording the requested
    delay keeps this test deterministic on every supported version.
    """
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    client = TelnyxCallControlClient("key-123", max_retries=2, retry_backoff_s=float("nan"))
    session = _Session([_FakeResponse(status=503), _FakeResponse(body={"data": {}})])
    _attach(client, session)

    with unittest.mock.patch.object(asyncio, "sleep", fake_sleep):
        result = await client.answer("CC9", {"command_id": "cmd-1"})

    assert result == {"data": {}}
    assert delays, "a retryable 503 should have triggered one backoff sleep"
    assert all(math.isfinite(delay) for delay in delays), delays


# ── Controls (pass today) ─────────────────────────────────────────


@pytest.mark.parametrize("timeout_s", [float("nan"), float("inf")])
def test_control_non_finite_timeout_is_already_rejected(timeout_s: float) -> None:
    with pytest.raises(ValueError, match="timeout_s"):
        TelnyxCallControlClient("key-123", timeout_s=timeout_s)


async def test_control_finite_backoff_retries_transient_failure() -> None:
    client = TelnyxCallControlClient("key-123", max_retries=2, retry_backoff_s=0.0)
    session = _Session([_FakeResponse(status=503), _FakeResponse(body={"data": {}})])
    _attach(client, session)

    assert await client.answer("CC9", {"command_id": "cmd-1"}) == {"data": {}}
    assert session.posts == 2
