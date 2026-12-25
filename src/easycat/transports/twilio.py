"""Twilio Media Streams transport.

Handles Twilio's bidirectional WebSocket protocol for real phone calls.
Converts between Twilio's mulaw 8 kHz format and EasyCat's PCM16 format,
and emits DTMF / control events into the Session event bus.
"""

from __future__ import annotations

import base64
import logging
import warnings
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from http import HTTPStatus
from typing import Any, ClassVar

from websockets.asyncio.server import ServerConnection
from websockets.datastructures import Headers
from websockets.http11 import Request, Response

from easycat._internal.numeric import is_finite_number
from easycat.audio.format import PCM16_MONO_8K, PCM16_MONO_16K, AudioChunk, AudioFormat
from easycat.audio.g711 import (
    _MULAW_DECODE_LUT,
    _MULAW_ENCODE_LUT,
    _mulaw_decode,
    _mulaw_decode_sample,
    _mulaw_encode,
    _mulaw_encode_sample,
    mulaw_to_pcm16,
    pcm16_to_mulaw,
)
from easycat.events import (
    EventBus,
)
from easycat.telephony.dtmf import parse_twilio_dtmf_message
from easycat.telephony.stream_tokens import (
    STREAM_TOKEN_PARAMETER,
    StreamTokenContext,
    StreamTokenStore,
)
from easycat.transports._telephony_lifecycle import (
    TelephonyConnectionTransportBase,
    TelephonyListenerTransportBase,
)
from easycat.transports._telephony_media import (
    StreamTokenValidator,
)
from easycat.transports._telephony_protocol import (
    TelephonyMediaConfig,
    TelephonyProtocolMixin,
    encode_media_payload,
)
from easycat.transports._twilio_dtmf_guard import (
    _RESERVED_MARK_PREFIX,
    TwilioProtectedPlaybackMixin,
)
from easycat.transports._twilio_messages import (
    _accepted_twilio_media,
    _clean_twilio_parameter,
    _is_active_twilio_stream_event,
    _parse_twilio_start_identity,
    _twilio_start_stream_sid,
    _twilio_stream_token_claims,
    _TwilioStreamDiagnostics,
)
from easycat.transports.base import (
    make_version_info,
)
from easycat.transports.limits import DEFAULT_INBOUND_AUDIO_MAX_BYTES

# Shared telephony codecs and stream tokens moved to ``easycat.audio.g711``
# and ``easycat.telephony.stream_tokens``; these names stay importable from here.
__all__ = [
    "STREAM_TOKEN_PARAMETER",
    "TWILIO_STREAM_TOKEN_PARAMETER",
    "_MULAW_DECODE_LUT",
    "_MULAW_ENCODE_LUT",
    "StreamTokenContext",
    "StreamTokenStore",
    "TwilioStreamTokenStore",
    "_mulaw_decode",
    "_mulaw_decode_sample",
    "_mulaw_encode",
    "_mulaw_encode_sample",
    "mulaw_to_pcm16",
    "pcm16_to_mulaw",
]

logger = logging.getLogger(__name__)

# Twilio sends/receives mulaw 8 kHz mono.
MULAW_8K = AudioFormat(sample_rate=8000, channels=1, sample_width=1, encoding="mulaw")
TWILIO_PREFERRED_TTS_OUTPUT_FORMAT = PCM16_MONO_8K
TWILIO_STREAM_TOKEN_PARAMETER = STREAM_TOKEN_PARAMETER

TwilioStreamTokenStore = StreamTokenStore

_MAX_DTMF_ECHO_SUPPRESS_TAIL_MS = 5000


