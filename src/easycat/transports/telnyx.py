"""Telnyx Call Control media-streams transport.

Handles Telnyx's bidirectional WebSocket protocol for real phone calls.
Telnyx streams L16 (raw PCM16) at 16 kHz by default — EasyCat's internal bus
format — with PCMU 8 kHz as a configured fallback, and emits DTMF / control
events into the Session event bus.

Authentication rests entirely on a one-time stream token carried in the
``stream_url`` query string and, for incoming calls, bound to the call control id
in the ``start`` frame. Telnyx also signs the WebSocket handshake; this does not
check it.
"""

from __future__ import annotations

import base64
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal

from websockets.asyncio.server import ServerConnection

from easycat._internal.numeric import is_finite_number
from easycat.audio.convert import resample
from easycat.audio.format import PCM16_MONO_8K, PCM16_MONO_16K, AudioChunk, AudioFormat
from easycat.audio.g711 import _mulaw_decode, pcm16_to_mulaw
from easycat.events import (
    DTMF,
    EventBus,
)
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
    parse_wire_int,
)
from easycat.transports._telephony_protocol import (
    TelephonyMediaConfig,
    TelephonyProtocolMixin,
    encode_media_payload,
)
from easycat.transports._telnyx_messages import (
    _accepted_telnyx_media,
    _codec_bytes_per_ms,
    _decode_client_state,
    _is_active_telnyx_stream_event,
    _parse_telnyx_dtmf_digit,
    _parse_telnyx_start_identity,
    _telnyx_stream_id,
    _telnyx_stream_token_claims,
    _TelnyxOutboundCoalescer,
    _TelnyxStreamDiagnostics,
    handshake_stream_token,
)
from easycat.transports.base import (
    make_version_info,
)
from easycat.transports.limits import DEFAULT_INBOUND_AUDIO_MAX_BYTES

logger = logging.getLogger(__name__)

TelnyxCodec = Literal["L16", "PCMU"]
TELNYX_PREFERRED_TTS_OUTPUT_FORMAT = PCM16_MONO_16K
TelnyxStreamTokenStore = StreamTokenStore

_DEGRADED_TELNYX_MEDIA_FORMAT = "telnyx_unsupported_media_format"
_DEGRADED_TELNYX_ERROR = "telnyx_stream_error"

# Error codes from the Telnyx media-streams WebSocket protocol.
_TELNYX_ERROR_RATE_LIMIT = "100005"


_L16_ENCODINGS = {"L16", "PCM16", "PCM_S16LE"}
_L16_SAMPLE_RATES = (8000, 16000, 24000, 48000)
_PCMU_ENCODINGS = {"PCMU", "G711U", "MULAW"}


@dataclass
class TelnyxTransportConfig:
    """Configuration for :class:`TelnyxTransport`.

    The configured bidirectional codec defaults to L16 @ 16 kHz, which matches
    EasyCat's internal ``PCM16_MONO_16K`` bus exactly — no companding, no
    resampling. PCMU @ 8 kHz is a supported fallback. The ``start.media_format``
    frame is authoritative and re-negotiates the decode path per call;
    :attr:`preferred_tts_output_format` is derived per instance from this
    config so TTS output needs only a trivial encode on send.
    """

    reports_call_answered: ClassVar[bool] = True
    call_outlives_stream: ClassVar[bool] = True

    host: str = "127.0.0.1"
    port: int = 8767
    codec: TelnyxCodec = "L16"
    sampling_rate: int = 16000
    send_silence_when_idle: bool = True
    audio_format: AudioFormat = field(default_factory=lambda: PCM16_MONO_16K)
    max_pending_chunks: int = 200
    # Legacy validators receive the raw token string. Annotating the accepted
    # parameter as StreamTokenContext explicitly opts into start-frame context.
    stream_token_validator: StreamTokenValidator | None = None
    stream_token_parameter: str = STREAM_TOKEN_PARAMETER
    stream_token_validation_timeout_s: float = 5.0
    unsafe_allow_no_auth: bool = False
    max_pending_bytes: int = DEFAULT_INBOUND_AUDIO_MAX_BYTES

    def __post_init__(self) -> None:
        if self.codec not in ("L16", "PCMU"):
            raise ValueError("codec must be 'L16' or 'PCMU'")
        if isinstance(self.sampling_rate, bool) or not isinstance(self.sampling_rate, int):
            raise TypeError("sampling_rate must be an integer")
        if self.codec == "PCMU":
            if self.sampling_rate != 8000:
                raise ValueError("PCMU requires sampling_rate=8000")
        elif self.sampling_rate not in _L16_SAMPLE_RATES:
            raise ValueError("sampling_rate must be one of 8000, 16000, 24000, 48000 for L16")
        if self.codec == "L16" and self.audio_format.sample_rate != self.sampling_rate:
            raise ValueError(
                f"L16 transport requires audio_format.sample_rate == {self.sampling_rate}; "
                f"got {self.audio_format.sample_rate}"
            )
        if not self.stream_token_parameter:
            raise ValueError("stream_token_parameter must be non-empty")
        timeout = self.stream_token_validation_timeout_s
        if not is_finite_number(timeout) or timeout <= 0:
            raise ValueError("stream_token_validation_timeout_s must be a positive finite number")

    @property
    def preferred_tts_output_format(self) -> AudioFormat:
        """TTS output contract derived per instance from the configured codec."""
        if self.codec == "PCMU":
            return PCM16_MONO_8K
        return AudioFormat(sample_rate=self.sampling_rate, channels=1, sample_width=2)


