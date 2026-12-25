"""Wire helpers shared by every telephony media transport.

- JSON message parse/decode with provider-labelled diagnostics,
- the check of one-time stream tokens, and
- the call-event helpers behind ``CallAnswered`` / ``CallEnded``.

The protocol built on them is in
:mod:`easycat.transports._telephony_protocol`, and socket ownership in
:mod:`easycat.transports._telephony_lifecycle`.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Literal, cast

from easycat.events import CallEnded, EventBus
from easycat.telephony.call_identity import CallDirection
from easycat.telephony.stream_tokens import StreamTokenContext

logger = logging.getLogger(__name__)


StreamTokenClaims = Mapping[str, Any]
StreamTokenValidatorResult = bool | StreamTokenClaims | None
StreamTokenValidator = Callable[
    [StreamTokenContext], StreamTokenValidatorResult | Awaitable[StreamTokenValidatorResult]
]


def decode_telephony_raw(raw: str | bytes, *, provider: str) -> str | None:
    """Decode one inbound WebSocket frame to text, dropping non-UTF-8 input."""
    if isinstance(raw, str):
        return raw
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        logger.warning("Ignoring non-UTF-8 %s message", provider)
        return None


def parse_telephony_message(raw: str, *, provider: str) -> dict[str, Any] | None:
    """Parse one telephony WebSocket message and require a JSON object."""
    try:
        msg = json.loads(raw)
    except (RecursionError, ValueError):
        logger.warning("Ignoring invalid JSON from %s", provider)
        return None
    if not isinstance(msg, dict):
        logger.warning("Ignoring non-object JSON from %s", provider)
        return None
    return msg


def parse_wire_int(value: Any) -> int | None:
    """Coerce a wire sequence number or timestamp that may arrive as a string."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return int(value)
        except ValueError:
            return None
    return None


def _coerce_stream_token_claims(result: StreamTokenValidatorResult) -> dict[str, str] | None:
    if isinstance(result, Mapping):
        return {str(key): str(value) for key, value in result.items() if value is not None}
    return {} if bool(result) else None


async def run_stream_token_validation(
    *,
    validator: StreamTokenValidator | None,
    context: StreamTokenContext,
    token_parameter: str,
    validation_timeout_s: float,
    provider: str,
) -> dict[str, str] | None:
    """Invoke a stream-token validator and normalize its result to claims.

    Returns ``{}`` when no validator is configured, ``None`` when validation
    fails, times out, or raises, and otherwise the coerced claims minus the
    token parameter itself.
    """
    if validator is None:
        return {}
    try:
        async with asyncio.timeout(validation_timeout_s):
            if inspect.iscoroutinefunction(validator):
                result = await validator(context)
            else:
                result = await asyncio.to_thread(validator, context)
                if inspect.isawaitable(result):
                    result = await result
        claims = _coerce_stream_token_claims(result)
        if claims is not None:
            claims.pop(token_parameter, None)
        return claims
    except TimeoutError:
        logger.warning("%s stream token validator timed out", provider)
        return None
    except Exception:
        logger.warning("%s stream token validator raised", provider, exc_info=True)
        return None


def parse_call_direction(raw: str) -> CallDirection:
    """Map a carrier or application direction label; blank means inbound."""
    token = raw.strip().lower()
    if token.startswith("outbound"):
        return "outbound"
    if token.startswith("inbound") or not token:
        return "inbound"
    return "unknown"


def call_event_direction(call_identity: Any | None) -> Literal["inbound", "outbound"] | None:
    """Map a parsed ``CallIdentity`` to a call-event ``direction`` marker.

    The media transports serve whichever leg the carrier handed them, so the
    marker on :class:`~easycat.events.CallAnswered` / :class:`~easycat.events.CallEnded`
    follows :attr:`CallIdentity.direction` parsed from the ``start`` frame
    rather than a literal ``"inbound"``. An ``"unknown"`` direction — and an
    identity no ``start`` frame has populated yet — maps to ``None``, which
    :class:`~easycat.telephony.call_state.OutboundCallStateMachine` treats as
    "not provably inbound" and therefore still adopts (gh 1157).
    """
    direction = getattr(call_identity, "direction", None)
    if direction in ("inbound", "outbound"):
        return cast(Literal["inbound", "outbound"], direction)
    return None


async def emit_call_ended(
    event_bus: EventBus | None,
    *,
    call_id: str | None,
    answered_at: float | None,
    call_identity: Any | None,
    session_id: str | None,
    direction: Literal["inbound", "outbound"] | None = None,
) -> None:
    """Emit the once-per-call ``CallEnded`` event when a call id is known.

    ``direction`` mirrors the marker :class:`CallAnswered` already carries
    (gh 1098): the inbound media transports call this helper too, "for a
    consistent inbound + outbound lifecycle", so
    :class:`~easycat.telephony.call_state.OutboundCallStateMachine` needs it
    to tell an inbound call's hangup apart from its own (gh 1153). Callers
    pass :func:`call_event_direction` of the identity they parsed, so an
    outbound leg on a media stream is marked ``"outbound"`` (gh 1157).
    """
    if event_bus is None or call_id is None:
        return
    duration = None
    if answered_at is not None:
        duration = max(0.0, time.monotonic() - answered_at)
    await event_bus.emit(
        CallEnded(
            call_sid=call_id,
            duration_s=duration,
            number=call_identity.caller_number if call_identity is not None else None,
            session_id=session_id,
            direction=direction,
        )
    )


__all__ = [
    "StreamTokenValidator",
    "call_event_direction",
    "decode_telephony_raw",
    "emit_call_ended",
    "parse_call_direction",
    "parse_telephony_message",
    "parse_wire_int",
    "run_stream_token_validation",
]