@dataclass
class TwilioTransportConfig:
    """Configuration for :class:`TwilioTransport`."""

    reports_call_answered: ClassVar[bool] = True
    preferred_tts_output_format: ClassVar[AudioFormat] = TWILIO_PREFERRED_TTS_OUTPUT_FORMAT

    host: str = "127.0.0.1"
    port: int = 8766
    audio_format: AudioFormat = field(default_factory=lambda: PCM16_MONO_16K)
    max_pending_chunks: int = 200
    # Legacy validators receive the raw token string. Annotating the accepted
    # parameter as StreamTokenContext explicitly opts into start-frame context.
    stream_token_validator: StreamTokenValidator | None = None
    stream_token_parameter: str = TWILIO_STREAM_TOKEN_PARAMETER
    stream_token_validation_timeout_s: float = 5.0
    unsafe_allow_no_auth: bool = False
    max_pending_bytes: int = DEFAULT_INBOUND_AUDIO_MAX_BYTES
    # In-band DTMF output: drop inbound ``dtmf`` events while EasyCat's own
    # tones play, and for this long afterwards, so line echo of the bot's key
    # presses is never reported as caller input. A real caller key press in
    # that window is dropped too; disable to always deliver inbound DTMF.
    suppress_inbound_dtmf_during_tones: bool = True
    dtmf_echo_suppress_tail_ms: int = 500

    def __post_init__(self) -> None:
        if not self.stream_token_parameter:
            raise ValueError("stream_token_parameter must be non-empty")
        timeout = self.stream_token_validation_timeout_s
        if not is_finite_number(timeout) or timeout <= 0:
            raise ValueError("stream_token_validation_timeout_s must be a positive finite number")
        if not isinstance(self.suppress_inbound_dtmf_during_tones, bool):
            raise TypeError("suppress_inbound_dtmf_during_tones must be a bool")
        tail_ms = self.dtmf_echo_suppress_tail_ms
        if (
            not isinstance(tail_ms, int)
            or isinstance(tail_ms, bool)
            or not 0 <= tail_ms <= _MAX_DTMF_ECHO_SUPPRESS_TAIL_MS
        ):
            raise ValueError(
                "dtmf_echo_suppress_tail_ms must be an int between 0 and "
                f"{_MAX_DTMF_ECHO_SUPPRESS_TAIL_MS}"
            )


def twilio_websocket_signature_process_request(
    auth_token: str,
    websocket_url: str,
) -> Callable[[ServerConnection, Request], Response | None]:
    """Build a handshake hook that authenticates Twilio before session setup.

    Twilio doesn't support query parameters in ``<Stream url>``; custom
    parameters arrive only after the WebSocket upgrade in the ``start`` frame.
    Media Streams does sign the initial handshake with ``X-Twilio-Signature``,
    so validating that header against the exact public ``wss://`` URL is the
    supported pre-upgrade authentication boundary. The existing one-time
    start-frame token remains a second, independent check.
    """
    from easycat.telephony.twiml import validate_twilio_webhook_signature

    def process_request(_ws: ServerConnection, request: Request) -> Response | None:
        signatures = request.headers.get_all("X-Twilio-Signature")
        signature = signatures[0] if len(signatures) == 1 else None
        if validate_twilio_webhook_signature(
            auth_token=auth_token,
            url=websocket_url,
            params=[],
            signature=signature,
        ):
            return None
        body = b"Missing or invalid Twilio signature.\n"
        return Response(
            HTTPStatus.UNAUTHORIZED.value,
            HTTPStatus.UNAUTHORIZED.phrase,
            Headers(
                [
                    ("Content-Type", "text/plain; charset=utf-8"),
                    ("Content-Length", str(len(body))),
                ]
            ),
            body,
        )

    return process_request