class _TelnyxProtocolMixin(TelephonyProtocolMixin):
    """Telnyx media-streams wire protocol, shared by both transport lifecycles.

    The ``start`` frame's ``media_format`` is authoritative: it selects the
    decode path and resizes the outbound coalescer for the negotiated codec.
    """

    _PROVIDER_LABEL = "Telnyx"
    #: Closing the stream does not end the call. That takes a command to Telnyx.
    call_outlives_stream: ClassVar[bool] = True
    # Class-level default for introspection; instances shadow this with the
    # codec-derived format from their config (L16@16k by default, 8k PCMU).
    preferred_tts_output_format: AudioFormat = TELNYX_PREFERRED_TTS_OUTPUT_FORMAT

    _diagnostics: _TelnyxStreamDiagnostics
    _config: TelnyxTransportConfig
    _stream_id: str | None
    _call_control_id: str | None
    _pending_marks: dict[str, None]
    _negotiated_encoding: str
    _negotiated_sample_rate: int
    _coalescer: _TelnyxOutboundCoalescer
    #: The call that Telnyx has said to be over, by stopping its stream.
    ended_call_id: str | None = None

    def _init_protocol(self, config: TelephonyMediaConfig, event_bus: EventBus | None) -> None:
        super()._init_protocol(config, event_bus)
        self._stream_id = None
        self._call_control_id = None
        self._pending_marks = {}
        self._diagnostics = _TelnyxStreamDiagnostics(self._emit_degraded)
        self._negotiated_encoding = self._config.codec
        self._negotiated_sample_rate = config.audio_format.sample_rate
        self.preferred_tts_output_format = self._config.preferred_tts_output_format
        self._resize_coalescer()

    def _resize_coalescer(self) -> None:
        self._coalescer = _TelnyxOutboundCoalescer(
            _codec_bytes_per_ms(self._negotiated_encoding, self._negotiated_sample_rate, 1)
        )

    @property
    def stream_id(self) -> str | None:
        return self._stream_id

    @property
    def call_control_id(self) -> str | None:
        if self._call_control_id is not None:
            return self._call_control_id
        # A connection knows its call before the session has started.
        waiting = getattr(self, "_pending_start_message", None) or {}
        return waiting.get("start", {}).get("call_control_id")

    # ── Stream state ──────────────────────────────────────────────

    def _active_stream(self) -> str | None:
        return self._stream_id

    def _active_call(self) -> str | None:
        return self._call_control_id

    def _forget_stream(self) -> None:
        self._stream_id = None

    def _forget_call(self) -> None:
        self._stream_id = None
        self._call_control_id = None

    def _reset_call_state(self) -> None:
        super()._reset_call_state()
        self._coalescer.reset()

    async def _negotiate_media_format(self, media_format: Any) -> bool:
        """Adopt the authoritative ``start.media_format`` codec path.

        Returns False (after a fatal degradation) for formats EasyCat cannot
        decode — garbage audio must never reach the pipeline.
        """
        if not isinstance(media_format, dict):
            self._emit_degraded(
                _DEGRADED_TELNYX_MEDIA_FORMAT,
                f"start.media_format missing or malformed: {media_format!r}",
                fatal=True,
            )
            return False
        encoding = str(media_format.get("encoding", "")).strip().upper()
        sample_rate = parse_wire_int(media_format.get("sample_rate"))
        channels = parse_wire_int(media_format.get("channels")) or 1
        if encoding in _L16_ENCODINGS:
            sample_rate = sample_rate or 16000
            if sample_rate not in _L16_SAMPLE_RATES:
                self._emit_degraded(
                    _DEGRADED_TELNYX_MEDIA_FORMAT,
                    f"unsupported L16 sample_rate {sample_rate!r}",
                    fatal=True,
                )
                return False
        elif encoding in _PCMU_ENCODINGS:
            encoding = "PCMU"
            sample_rate = 8000
        else:
            self._emit_degraded(
                _DEGRADED_TELNYX_MEDIA_FORMAT,
                f"unsupported media_format.encoding {encoding!r}",
                fatal=True,
            )
            return False
        if channels != 1:
            self._emit_degraded(
                _DEGRADED_TELNYX_MEDIA_FORMAT,
                f"unsupported channel count {channels}; mono required",
                fatal=True,
            )
            return False
        self._negotiated_encoding = encoding
        self._negotiated_sample_rate = sample_rate
        # Outbound frame bounds are sized by the wire codec; a start frame
        # that negotiates away from the configured codec must resize the
        # coalescer or a full L16-sized frame becomes ~400 ms of PCMU audio.
        self._resize_coalescer()
        return True

    async def _validated_stream_id(
        self,
        msg: dict[str, Any],
        start: dict[str, Any],
    ) -> str | None:
        stream_id = _telnyx_stream_id(msg, start)
        call_control_id = start.get("call_control_id")
        if not stream_id:
            await self._reject_start("Missing stream_id")
            return None
        if not isinstance(call_control_id, str) or not call_control_id:
            await self._reject_start("Missing call_control_id")
            return None
        if not await self._negotiate_media_format(start.get("media_format")):
            await self._reject_start("Unsupported media format")
            return None
        return stream_id

    async def _start_token_claims(
        self,
        start: dict[str, Any],
        stream_id: str,
    ) -> dict[str, str] | None:
        return await _telnyx_stream_token_claims(
            token=handshake_stream_token(
                self._current_ws(),
                parameter=self._config.stream_token_parameter,
            ),
            call_control_id=start["call_control_id"],
            stream_id=stream_id,
            config=self._config,
        )

    def _begin_stream(self, msg: dict[str, Any], start: dict[str, Any], stream_id: str) -> None:
        self._stream_id = stream_id
        self._call_control_id = start["call_control_id"]
        self._pending_marks = {}
        self._diagnostics.reset()
        logger.debug(
            "Telnyx media format: encoding=%s rate=%d",
            self._negotiated_encoding,
            self._negotiated_sample_rate,
        )

    def _parse_start_identity(self, start: dict[str, Any]) -> Any:
        return _parse_telnyx_start_identity(
            start,
            self._call_control_id,
            _decode_client_state(start.get("client_state")),
        )

    # ── Outbound frames ───────────────────────────────────────────

    def _media_frame(self, payload: bytes) -> dict[str, Any]:
        return {"event": "media", "media": {"payload": encode_media_payload(payload)}}

    def _clear_frame(self) -> dict[str, Any]:
        return {"event": "clear", "stream_id": self._stream_id}

    def _encode_outbound(self, chunk: AudioChunk) -> bytes:
        """Encode one PCM16 chunk into the negotiated wire codec."""
        if self._negotiated_encoding == "PCMU":
            return pcm16_to_mulaw(chunk.data, chunk.format.sample_rate)
        if chunk.format.sample_rate != self._negotiated_sample_rate:
            return resample(
                chunk.data,
                chunk.format.sample_rate,
                self._negotiated_sample_rate,
            )
        return chunk.data

    async def send_audio(self, chunk: AudioChunk) -> bool:
        """Encode a PCM16 chunk to the negotiated codec and send to Telnyx."""
        if self._current_ws() is None or self._stream_id is None:
            return False
        frames = self._coalescer.append(self._encode_outbound(chunk))
        if not frames:
            return True
        return await self._send_frames("send audio", *map(self._media_frame, frames))

    async def send_mark(self, name: str | None = None) -> str:
        """Send a ``mark`` message so Telnyx acknowledges playback position.

        Any coalesced audio is flushed first so mark ordering matches the
        application's speak/mark sequencing.
        """
        self._require_stream_for_mark()
        if name is None:
            name = f"mark_{len(self._pending_marks) + 1}_{int(time.monotonic() * 1000) % 10_000}"
            while name in self._pending_marks:
                name = f"{name}_"

        tail = self._coalescer.flush()
        frames = [] if tail is None else [self._media_frame(tail)]
        # Telnyx can acknowledge the mark before the send returns.
        self._pending_marks[name] = None
        try:
            await self._send_mark_or_raise(*frames, {"event": "mark", "mark": {"name": name}})
        except BaseException:
            self._pending_marks.pop(name, None)
            raise
        return name

    async def clear_audio(self) -> None:
        """Flush queued playback and expire outstanding marks locally.

        Telnyx may or may not echo marks queued before a ``clear``; expiring
        them here keeps barge-in bookkeeping correct either way.
        """
        if self._current_ws() is None or self._stream_id is None:
            return
        self._coalescer.reset()
        await self._send_clear_frame()
        await self._expire_pending_marks()

    # ── Inbound handlers ──────────────────────────────────────────

    async def _handle_connected(self, msg: dict[str, Any]) -> None:
        logger.debug("Telnyx connected event")

    def _decode_inbound_payload(self, payload: bytes) -> bytes | None:
        """Decode one inbound media payload into PCM16 at the negotiated rate."""
        if self._negotiated_encoding == "PCMU":
            return _mulaw_decode(payload)
        if len(payload) % 2 != 0:
            self._emit_degraded(_DEGRADED_TELNYX_ERROR, "dropped L16 frame with odd byte count")
            return None
        return payload

    async def _handle_media(self, msg: dict[str, Any]) -> None:
        """Decode one ``media`` frame and enqueue as internal-format PCM16."""
        self._diagnostics.observe_media(msg)
        media = _accepted_telnyx_media(msg, active_stream_id=self._stream_id)
        if media is None:
            return
        payload_text = media.get("payload", "")
        if not isinstance(payload_text, str) or not payload_text:
            return

        try:
            payload = base64.b64decode(payload_text, validate=True)
        except Exception:  # noqa: BLE001 intentional boundary or best-effort cleanup
            logger.warning("Ignoring Telnyx media frame with invalid base64 payload")
            self._emit_degraded(_DEGRADED_TELNYX_ERROR, "invalid base64 media payload")
            return
        pcm_data = self._decode_inbound_payload(payload)
        if not pcm_data:
            return
        self._enqueue_pcm(self._inbound_resampler.process(pcm_data, self._negotiated_sample_rate))

    async def _handle_stop(self, msg: dict[str, Any]) -> None:
        if not _is_active_telnyx_stream_event(
            msg,
            active_stream_id=self._stream_id,
            event_name="stop",
        ):
            return
        self.ended_call_id = self._call_control_id
        logger.info("Telnyx stream stopped (stream_id=%s)", self._stream_id)
        await self._stop_stream()

    async def _handle_mark(self, msg: dict[str, Any]) -> None:
        if not _is_active_telnyx_stream_event(
            msg,
            active_stream_id=self._stream_id,
            event_name="mark",
        ):
            return
        mark = msg.get("mark")
        if not isinstance(mark, dict):
            logger.debug("Ignoring Telnyx mark with non-object payload")
            return
        mark_name = mark.get("name")
        if not isinstance(mark_name, str) or not mark_name:
            logger.debug("Ignoring Telnyx mark with invalid name")
            return
        if mark_name not in self._pending_marks:
            logger.debug("Ignoring Telnyx mark that is not outstanding: %s", mark_name)
            return
        del self._pending_marks[mark_name]
        logger.debug("Telnyx mark acknowledged: %s", mark_name)
        await self._emit_mark_ack(mark_name)

    async def _expire_pending_marks(self) -> None:
        """Retire outstanding marks locally after a clear/stop/close.

        Telnyx under-documents whether queued marks echo after ``clear``;
        playback bookkeeping must not depend on it. Expiring locally keeps
        barge-in tracking correct even if acks never arrive. Each expired mark
        is emitted with ``retired=True``: no far-end response proves the audio
        before it was played.
        """
        if not self._pending_marks:
            return
        expired = list(self._pending_marks)
        self._pending_marks.clear()
        for mark_name in expired:
            await self._emit_mark_ack(mark_name, retired=True)

    async def _handle_dtmf(self, msg: dict[str, Any]) -> None:
        """Emit a DTMF event for the pressed digit."""
        if not _is_active_telnyx_stream_event(
            msg,
            active_stream_id=self._stream_id,
            event_name="dtmf",
        ):
            return
        digit = _parse_telnyx_dtmf_digit(msg)
        if digit is None:
            logger.debug("Ignoring Telnyx DTMF with invalid payload")
            return
        if self._event_bus is not None:
            await self._event_bus.emit(DTMF(digit=digit, session_id=self._easycat_session_id))

    async def _handle_error(self, msg: dict[str, Any]) -> None:
        """Map a Telnyx protocol error onto diagnostics; violations are fatal."""
        error = msg.get("payload")
        error = error if isinstance(error, dict) else {}
        code = str(error.get("code", ""))
        texts = (str(error.get(key) or "") for key in ("title", "detail"))
        reason_detail = f"code={code} {': '.join(filter(None, texts))}".strip()
        if code == _TELNYX_ERROR_RATE_LIMIT:
            logger.warning("Telnyx media send rate limited: %s", reason_detail)
            self._emit_degraded(_DEGRADED_TELNYX_ERROR, f"rate limited: {reason_detail}")
            return
        logger.warning("Telnyx stream error: %s", reason_detail)
        self._emit_degraded(_DEGRADED_TELNYX_ERROR, reason_detail, fatal=True)

    _MessageHandler = Callable[["_TelnyxProtocolMixin", dict[str, Any]], Awaitable[None]]
    _MESSAGE_HANDLERS: ClassVar[dict[str, _MessageHandler]] = {
        "connected": _handle_connected,
        "start": TelephonyProtocolMixin._handle_start,
        "media": _handle_media,
        "dtmf": _handle_dtmf,
        "stop": _handle_stop,
        "mark": _handle_mark,
        "error": _handle_error,
    }


