"""Parsing and validation of Twilio Media Streams messages."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from easycat.transports._telephony_media import parse_call_direction

if TYPE_CHECKING:
    from easycat.transports.twilio_media import TwilioTransportConfig

from collections.abc import Callable, Mapping
from typing import Any

from easycat.telephony._stream_tokens import StreamTokenContext
from easycat.telephony.call_identity import CallIdentity
from easycat.transports._telephony_media import parse_wire_int as _parse_twilio_int
from easycat.transports._telephony_media import run_stream_token_validation

logger = logging.getLogger(__name__)

_TWILIO_OUTBOUND_TRACKS = {"outbound", "outbound_track"}
_DEGRADED_TWILIO_SEQUENCE_GAP = "twilio_sequence_gap"
_DEGRADED_TWILIO_TIMESTAMP_GAP = "twilio_timestamp_gap"
_TWILIO_MULAW_BYTES_PER_MS = 8


def _parse_twilio_start_identity(
    start: dict[str, Any],
    call_sid: str | None,
    *,
    excluded_parameter_names: set[str] | None = None,
) -> tuple[CallIdentity, str, str]:
    """Build a CallIdentity from Twilio ``start.customParameters``."""
    params = _custom_parameters(start) or {}
    for name in excluded_parameter_names or set():
        params.pop(name, None)

    direction_raw = _clean_twilio_parameter(_pop_twilio_aliases(params, "Direction", "direction"))
    direction = parse_call_direction(direction_raw)

    from_number = _clean_twilio_parameter(_pop_twilio_aliases(params, "From", "from"))
    to_number = _clean_twilio_parameter(_pop_twilio_aliases(params, "To", "to"))
    if direction == "outbound":
        caller = to_number
        called = from_number
    else:
        caller = from_number
        called = to_number
    display_name = _clean_twilio_parameter(
        _pop_twilio_aliases(params, "CallerName", "caller_name")
    )
    city = _clean_twilio_parameter(_pop_twilio_aliases(params, "FromCity", "from_city"))
    state = _clean_twilio_parameter(_pop_twilio_aliases(params, "FromState", "from_state"))
    zip_code = _clean_twilio_parameter(_pop_twilio_aliases(params, "FromZip", "from_zip"))
    country = _clean_twilio_parameter(_pop_twilio_aliases(params, "FromCountry", "from_country"))

    identity = CallIdentity(
        caller_number=caller,
        called_number=called,
        direction=direction,
        display_name=display_name or None,
        call_sid=call_sid,
        city=city or None,
        state=state or None,
        zip_code=zip_code or None,
        country=country or None,
        custom_fields=params,
    )
    return identity, caller, called


def _pop_twilio_aliases(params: dict[str, str], primary: str, alias: str) -> str:
    primary_value = params.pop(primary, "")
    alias_value = params.pop(alias, "")
    return primary_value or alias_value


def _clean_twilio_parameter(value: Any) -> str:
    """Return a Twilio parameter value, ignoring unsubstituted templates."""
    if value is None:
        return ""
    text = str(value).strip()
    if text.startswith("{{") and text.endswith("}}"):
        return ""
    return text


def _custom_parameters(start: dict[str, Any]) -> dict[str, str] | None:
    """Return the ``<Parameter>`` values as text, or ``None`` when malformed."""
    raw_params = start.get("customParameters") or {}
    if not isinstance(raw_params, dict):
        return None
    parameters: dict[str, str] = {}
    for key, value in raw_params.items():
        if isinstance(key, str) and (
            isinstance(value, str) or (isinstance(value, int) and not isinstance(value, bool))
        ):
            parameters[key] = str(value)
    return parameters


async def _twilio_stream_token_claims(
    start: dict[str, Any],
    config: TwilioTransportConfig,
    *,
    stream_sid: str | None = None,
) -> dict[str, str] | None:
    validator = config.stream_token_validator
    if validator is None:
        return {}
    parameters = _custom_parameters(start)
    if parameters is None:
        return None
    token = parameters.get(config.stream_token_parameter)
    if not isinstance(token, str) or not token:
        return None
    call_sid = start.get("callSid")
    context = StreamTokenContext(
        token=token,
        call_sid=call_sid if isinstance(call_sid, str) else None,
        stream_sid=stream_sid,
        parameters=parameters,
    )
    return await run_stream_token_validation(
        validator=validator,
        context=context,
        token_parameter=config.stream_token_parameter,
        validation_timeout_s=config.stream_token_validation_timeout_s,
        provider="Twilio",
    )


def _twilio_start_stream_sid(
    msg: Mapping[str, Any],
    start: Mapping[str, Any],
) -> tuple[str | None, bool]:
    """Return the canonical stream SID and whether duplicate fields agree."""
    top_stream_sid = msg.get("streamSid")
    top_stream_sid = top_stream_sid if isinstance(top_stream_sid, str) and top_stream_sid else None
    nested_stream_sid = start.get("streamSid")
    nested_stream_sid = (
        nested_stream_sid if isinstance(nested_stream_sid, str) and nested_stream_sid else None
    )
    return top_stream_sid or nested_stream_sid, (
        top_stream_sid is None or nested_stream_sid is None or top_stream_sid == nested_stream_sid
    )


def _mulaw_duration_ms(mulaw_data: bytes) -> int:
    if not mulaw_data:
        return 0
    return max(1, round(len(mulaw_data) / _TWILIO_MULAW_BYTES_PER_MS))


def _observe_twilio_sequence_gap(
    msg: dict[str, Any],
    *,
    previous_sequence: int | None,
    emit_degraded: Callable[..., None],
) -> int | None:
    sequence = _parse_twilio_int(msg.get("sequenceNumber"))
    if sequence is None:
        return None
    if previous_sequence is not None and sequence != previous_sequence + 1:
        emit_degraded(
            _DEGRADED_TWILIO_SEQUENCE_GAP,
            (
                f"streamSid={msg.get('streamSid')!s} expected sequenceNumber "
                f"{previous_sequence + 1}, got {sequence}"
            ),
        )
    return sequence


def _observe_twilio_timestamp_gap(
    media: dict[str, Any],
    *,
    stream_sid: str | None,
    previous_timestamp_ms: int | None,
    previous_duration_ms: int | None,
    emit_degraded: Callable[..., None],
) -> int | None:
    timestamp_ms = _parse_twilio_int(media.get("timestamp"))
    if timestamp_ms is None:
        return None
    if (
        previous_timestamp_ms is not None
        and previous_duration_ms is not None
        and previous_duration_ms > 0
    ):
        expected_timestamp_ms = previous_timestamp_ms + previous_duration_ms
        if timestamp_ms != expected_timestamp_ms:
            emit_degraded(
                _DEGRADED_TWILIO_TIMESTAMP_GAP,
                (
                    f"streamSid={stream_sid!s} expected media timestamp "
                    f"{expected_timestamp_ms}ms, got {timestamp_ms}ms"
                ),
            )
    return timestamp_ms


class _TwilioStreamDiagnostics:
    def __init__(self, emit_degraded: Callable[..., None]) -> None:
        self._emit_degraded = emit_degraded
        self._last_sequence_number: int | None = None
        self._last_media_timestamp_ms: int | None = None
        self._last_media_duration_ms: int | None = None

    def reset(self) -> None:
        self._last_sequence_number = None
        self._last_media_timestamp_ms = None
        self._last_media_duration_ms = None

    def start(self, msg: dict[str, Any]) -> None:
        self.reset()
        self._last_sequence_number = _parse_twilio_int(msg.get("sequenceNumber"))

    def observe_sequence(self, msg: dict[str, Any]) -> None:
        self._last_sequence_number = _observe_twilio_sequence_gap(
            msg,
            previous_sequence=self._last_sequence_number,
            emit_degraded=self._emit_degraded,
        )

    def observe_media_timestamp(
        self,
        media: dict[str, Any],
        *,
        stream_sid: str | None,
        mulaw_data: bytes,
    ) -> None:
        duration_ms = _mulaw_duration_ms(mulaw_data)
        self._last_media_timestamp_ms = _observe_twilio_timestamp_gap(
            media,
            stream_sid=stream_sid,
            previous_timestamp_ms=self._last_media_timestamp_ms,
            previous_duration_ms=self._last_media_duration_ms,
            emit_degraded=self._emit_degraded,
        )
        self._last_media_duration_ms = duration_ms


def _accepted_twilio_media(
    msg: dict[str, Any],
    *,
    active_stream_sid: str | None,
) -> dict[str, Any] | None:
    """Return the Twilio media payload only when the frame belongs to the inbound stream."""
    if active_stream_sid is None:
        logger.debug("Ignoring Twilio media before start")
        return None

    stream_sid = msg.get("streamSid")
    if stream_sid != active_stream_sid:
        logger.debug(
            "Ignoring Twilio media for streamSid=%s while active streamSid=%s",
            stream_sid,
            active_stream_sid,
        )
        return None

    media = msg.get("media", {})
    if not isinstance(media, dict):
        logger.debug("Ignoring Twilio media frame with non-object media payload")
        return None

    track = media.get("track", "")
    if track in _TWILIO_OUTBOUND_TRACKS:
        logger.debug("Ignoring Twilio outbound media track: %s", track)
        return None

    return media


def _is_active_twilio_stream_event(
    msg: dict[str, Any],
    *,
    active_stream_sid: str | None,
    event_name: str,
) -> bool:
    """Return True only when a Twilio control event belongs to the active stream."""
    if active_stream_sid is None:
        logger.debug("Ignoring Twilio %s before start", event_name)
        return False

    stream_sid = msg.get("streamSid")
    if stream_sid != active_stream_sid:
        logger.debug(
            "Ignoring Twilio %s for streamSid=%s while active streamSid=%s",
            event_name,
            stream_sid,
            active_stream_sid,
        )
        return False

    return True