class _TwilioProtocolMixin(TwilioProtectedPlaybackMixin, TelephonyProtocolMixin):
    """Twilio Media Streams wire protocol, shared by both transport lifecycles.

    Protected playback for in-band DTMF comes from
    :class:`TwilioProtectedPlaybackMixin`: while a guard is armed,
    ``clear_audio`` is deferred and untagged outbound audio is held.
    """

    _PROVIDER_LABEL = "Twilio"
    # Outbound Twilio media must be 8 kHz mulaw. Ask TTS for 8 kHz PCM16
    # so send_audio only performs the final companding step.
    preferred_tts_output_format: ClassVar[AudioFormat] = TWILIO_PREFERRED_TTS_OUTPUT_FORMAT

    _diagnostics: _TwilioStreamDiagnostics
    _config: TwilioTransportConfig
    _stream_sid: str | None
    _call_sid: str | None
    _mark_counter: int

    def _init_protocol(self, config: TelephonyMediaConfig, event_bus: EventBus | None) -> None:
        super()._init_protocol(config, event_bus)
        self._stream_sid = None
        self._call_sid = None
        self._mark_counter = 0
        self._diagnostics = _TwilioStreamDiagnostics(self._emit_degraded)
        self._init_protected_playback()

    @property
    def stream_sid(self) -> str | None:
        return self._stream_sid

    @property
    def call_sid(self) -> str | None:
        return self._call_sid

    # ── Stream state ──────────────────────────────────────────────

    def _active_stream(self) -> str | None:
        return self._stream_sid

    def _active_call(self) -> str | None:
        return self._call_sid

    def _forget_stream(self) -> None:
        stream_sid = self._stream_sid
        self._stream_sid = None
        if stream_sid is not None:
            self._abort_guards(stream_sid)

    def _forget_call(self) -> None:
        self._forget_stream()
        self._call_sid = None

    def _reset_call_state(self) -> None:
        super()._reset_call_state()
        # Nothing can be acknowledged after a disconnect, so end every guard,
        # including any still keyed to an earlier stream.
        self._abort_guards(None)

    async def _validated_stream_id(
        self,
        msg: dict[str, Any],
        start: dict[str, Any],
    ) -> str | None:
        stream_sid, stream_sid_valid = _twilio_start_stream_sid(msg, start)
        if stream_sid is None:
            await self._reject_start("Missing streamSid")
            return None
        if not stream_sid_valid:
            await self._reject_start("Conflicting streamSid")
            return None
        return stream_sid

    async def _start_token_claims(
        self,
        start: dict[str, Any],
        stream_id: str,
    ) -> dict[str, str] | None:
        return await _twilio_stream_token_claims(start, self._config, stream_sid=stream_id)

    def _begin_stream(self, msg: dict[str, Any], start: dict[str, Any], stream_id: str) -> None:
        if self._stream_sid != stream_id:
            # A replacement stream (gh 1103): the old stream's DTMF guards can
            # never be acknowledged, and its held audio must not leak here.
            self._forget_stream()
        self._stream_sid = stream_id
        self._call_sid = start.get("callSid")
        self._diagnostics.start(msg)

    def _parse_start_identity(self, start: dict[str, Any]) -> tuple[Any, str, str]:
        """Read the caller from the ``<Stream>`` parameters.

        Twilio's Media Streams ``start`` payload carries streamSid /
        callSid plus anything you pass through as ``<Parameter>``
        children of the TwiML ``<Stream>``.  The convention — emitted
        by :func:`twiml_connect_stream` — is to forward actual webhook
        values for ``Direction``, ``From``, ``To``, ``CallerName`` *and*
        Twilio's geographic fields (``FromCity``, ``FromState``,
        ``FromZip``, ``FromCountry``) so the voice pipeline sees who is
        on the far end without a secondary Lookup API round-trip:

        .. code-block:: xml

            <Stream url="wss://…">
              <Parameter name="Direction" value="inbound"/>
              <Parameter name="From" value="+15551234567"/>
              <Parameter name="To" value="+15557654321"/>
              <Parameter name="CallerName" value="Alice Example"/>
              <Parameter name="FromCity" value="SAN FRANCISCO"/>
              <Parameter name="FromState" value="CA"/>
              <Parameter name="FromZip" value="94105"/>
              <Parameter name="FromCountry" value="US"/>
            </Stream>
        """
        return _parse_twilio_start_identity(
            start,
            self._call_sid,
            excluded_parameter_names={self._config.stream_token_parameter},
        )

    # ── Outbound frames ───────────────────────────────────────────

    def _media_frame(self, payload: bytes) -> dict[str, Any]:
        return {
            "event": "media",
            "streamSid": self._stream_sid,
            "media": {"payload": encode_media_payload(payload)},
        }

    def _clear_frame(self) -> dict[str, Any]:
        return {"event": "clear", "streamSid": self._stream_sid}

    async def send_audio(self, chunk: AudioChunk) -> bool:
        """Convert a PCM16 chunk to mulaw 8 kHz and send to Twilio."""
        if self._current_ws() is None or self._stream_sid is None:
            return False
        if not await self._await_protected_hold(chunk):
            return False
        mulaw_data = pcm16_to_mulaw(chunk.data, chunk.format.sample_rate)
        return await self._send_frames("send audio", self._media_frame(mulaw_data))

    async def send_mark(self, name: str | None = None) -> str:
        """Send a ``mark`` message so Twilio acknowledges playback position.

        Returns the mark name used (auto-generated if not provided). Names
        starting with ``easycat_dtmf_`` are reserved for the in-band DTMF
        fence and completion marks and raise :class:`ValueError`: Twilio
        echoes only the name, so such a mark could release a clear guard
        while protected tones are still queued.
        """
        if isinstance(name, str) and name.startswith(_RESERVED_MARK_PREFIX):
            raise ValueError(
                f"Twilio mark names starting with {_RESERVED_MARK_PREFIX!r} are reserved "
                "for in-band DTMF playback"
            )
        return await self._send_mark_frame(name)

    async def _send_mark_frame(self, name: str | None = None) -> str:
        self._require_stream_for_mark()
        if name is None:
            self._mark_counter += 1
            name = f"mark_{self._mark_counter}"
        await self._send_mark_or_raise(
            {"event": "mark", "streamSid": self._stream_sid, "mark": {"name": name}}
        )
        return name

    async def clear_audio(self) -> None:
        """Send a ``clear`` message to discard queued outbound audio on Twilio's side.

        While in-band DTMF tones are protected the clear is deferred until
        their mark is acknowledged. A guard that expires first releases the
        deferred clear at its deadline, and that clear also wipes any tones
        Twilio has not played yet.

        The request is bound to the stream that was active when it began: if
        that stream ends or is replaced while an earlier deferred clear is
        written, the request is dropped instead of clearing the new stream.
        """
        stream_sid = self._stream_sid
        if await self._defer_clear_if_protected():
            return
        if self._stream_sid != stream_sid:
            return
        await self._send_clear_frame()

    # ── Inbound handlers ──────────────────────────────────────────

    async def _handle_connected(self, msg: dict[str, Any]) -> None:
        logger.debug("Twilio connected event: protocol=%s", msg.get("protocol"))

    async def _handle_media(self, msg: dict[str, Any]) -> None:
        """Decode mulaw audio from a ``media`` message and enqueue as PCM16."""
        media = _accepted_twilio_media(msg, active_stream_sid=self._stream_sid)
        if media is None:
            return
        self._diagnostics.observe_sequence(msg)
        payload = media.get("payload", "")
        if not payload:
            return

        try:
            mulaw_data = base64.b64decode(payload, validate=True)
        except Exception:  # noqa: BLE001 intentional boundary or best-effort cleanup
            logger.warning("Ignoring Twilio media frame with invalid base64 payload")
            return
        self._diagnostics.observe_media_timestamp(
            media,
            stream_sid=self._stream_sid,
            mulaw_data=mulaw_data,
        )
        self._enqueue_pcm(self._inbound_resampler.process(_mulaw_decode(mulaw_data), 8000))

    async def _handle_stop(self, msg: dict[str, Any]) -> None:
        if not _is_active_twilio_stream_event(
            msg,
            active_stream_sid=self._stream_sid,
            event_name="stop",
        ):
            return
        self._diagnostics.observe_sequence(msg)
        logger.info("Twilio stream stopped (streamSid=%s)", self._stream_sid)
        await self._stop_stream()

    async def _handle_mark(self, msg: dict[str, Any]) -> None:
        if not _is_active_twilio_stream_event(
            msg,
            active_stream_sid=self._stream_sid,
            event_name="mark",
        ):
            return
        self._diagnostics.observe_sequence(msg)
        mark = msg.get("mark")
        if not isinstance(mark, dict):
            logger.debug("Ignoring Twilio mark with non-object payload")
            return
        mark_name = mark.get("name")
        if not isinstance(mark_name, str) or not mark_name:
            logger.debug("Ignoring Twilio mark with invalid name")
            return
        logger.debug("Twilio mark acknowledged: %s", mark_name)
        # Release a protected-playback guard before awaiting the ack emit so a
        # slow subscriber cannot extend the outbound hold.
        await self._resolve_dtmf_mark(mark_name)
        await self._emit_mark_ack(mark_name)

    async def _handle_dtmf(self, msg: dict[str, Any]) -> None:
        """Emit a DTMF event for the pressed digit."""
        if not _is_active_twilio_stream_event(
            msg,
            active_stream_sid=self._stream_sid,
            event_name="dtmf",
        ):
            return
        self._diagnostics.observe_sequence(msg)
        if await self._suppress_inbound_dtmf():
            # Likely line echo of EasyCat's own in-band tones.
            self._suppressed_inbound_dtmf += 1
            logger.debug("Suppressing inbound Twilio DTMF during in-band tone playback")
            return
        event = parse_twilio_dtmf_message(msg)
        if event is None:
            logger.debug("Ignoring Twilio DTMF with invalid payload")
        elif self._event_bus is not None:
            await self._event_bus.emit(replace(event, session_id=self._easycat_session_id))

    _MessageHandler = Callable[["_TwilioProtocolMixin", dict[str, Any]], Awaitable[None]]
    _MESSAGE_HANDLERS: ClassVar[dict[str, _MessageHandler]] = {
        "connected": _handle_connected,
        "start": TelephonyProtocolMixin._handle_start,
        "media": _handle_media,
        "dtmf": _handle_dtmf,
        "stop": _handle_stop,
        "mark": _handle_mark,
    }


