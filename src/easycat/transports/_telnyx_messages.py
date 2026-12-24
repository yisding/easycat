"""Parsing, validation, and framing of Telnyx media-stream messages."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from easycat.transports._telephony_media import parse_call_direction

if TYPE_CHECKING:
    from easycat.transports.telnyx_media import TelnyxTransportConfig

import base64
import json
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import parse_qs, urlsplit

from websockets.asyncio.server import ServerConnection

from easycat.telephony._stream_tokens import StreamTokenContext
from easycat.telephony.call_identity import CallIdentity
from easycat.telephony.dtmf import VALID_DTMF_DIGITS
from easycat.transports._telephony_media import parse_wire_int as _parse_telnyx_int
from easycat.transports._telephony_media import run_stream_token_validation

logger = logging.getLogger(__name__)

_DEGRADED_TELNYX_SEQUENCE_GAP = "telnyx_sequence_gap"

# Outbound media coalescing bounds. Telnyx rate-limits tiny sends (error
# 100005), and huge sends defeat ``clear``-based barge-in, so frames are
# flushed between ~20 ms (minimum) and ~100 ms (hard cap) of audio.
_MIN_FLUSH_MS = 20
_MAX_FLUSH_MS = 100

_TELNYX_INBOUND_TRACKS = {"inbound", "inbound_track"}


def _codec_bytes_per_ms(encoding: str, sample_rate: int, channels: int) -> int:
    """Return wire bytes per millisecond for one negotiated media format."""
    sample_width = 1 if encoding.upper() == "PCMU" else 2
    return max(1, sample_width * max(1, channels) * max(1, sample_rate) // 1000)


def handshake_stream_token(ws: ServerConnection | None, *, parameter: str) -> str | None:
    """Extract the one-time stream token from the handshake query string.

    Telnyx does not sign the media WebSocket handshake; the answer/dial
    command embeds the one-time token in the ``stream_url`` it dials, so the
    upgrade request's query string is the only transport for it.
    """
    request = getattr(ws, "request", None) if ws is not None else None
    raw_path = getattr(request, "path", None)
    if not isinstance(raw_path, str) or not raw_path:
        return None
    try:
        query = parse_qs(urlsplit(raw_path).query, keep_blank_values=True)
    except ValueError:
        return None
    values = query.get(parameter)
    if values and isinstance(values[0], str) and values[0]:
        return values[0]
    return None


async def _telnyx_stream_token_claims(
    *,
    token: str | None,
    call_control_id: str | None,
    stream_id: str | None,
    config: TelnyxTransportConfig,
) -> dict[str, str] | None:
    validator = config.stream_token_validator
    if validator is None:
        return {}
    if not token:
        return None
    context = StreamTokenContext(
        token=token,
        call_sid=call_control_id,
        stream_sid=stream_id,
        parameters={},
    )
    return await run_stream_token_validation(
        validator=validator,
        context=context,
        token_parameter=config.stream_token_parameter,
        validation_timeout_s=config.stream_token_validation_timeout_s,
        provider="Telnyx",
    )


def _decode_client_state(raw: Any) -> dict[str, str]:
    """Best-effort decode the base64 ``client_state`` blob we minted server-side."""
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        decoded = json.loads(base64.b64decode(raw, validate=True).decode("utf-8"))
    except Exception:  # noqa: BLE001 intentional boundary or best-effort cleanup
        return {}
    if not isinstance(decoded, dict):
        return {}
    return {
        str(key): str(value)
        for key, value in decoded.items()
        if isinstance(value, str | int) and not isinstance(value, bool)
    }


def _clean_telnyx_number(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    return ""


def _parse_telnyx_start_identity(
    start: dict[str, Any],
    call_control_id: str | None,
    client_state_fields: Mapping[str, str],
) -> tuple[CallIdentity, str, str]:
    """Build a :class:`CallIdentity` from a Telnyx ``start`` frame.

    Caller/called numbers come from the start frame; direction comes from the
    ``client_state`` blob embedded by our answer/dial commands (defaulting to
    inbound). Remaining client-state fields survive as custom fields.
    """
    fields = dict(client_state_fields)
    direction = parse_call_direction(str(fields.pop("direction", "")))
    caller = _clean_telnyx_number(start.get("from")) or fields.pop("from_", "")
    called = _clean_telnyx_number(start.get("to")) or fields.pop("to", "")
    if direction == "outbound":
        caller, called = called, caller

    identity = CallIdentity(
        caller_number=caller,
        called_number=called,
        direction=direction,
        display_name=None,
        call_sid=call_control_id,
        custom_fields=fields,
    )
    return identity, caller, called


def _telnyx_sequence_number(
    message: Mapping[str, Any],
    nested: Mapping[str, Any] | None = None,
) -> int | None:
    """Return a frame's ``sequence_number``, top-level first.

    Telnyx carries ``sequence_number`` beside ``event`` on the message itself
    (like Twilio's ``sequenceNumber``); the nested payload is accepted as a
    fallback so either placement drives gap detection.
    """
    sequence = _parse_telnyx_int(message.get("sequence_number"))
    if sequence is None and nested is not None:
        sequence = _parse_telnyx_int(nested.get("sequence_number"))
    return sequence


def _telnyx_stream_id(
    message: Mapping[str, Any],
    nested: Mapping[str, Any] | None = None,
) -> str | None:
    """Return a frame's ``stream_id``, accepting either placement.

    Telnyx sends ``stream_id`` as a sibling of ``event``; the nested payload
    is checked as well so both shapes resolve to the same stream identity.
    """
    for source in (message, nested):
        if source is None:
            continue
        value = source.get("stream_id")
        if isinstance(value, str) and value:
            return value
    return None


class _TelnyxStreamDiagnostics:
    """Sequence-gap detection across the negotiated stream.

    Gaps are reported as degraded events but audio is never re-requested or
    buffered for replay. This is intentional: in real-time voice, stale media
    is worthless by the time it could be recovered, and holding the pipeline
    to resync would add latency that compounds with every subsequent gap.
    Downstream consumers (session metrics, journaling) decide whether a gap
    rate warrants operator attention.
    """

    def __init__(self, emit_degraded: Callable[..., None]) -> None:
        self._emit_degraded = emit_degraded
        self._last_sequence_number: int | None = None

    def reset(self) -> None:
        self._last_sequence_number = None

    def start(self, message: Mapping[str, Any], nested: Mapping[str, Any] | None = None) -> None:
        self.reset()
        self._last_sequence_number = _telnyx_sequence_number(message, nested)

    def observe(
        self,
        message: Mapping[str, Any],
        nested: Mapping[str, Any] | None = None,
    ) -> None:
        sequence = _telnyx_sequence_number(message, nested)
        if sequence is None:
            return
        previous = self._last_sequence_number
        if previous is not None and sequence != previous + 1:
            self._emit_degraded(
                _DEGRADED_TELNYX_SEQUENCE_GAP,
                f"expected sequence_number {previous + 1}, got {sequence}",
            )
        self._last_sequence_number = sequence


def _accepted_telnyx_media(
    msg: dict[str, Any],
    *,
    active_stream_id: str | None,
) -> dict[str, Any] | None:
    """Return the Telnyx media payload only when the frame belongs to the active stream."""
    if active_stream_id is None:
        logger.debug("Ignoring Telnyx media before start")
        return None

    media = msg.get("media", {})
    if not isinstance(media, dict):
        logger.debug("Ignoring Telnyx media frame with non-object media payload")
        return None

    track = str(media.get("track", "")).strip().lower()
    if not track or track in _TELNYX_INBOUND_TRACKS:
        # One bidirectional stream per call; untagged frames are inbound.
        return media
    logger.debug("Ignoring Telnyx non-inbound media track: %s", track)
    return None


def _is_active_telnyx_stream_event(
    msg: dict[str, Any],
    *,
    active_stream_id: str | None,
    event_name: str,
) -> bool:
    """Return True only when a Telnyx control event belongs to the active stream."""
    if active_stream_id is None:
        logger.debug("Ignoring Telnyx %s before start", event_name)
        return False
    nested = msg.get(event_name)
    stream_id = _telnyx_stream_id(msg, nested if isinstance(nested, dict) else None)
    if stream_id is not None and stream_id != active_stream_id:
        logger.debug(
            "Ignoring Telnyx %s for stream_id=%s while active stream_id=%s",
            event_name,
            stream_id,
            active_stream_id,
        )
        return False
    return True


def _parse_telnyx_dtmf_digit(msg: dict[str, Any]) -> str | None:
    nested = msg.get("dtmf")
    if not isinstance(nested, dict):
        return None
    digit = nested.get("digit")
    if not isinstance(digit, str) or len(digit) != 1:
        return None
    digit = digit.upper()
    if digit not in VALID_DTMF_DIGITS:
        return None
    return digit


class _TelnyxOutboundCoalescer:
    """Buffer outbound encoded audio into ~20–100 ms media frames.

    Telnyx rate-limits tiny sends (error 100005), and oversized sends delay
    ``clear``-based barge-in cutoff, so encoded audio accumulates here until
    at least ~20 ms is pending and never exceeds ~100 ms per wire frame.
    """

    def __init__(self, bytes_per_ms: int) -> None:
        self._min_flush_bytes = max(1, bytes_per_ms * _MIN_FLUSH_MS)
        self._max_flush_bytes = max(self._min_flush_bytes, bytes_per_ms * _MAX_FLUSH_MS)
        self._buffer = bytearray()

    def append(self, data: bytes) -> list[bytes]:
        """Append encoded audio; return any frames ready to send.

        Anything at or above the ~20 ms minimum ships immediately (capped at
        ~100 ms per wire frame); holding out for a full max-sized frame would
        add up to ~100 ms to the start of every utterance.
        """
        self._buffer.extend(data)
        frames: list[bytes] = []
        while len(self._buffer) >= self._min_flush_bytes:
            size = min(len(self._buffer), self._max_flush_bytes)
            frames.append(bytes(self._buffer[:size]))
            del self._buffer[:size]
        return frames

    def flush(self) -> bytes | None:
        """Return buffered audio even below a full frame, or ``None``."""
        if not self._buffer:
            return None
        frame = bytes(self._buffer)
        self._buffer.clear()
        return frame

    def reset(self) -> None:
        self._buffer.clear()
