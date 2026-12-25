"""Minimal async Telnyx Call Control API client.

EasyCat deliberately avoids the heavyweight ``telnyx`` SDK: every command the
telephony integration needs is one authenticated POST against
``https://api.telnyx.com/v2``, which aiohttp (already required by the
``telnyx`` extra) handles cleanly.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Mapping
from typing import Any, Literal
from uuid import uuid4

import aiohttp

from easycat._internal.numeric import is_finite_number

TELNYX_API_BASE_URL = "https://api.telnyx.com/v2"

_RETRYABLE_HTTP_STATUSES = frozenset({429, 500, 502, 503, 504})
_MAX_RETRY_BACKOFF_S = 8.0
# How Telnyx refuses a command for a call that it does not know or that has ended.
_CALL_ALREADY_OVER = frozenset({404, 422})

logger = logging.getLogger(__name__)


class TelnyxApiError(RuntimeError):
    """Raised when the Telnyx Call Control API returns an error response."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"Telnyx API error {status}: {detail}")
        self.status = status
        self.detail = detail


class TelnyxCallControlClient:
    """Async client for the Telnyx Call Control v2 command surface.

    Args:
        api_key: Bearer token from ``TELNYX_API_KEY``.
        base_url: Override for tests / private gateways.
        timeout_s: Per-request timeout in seconds. Must be finite and positive:
            aiohttp treats a non-positive total timeout as "no timeout".
        max_retries: Maximum retry attempts after an initial transient failure.
        retry_backoff_s: Base exponential backoff delay between retries.
    """

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = TELNYX_API_BASE_URL,
        timeout_s: float = 15.0,
        max_retries: int = 2,
        retry_backoff_s: float = 0.5,
    ) -> None:
        if not api_key:
            raise ValueError("api_key must be non-empty")
        if not is_finite_number(timeout_s) or timeout_s <= 0:
            raise ValueError("timeout_s must be a finite positive number")
        if max_retries < 0:
            raise ValueError("max_retries must be non-negative")
        if retry_backoff_s < 0:
            raise ValueError("retry_backoff_s must be non-negative")
        self._base_url = base_url.rstrip("/")
        self._headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        self._timeout_s = float(timeout_s)
        self._max_retries = max_retries
        self._retry_backoff_s = retry_backoff_s
        self._session: aiohttp.ClientSession | None = None

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers=self._headers,
                timeout=aiohttp.ClientTimeout(total=self._timeout_s),
            )
        return self._session

    async def close(self) -> None:
        """Release the underlying HTTP session."""
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def _post(self, path: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        url = f"{self._base_url}{path}"
        retryable = bool(payload.get("command_id"))

        last_error: Exception | None = None
        for attempt in range(1 + self._max_retries):
            session = await self._ensure_session()
            try:
                async with session.post(url, json=dict(payload)) as response:
                    body = await _response_body(response)
                    if response.status >= 400:
                        detail = _error_detail(body)
                        error = TelnyxApiError(response.status, detail)
                        if response.status not in _RETRYABLE_HTTP_STATUSES:
                            raise error
                        last_error = error
                    else:
                        return body if isinstance(body, dict) else {}
            # A total-timeout ``ClientTimeout`` surfaces as ``TimeoutError``,
            # which is NOT an ``aiohttp.ClientError``; without it the most
            # common transient failure would skip retry/backoff entirely.
            except TimeoutError:
                last_error = TimeoutError(f"Telnyx did not answer within {self._timeout_s:g} s")
            except aiohttp.ClientError as exc:
                last_error = exc

            if attempt < self._max_retries:
                if not retryable:
                    logger.warning(
                        "Telnyx API request failed (%s); not retrying it, "
                        "because Telnyx could carry it out twice",
                        last_error,
                    )
                    break
                delay = min(
                    self._retry_backoff_s * (2**attempt) * random.uniform(0.5, 1.0),
                    _MAX_RETRY_BACKOFF_S,
                )
                logger.warning(
                    "Telnyx API attempt %d/%d failed (%s); retrying in %.1fs",
                    attempt + 1,
                    1 + self._max_retries,
                    last_error,
                    delay,
                )
                await asyncio.sleep(delay)

        assert last_error is not None
        raise last_error

    async def _command(
        self, call_control_id: str, command: str, body: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Send a command for a call.

        It is safe to repeat after an error: Telnyx ignores a ``command_id`` that it knows.
        """
        path = f"/calls/{call_control_id}/actions/{command}"
        return await self._post(path, {"command_id": str(uuid4()), **body})

    async def answer(self, call_control_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Answer an inbound call and attach the bidirectional media stream."""
        return await self._command(call_control_id, "answer", payload)

    async def dial(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Place an outbound call with media-stream parameters."""
        return await self._post("/calls", {"command_id": str(uuid4()), **payload})

    async def hangup(self, call_control_id: str) -> dict[str, Any]:
        """Hang up a live call. A call that is over already is no error."""
        try:
            return await self._command(call_control_id, "hangup", {})
        except TelnyxApiError as exc:
            if exc.status in _CALL_ALREADY_OVER:
                return {}
            raise

    async def transfer(
        self,
        call_control_id: str,
        to: str,
        *,
        from_: str | None = None,
        target_leg_client_state: str | None = None,
    ) -> dict[str, Any]:
        """Transfer a live call to another destination.

        Telnyx repeats ``target_leg_client_state`` in its reports on the new call.
        """
        body: dict[str, Any] = {"to": to}
        if from_:
            body["from"] = from_
        if target_leg_client_state:
            body["target_leg_client_state"] = target_leg_client_state
        return await self._command(call_control_id, "transfer", body)

    async def send_dtmf(self, call_control_id: str, digits: str) -> dict[str, Any]:
        """Send DTMF digits on a live call."""
        return await self._command(call_control_id, "send_dtmf", {"digits": digits})

    async def reject(
        self,
        call_control_id: str,
        cause: Literal[
            "USER_BUSY", "CALL_REJECTED", "NOT_FOUND", "TEMPORARILY_UNAVAILABLE"
        ] = "USER_BUSY",
    ) -> dict[str, Any]:
        """Turn down an incoming call, which the caller hears as a busy line."""
        return await self._command(call_control_id, "reject", {"cause": cause})

    async def send_sms(
        self,
        *,
        to: str,
        from_: str,
        text: str,
        connection_id: str | None = None,
    ) -> dict[str, Any]:
        """Send an SMS via ``POST /v2/messages``."""
        body: dict[str, Any] = {"to": to, "from": from_, "text": text}
        if connection_id:
            body["connection_id"] = connection_id
        return await self._post("/messages", body)


async def _response_body(response: Any) -> Any:
    """Return a parsed JSON body, falling back to raw text.

    Gateways in front of the API answer 5xx with HTML; letting the JSON
    decoder raise there would escape the retry loop and surface a bare
    ``JSONDecodeError`` instead of a retryable :class:`TelnyxApiError`.
    """
    try:
        return await response.json(content_type=None)
    except ValueError:
        # The body is already buffered by the failed decode, so text() reads
        # from cache rather than re-reading the stream.
        return await response.text()


def _error_detail(body: Any) -> str:
    if isinstance(body, dict):
        errors = body.get("errors")
        if isinstance(errors, list) and errors:
            first = errors[0]
            if isinstance(first, dict):
                title = first.get("title") or first.get("detail") or "unknown error"
                code = first.get("code")
                return f"{code}: {title}" if code else str(title)
        return str(body.get("detail") or body)
    return str(body)