class TwilioTransport(_TwilioProtocolMixin, TelephonyListenerTransportBase):
    """Transport for Twilio Media Streams bidirectional WebSocket.

    Implements the ``Transport`` protocol from :mod:`easycat.providers`.

    Twilio message types handled:
      - ``connected`` — initial connection acknowledgement
      - ``start``     — stream metadata (streamSid, callSid, tracks, etc.)
      - ``media``     — base64-encoded mulaw 8 kHz audio
      - ``stop``      — stream ended
      - ``mark``      — playback mark acknowledgement
      - ``dtmf``      — DTMF digit pressed by caller

    DTMF digits are emitted into the provided ``EventBus`` so downstream
    consumers can handle them.  Audio is converted from mulaw 8 kHz to the internal PCM16
    format (default 16 kHz) on ingest, and back on egress.
    """

    _transport_name = "Twilio"

    def __init__(
        self,
        config: TwilioTransportConfig | None = None,
        event_bus: EventBus | None = None,
    ) -> None:
        super().__init__(config or TwilioTransportConfig(), event_bus)

    def version_info(self) -> dict[str, str]:
        return make_version_info("twilio", "websockets")


class TwilioConnectionTransport(_TwilioProtocolMixin, TelephonyConnectionTransportBase):
    """Twilio Media Streams transport for one accepted WebSocket connection."""

    def __init__(
        self,
        ws: ServerConnection,
        *,
        event_bus: EventBus | None = None,
        config: TwilioTransportConfig | None = None,
    ) -> None:
        super().__init__(ws, config=config or TwilioTransportConfig(), event_bus=event_bus)

    def version_info(self) -> dict[str, str]:
        return make_version_info("twilio-connection", "websockets")