class TelnyxTransport(_TelnyxProtocolMixin, TelephonyListenerTransportBase):
    """Transport for Telnyx Call Control bidirectional media streaming.

    Implements the ``Transport`` protocol from :mod:`easycat.providers`.

    Telnyx message types handled:
      - ``connected`` — initial connection acknowledgement
      - ``start``     — stream metadata (stream_id, call_control_id,
                        authoritative ``media_format``, numbers, client_state)
      - ``media``     — base64-encoded L16 / PCMU audio frames
      - ``stop``      — stream ended
      - ``mark``      — playback mark acknowledgement
      - ``dtmf``      — DTMF digit pressed by caller
      - ``error``     — protocol error (rate limiting is non-fatal)

    A non-loopback bind requires a ``stream_token_validator`` (the one-time
    token minted into the answer / dial ``stream_url``) unless
    ``unsafe_allow_no_auth`` is set explicitly.
    """

    _transport_name = "Telnyx"

    def __init__(
        self,
        config: TelnyxTransportConfig | None = None,
        event_bus: EventBus | None = None,
    ) -> None:
        super().__init__(config or TelnyxTransportConfig(), event_bus)

    def version_info(self) -> dict[str, str]:
        return make_version_info("telnyx", "websockets")


class TelnyxConnectionTransport(_TelnyxProtocolMixin, TelephonyConnectionTransportBase):
    """Telnyx media transport for one accepted WebSocket connection.

    Used by the multi-call telephony server: the HTTP webhook listener mints a
    one-time stream token, answers via Call Control, and hands the accepted
    media socket to this class. ``wait_for_start()`` consumes the handshake
    stream token before a Session is compiled; ``connect()`` replays the
    stored start frame transactionally with rollback on failure.
    """

    def __init__(
        self,
        ws: ServerConnection,
        *,
        event_bus: EventBus | None = None,
        config: TelnyxTransportConfig | None = None,
    ) -> None:
        super().__init__(ws, config=config or TelnyxTransportConfig(), event_bus=event_bus)

    def version_info(self) -> dict[str, str]:
        return make_version_info("telnyx-connection", "websockets")


__all__ = [
    "STREAM_TOKEN_PARAMETER",
    "TELNYX_PREFERRED_TTS_OUTPUT_FORMAT",
    "StreamTokenContext",
    "StreamTokenStore",
    "TelnyxCodec",
    "TelnyxConnectionTransport",
    "TelnyxStreamTokenStore",
    "TelnyxTransport",
    "TelnyxTransportConfig",
    "handshake_stream_token",
]