# ── TwiML helpers ─────────────────────────────────────────────────


# Pre-fix values that are not Twilio track tokens; normalized to inbound_track.
_LEGACY_CONNECT_STREAM_TRACKS = frozenset({"both", "inbound"})


def twiml_connect_stream(
    websocket_url: str,
    *,
    track: str | None = "inbound_track",
    status_callback_url: str | None = None,
    parameters: dict[str, str] | None = None,
    stream_token: str | None = None,
    forward_caller_id: bool = False,
) -> str:
    """Generate TwiML ``<Connect><Stream>`` XML for bidirectional streaming.

    Parameters
    ----------
    websocket_url:
        The ``wss://`` URL of the EasyCat Twilio transport server.
    track:
        Twilio ``track`` attribute.  Bidirectional ``<Connect><Stream>`` only
        supports ``inbound_track`` (the default); ``outbound_track`` and
        ``both_tracks`` are valid only for ``<Start><Stream>`` (see
        :func:`twiml_stream`) and raise :class:`ValueError` here.  Pass
        ``None`` to omit the attribute (Twilio then uses ``inbound_track``).
        The legacy values ``"both"`` and ``"inbound"`` are not Twilio tokens;
        they are normalized to ``inbound_track`` with a
        :class:`DeprecationWarning`.
    status_callback_url:
        Optional URL for Twilio to POST call status updates.
    parameters:
        Extra ``<Parameter>`` children to attach to the stream.  Pass
        actual values from the Twilio webhook request, e.g.
        ``{"From": form["From"], "To": form["To"]}``.  Twilio forwards
        generated TwiML parameter values verbatim, so ``"{{From}}"``
        placeholders are not substituted for Python-generated XML.
    stream_token:
        Optional signed one-time token to pass as
        ``EasyCatStreamToken``. Pair this with
        ``TwilioTransportConfig(stream_token_validator=store.consume)``.
    forward_caller_id:
        Kept as a compatibility assertion.  When ``True``, at least one
        caller-ID parameter must be supplied explicitly in ``parameters``;
        no placeholder values are generated.
    """
    from xml.sax.saxutils import quoteattr

    if track in _LEGACY_CONNECT_STREAM_TRACKS:
        warnings.warn(
            f"twiml_connect_stream(track={track!r}) is not a Twilio track value; "
            "using 'inbound_track', the only track bidirectional <Connect><Stream> "
            "supports.",
            DeprecationWarning,
            stacklevel=2,
        )
        track = "inbound_track"
    if track is not None and track != "inbound_track":
        raise ValueError(
            f"Unsupported track {track!r} for <Connect><Stream>; bidirectional "
            "Twilio streams only support 'inbound_track' (or None to omit it). "
            "Use twiml_stream() for <Start><Stream> with outbound_track or both_tracks."
        )
    track_attr = "" if track is None else f" track={quoteattr(track)}"

    status_attr = ""
    if status_callback_url:
        status_attr = f" statusCallback={quoteattr(status_callback_url)}"

    merged: dict[str, str] = dict(parameters or {})
    if stream_token is not None:
        merged[TWILIO_STREAM_TOKEN_PARAMETER] = stream_token
    if forward_caller_id:
        identity_names = {
            "From",
            "To",
            "CallerName",
            "FromCity",
            "FromState",
            "FromZip",
            "FromCountry",
            "from",
            "to",
            "caller_name",
            "from_city",
            "from_state",
            "from_zip",
            "from_country",
        }
        if not any(
            _clean_twilio_parameter(value)
            for name, value in merged.items()
            if name in identity_names
        ):
            raise ValueError(
                "forward_caller_id=True requires explicit caller-ID values in "
                "parameters; Twilio does not substitute {{From}} placeholders "
                "inside generated TwiML."
            )

    if not merged:
        stream = f"    <Stream url={quoteattr(websocket_url)}{track_attr}{status_attr} />"
    else:
        param_lines = "\n".join(
            f"      <Parameter name={quoteattr(str(name))} value={quoteattr(str(value))}/>"
            for name, value in merged.items()
        )
        stream = (
            f"    <Stream url={quoteattr(websocket_url)}{track_attr}{status_attr}>\n"
            f"{param_lines}\n"
            "    </Stream>"
        )

    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<Response>\n"
        "  <Connect>\n"
        f"{stream}\n"
        "  </Connect>\n"
        "</Response>"
    )


def twiml_stream(
    websocket_url: str,
    *,
    track: str = "inbound_track",
    parameters: dict[str, str] | None = None,
    stream_token: str | None = None,
) -> str:
    """Generate TwiML ``<Start><Stream>`` XML for one-way streaming.

    Parameters
    ----------
    websocket_url:
        The ``wss://`` URL of the EasyCat Twilio transport server.
    track:
        Which track to stream (``inbound_track``, ``outbound_track``, or
        ``both_tracks``).
    parameters:
        Extra ``<Parameter>`` children to attach to the stream.
    stream_token:
        Optional signed one-time token to pass as
        ``EasyCatStreamToken``.
    """
    from xml.sax.saxutils import quoteattr

    merged: dict[str, str] = dict(parameters or {})
    if stream_token is not None:
        merged[TWILIO_STREAM_TOKEN_PARAMETER] = stream_token
    if not merged:
        stream = f"    <Stream url={quoteattr(websocket_url)} track={quoteattr(track)} />"
    else:
        param_lines = "\n".join(
            f"      <Parameter name={quoteattr(str(name))} value={quoteattr(str(value))}/>"
            for name, value in merged.items()
        )
        stream = (
            f"    <Stream url={quoteattr(websocket_url)} track={quoteattr(track)}>\n"
            f"{param_lines}\n"
            "    </Stream>"
        )

    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<Response>\n"
        "  <Start>\n"
        f"{stream}\n"
        "  </Start>\n"
        '  <Pause length="60" />\n'
        "</Response>"
    )
