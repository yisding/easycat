"""Carrier-neutral half of a telephony media-stream protocol.

Twilio Media Streams and Telnyx Call Control wrap different JSON around the
same conversation: a ``start`` frame opens a stream, ``media`` frames carry
audio both ways, and ``stop`` or a dropped socket ends the call.
:class:`TelephonyProtocolMixin` owns that conversation. Carrier modules supply
the wire format, and :mod:`easycat.transports._telephony_lifecycle` supplies
the socket ownership.
"""

from __future__ import annotations

import base64
import json
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, ClassVar, Protocol

import websockets
from websockets.asyncio.server import ServerConnection

from easycat.audio.convert import PCM16StreamResampler
from easycat.audio.format import AudioChunk, AudioFormat
from easycat.events import CallAnswered, EventBus, PlaybackMarkAck
from easycat.transports._telephony_media import (
    StreamTokenValidator,
    call_event_direction,
    decode_telephony_raw,
    emit_call_ended,
    parse_telephony_message,
)

logger = logging.getLogger(__name__)


class TelephonyMediaConfig(Protocol):
    """Settings every carrier transport config provides."""

    host: str
    port: int
    audio_format: AudioFormat
    max_pending_chunks: int
    max_pending_bytes: int
    stream_token_validator: StreamTokenValidator | None
    unsafe_allow_no_auth: bool


@dataclass(frozen=True, slots=True)
class ClaimedCallEnd:
    """What a claimed ``CallEnded`` emit must report for one stopped call.

    Captured synchronously so the emit still describes the call that ended
    even when a replacement ``start`` lands in an ``await`` that runs before
    it (gh 1141).
    """

    call_id: str
    answered_at: float | None
    call_identity: Any | None


class TelephonyProtocolMixin:
    """Inbound routing, call events, and outbound frames for one media stream.

    A carrier mixin implements the hooks under *Carrier hooks* plus its
    ``_MESSAGE_HANDLERS``; a lifecycle base implements those under *Lifecycle
    hooks*, because losing the socket means something different to a listener
    that can accept the next call and to a wrapper around one accepted socket.
    """

    _PROVIDER_LABEL: ClassVar[str]
    _MESSAGE_HANDLERS: ClassVar[dict[str, Any]]

    # Telephony policy: leave EasyCat-side echo cancellation off by default.
    # The PSTN/SIP path handles line echo upstream, and a carrier media stream
    # has no reliable local reference signal for software AEC. Declared
    # explicitly so the choice is intentional, not a getattr fallback.
    default_echo_cancellation_enabled = False
    # The start of the media stream is when the caller can hear the bot, and it is
    # reported as ``CallAnswered``. The greeting waits for that.
    reports_call_answered = True
    # Captured audio is inbound-only: carriers' outbound-track frames are
    # dropped at ingest before they reach STT, so transcripts derived from a
    # telephony transport are safely the far end's speech. Session wiring
    # stamps this label onto STTFinal/STTPartial events that the STT provider
    # leaves unlabeled, letting telephony classifiers (e.g. the outbound
    # voicemail-pickup guard) trust the inbound track in production.
    inbound_stt_track = "inbound"

    # Supplied by the audio-queue base at runtime.
    _emit_degraded: Any
    _record_transport_disconnect: Any
    _enqueue_chunk: Any
    _enqueue_sentinel: Any
    _client_connected: Any
    _easycat_session_id: str | None

    # Set by ``_init_protocol``.
    _config: Any
    _event_bus: EventBus | None
    _audio_format: AudioFormat
    _inbound_resampler: PCM16StreamResampler
    _diagnostics: Any
    _call_identity: Any | None
    _identity_sink: Any
    _answered_at: float | None
    _call_ended_emitted: bool

    def _init_protocol(self, config: TelephonyMediaConfig, event_bus: EventBus | None) -> None:
        """Initialize per-stream state shared by both transport lifecycles.

        Queue/server ownership must be initialized first so ``_emit_degraded``
        is ready for the diagnostics that carrier overrides create.
        """
        self._config = config
        self._event_bus = event_bus
        self._audio_format = config.audio_format
        self._inbound_resampler = PCM16StreamResampler(config.audio_format.sample_rate)
        self._call_identity = None
        self._identity_sink = None
        self._answered_at = None
        self._call_ended_emitted = False

    # ── Lifecycle hooks ───────────────────────────────────────────

    def _current_ws(self) -> ServerConnection | None:
        """Return the active WebSocket connection (or ``None``)."""
        raise NotImplementedError

    def _reset_connection_state(self) -> None:
        """Release socket ownership after the receive loop ends."""
        raise NotImplementedError

    async def _release_closed_peer(self, ws: ServerConnection) -> None:
        """Clear live-client state after a send found *ws* closed.

        Without it ``has_client`` / ``is_connected`` / ``wait_for_client``
        would keep reporting a peer until the receive loop notices.
        """
        raise NotImplementedError

    # ── Carrier hooks ─────────────────────────────────────────────

    def _active_stream(self) -> str | None:
        """Return the carrier's id for the stream in progress."""
        raise NotImplementedError

    def _active_call(self) -> str | None:
        """Return the carrier's id for the call in progress."""
        raise NotImplementedError

    def _forget_stream(self) -> None:
        """Clear the stream id and anything that cannot outlive the stream."""
        raise NotImplementedError

    def _forget_call(self) -> None:
        """Clear the stream and call ids."""
        raise NotImplementedError

    async def _validated_stream_id(
        self,
        msg: dict[str, Any],
        start: dict[str, Any],
    ) -> str | None:
        """Return a start frame's stream id, or reject the frame and return ``None``."""
        raise NotImplementedError

    async def _start_token_claims(
        self,
        start: dict[str, Any],
        stream_id: str,
    ) -> dict[str, str] | None:
        """Validate the stream token; ``None`` means missing or invalid."""
        raise NotImplementedError

    def _begin_stream(self, msg: dict[str, Any], start: dict[str, Any], stream_id: str) -> None:
        """Adopt a validated start frame's ids and reset per-stream state."""
        raise NotImplementedError

    def _parse_start_identity(self, start: dict[str, Any]) -> tuple[Any, str, str]:
        """Return the start frame's ``CallIdentity``, caller number, and called number."""
        raise NotImplementedError

    def _media_frame(self, payload: bytes) -> dict[str, Any]:
        """Wrap wire-encoded audio in the carrier's outbound ``media`` message."""
        raise NotImplementedError

    def _clear_frame(self) -> dict[str, Any]:
        """Return the message that discards audio queued at the carrier."""
        raise NotImplementedError

    async def _expire_pending_marks(self) -> None:
        """Retire marks the carrier may never acknowledge (none by default)."""

    async def send_mark(self, name: str | None = None) -> str:
        """Send a playback-position mark over the wire."""
        raise NotImplementedError

    # ── Read-only accessors ───────────────────────────────────────

    @property
    def request(self) -> Any | None:
        """Accepted media WebSocket handshake request, when available."""
        return getattr(self._current_ws(), "request", None)

    @property
    def call_identity(self) -> Any | None:
        """Latest :class:`CallIdentity` parsed from the carrier's start event."""
        return self._call_identity

    @property
    def transport_kind(self) -> str:
        return "telephony"

    def bind_identity_sink(self, sink: Any) -> None:
        """Register a callback that receives every identity update.

        Used by :func:`easycat.config.create_session` to bridge what the
        ``start`` frame says about the caller (numbers, Twilio
        ``customParameters``, Telnyx ``client_state``) onto the session's
        :attr:`~easycat.session._session.Session.call_identity` without making
        Session depend on the transport directly.
        """
        self._identity_sink = sink

    # ── Receive loop and routing ──────────────────────────────────

    def _owns_connection(self, ws: ServerConnection) -> bool:
        """Whether *ws* may still tear down the single connection slot.

        True when *ws* is the active connection, or when the slot is empty (a
        send-path error already released it and no replacement has claimed
        it).  Callers must re-evaluate this after every ``await`` that can
        suspend across a reconnect (gh 1103).
        """
        current = self._current_ws()
        return current is ws or current is None

    async def _receive_messages(self, ws: ServerConnection) -> None:
        """Drive one receive stream and perform guarded cleanup."""
        label = self._PROVIDER_LABEL
        try:
            async for raw in ws:
                decoded = decode_telephony_raw(raw, provider=label)
                if decoded is not None:
                    await self._handle_message(decoded)
        except websockets.exceptions.ConnectionClosed as exc:
            logger.info("%s media stream disconnected", label)
            if isinstance(exc, websockets.exceptions.ConnectionClosedError):
                self._record_transport_disconnect(f"{label.lower()} stream closed abnormally")
        finally:
            await self._finalize_after_receive(ws)

    async def _finalize_after_receive(self, ws: ServerConnection) -> None:
        """Run the reconnect-race-guarded finally cleanup for a receive driver.

        A newer client owning the slot is left untouched. The guard is
        re-evaluated *after* the awaited ``CallEnded`` emit, not only before
        it.  That emit awaits real subscribers — the journal sink, and
        application ``CallEnded`` handlers that may do network I/O — so a
        carrier reconnect can complete its ``start`` frame during the
        suspension and legitimately claim the slot.  Tearing down
        unconditionally on resume then wiped the *replacement* connection's
        state and enqueued a sentinel against it: every later media frame was
        dropped, ``send_audio`` returned ``False``, its ``receive_audio()``
        ended on a phantom sentinel, and no error was logged.  ``websocket.py``
        is immune only because it re-checks at execution time; this does the
        same (gh 1103).
        """
        if not self._owns_connection(ws):
            return  # A newer client owns the connection -> leave it alone.
        await self._end_call_once()
        if not self._owns_connection(ws):
            return  # A replacement claimed the slot during the awaits above.
        self._flush_inbound_tail()
        self._reset_connection_state()
        self._client_connected.clear()
        self._end_stream()

    async def _handle_message(self, raw: str) -> None:
        """Route one JSON message to the carrier's handler for its event."""
        msg = parse_telephony_message(raw, provider=self._PROVIDER_LABEL)
        if msg is None:
            return
        event = msg.get("event")
        handler = self._MESSAGE_HANDLERS.get(event) if isinstance(event, str) else None
        if handler is None:
            logger.debug("Unknown %s event: %s", self._PROVIDER_LABEL, event)
            return
        await handler(self, msg)

    # ── Stream start ──────────────────────────────────────────────

    def _start_payload(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        start = msg.get("start", {})
        if isinstance(start, dict):
            return start
        logger.debug("Ignoring %s start with non-object payload", self._PROVIDER_LABEL)
        return None

    async def _reject_start(self, reason: str) -> None:
        """Close the socket when a start frame fails validation."""
        logger.warning("Rejecting %s start: %s", self._PROVIDER_LABEL, reason)
        ws = self._current_ws()
        if ws is not None:
            await ws.close(4003, reason)

    async def _authorized_claims(
        self,
        start: dict[str, Any],
        stream_id: str,
    ) -> dict[str, str] | None:
        """Return the stream token's claims, rejecting the start without them."""
        claims = await self._start_token_claims(start, stream_id)
        if claims is None:
            await self._reject_start("Missing or invalid stream token")
        return claims

    async def _handle_start(self, msg: dict[str, Any]) -> None:
        await self._accept_start(msg, token_prevalidated=False)

    async def _accept_start(
        self,
        msg: dict[str, Any],
        *,
        token_prevalidated: bool,
        prevalidated_claims: dict[str, str] | None = None,
    ) -> bool:
        """Apply a staged or live ``start`` frame; return False to reject.

        A :class:`~easycat.events.CallAnswered` event is emitted so observers
        get a consistent inbound + outbound lifecycle.
        """
        start = self._start_payload(msg)
        if start is None:
            return False
        stream_id = await self._validated_stream_id(msg, start)
        if stream_id is None:
            return False
        claims = (
            prevalidated_claims
            if token_prevalidated
            else await self._authorized_claims(start, stream_id)
        )
        if claims is None:
            return False

        self._inbound_resampler.reset()
        self._begin_stream(msg, start, stream_id)
        self._answered_at = time.monotonic()
        self._call_ended_emitted = False
        identity, caller, called = self._parse_start_identity(start)
        if claims:
            identity = replace(identity, custom_fields={**identity.custom_fields, **claims})
        self._publish_identity(identity)
        await self._emit_call_answered(identity)
        logger.info(
            "%s stream started: stream=%s call=%s from=%s to=%s",
            self._PROVIDER_LABEL,
            self._active_stream(),
            self._active_call(),
            caller,
            called,
        )
        return True

    def _publish_identity(self, identity: Any) -> None:
        self._call_identity = identity
        if self._identity_sink is None:
            return
        try:
            self._identity_sink(identity)
        except Exception:
            logger.debug("Identity sink raised on start", exc_info=True)

    async def _emit_call_answered(self, identity: Any) -> None:
        call_id = self._active_call()
        if self._event_bus is None or not call_id:
            return
        await self._event_bus.emit(
            CallAnswered(
                call_sid=call_id,
                answered_by="human",
                session_id=self._easycat_session_id,
                # Marked with the direction parsed from the start frame so the
                # outbound call-state machine does not adopt an inbound call:
                # it would close its classification gate and start its
                # max-duration timer for a call it never placed (gh 1098). An
                # outbound leg streamed here keeps its own lifecycle, and an
                # unknown direction stays None (gh 1157).
                direction=call_event_direction(identity),
            )
        )

    # ── Stream end ────────────────────────────────────────────────

    def _enqueue_pcm(self, pcm_data: bytes) -> None:
        if pcm_data:
            self._enqueue_chunk(
                AudioChunk(data=pcm_data, format=self._audio_format),
                context=self._PROVIDER_LABEL,
            )

    def _flush_inbound_tail(self) -> None:
        """Deliver the audio the resampler was still holding back."""
        self._enqueue_pcm(self._inbound_resampler.finish())

    async def _stop_stream(self) -> None:
        """End the active stream after the carrier's ``stop`` message.

        Mirrors the outbound call manager lifecycle for inbound calls. The
        awaits can suspend long enough for a new start frame to legitimately
        replace this stream (gh 1103), so the stream id is re-checked before
        tearing down instead of wiping the replacement's state.
        """
        stopped = self._active_stream()
        self._flush_inbound_tail()
        await self._end_call_once()
        if self._active_stream() == stopped:
            self._end_stream()

    def _end_stream(self) -> None:
        """Clear the finished stream and end the inbound audio iterator."""
        self._forget_call()
        self._answered_at = None
        self._diagnostics.reset()
        self._enqueue_sentinel()

    def _reset_call_state(self) -> None:
        """Drop everything known about the call when the transport disconnects."""
        self._forget_call()
        self._call_identity = None
        self._answered_at = None
        self._call_ended_emitted = False
        self._diagnostics.reset()
        self._inbound_resampler.reset()

    async def _end_call_once(self) -> None:
        """Retire outstanding marks, then emit the once-only ``CallEnded``.

        The ``CallEnded`` is claimed up front so it still reports *this* call
        even when a replacement lands during the mark expiry (gh 1141).
        """
        claimed = self._claim_call_ended()
        await self._expire_pending_marks()
        await self._emit_claimed_call_ended(claimed)

    def _claim_call_ended(self) -> ClaimedCallEnd | None:
        """Claim the once-only ``CallEnded`` and snapshot what it must report.

        Returns ``None`` when this call already emitted, or when no call id is
        known.

        The claim is synchronous on purpose. Callers that ``await`` before
        emitting would otherwise read a *replacement* call's id on resume, so
        the stopped call's ``CallEnded`` was lost, a bogus one fired for the
        live replacement, and the once-only flag ``_accept_start`` had just
        reset was clobbered, swallowing the replacement's own hangup
        (gh 1141).
        """
        call_id = self._active_call()
        if self._call_ended_emitted or call_id is None:
            return None
        self._call_ended_emitted = True
        return ClaimedCallEnd(
            call_id=call_id,
            answered_at=self._answered_at,
            call_identity=self._call_identity,
        )

    async def _emit_claimed_call_ended(self, claimed: ClaimedCallEnd | None) -> None:
        """Emit the ``CallEnded`` captured by :meth:`_claim_call_ended`."""
        if claimed is None:
            return
        await emit_call_ended(
            self._event_bus,
            call_id=claimed.call_id,
            answered_at=claimed.answered_at,
            call_identity=claimed.call_identity,
            session_id=self._easycat_session_id,
            # Same parsed marker as the CallAnswered emit, taken from the
            # identity captured with the claim so a replacement call cannot
            # relabel it; the outbound machine adopts this hangup only when the
            # start frame did not prove the call inbound (gh 1153, gh 1157).
            direction=call_event_direction(claimed.call_identity),
        )

    # ── Marks ─────────────────────────────────────────────────────

    async def _emit_mark_ack(self, mark_name: str, *, retired: bool = False) -> None:
        if self._event_bus is not None:
            await self._event_bus.emit(
                PlaybackMarkAck(
                    mark_name=mark_name,
                    session_id=self._easycat_session_id,
                    retired=retired,
                )
            )

    async def send_playback_mark(self, name: str | None = None) -> str:
        """Compatibility wrapper for generic playback-mark capability."""
        return await self.send_mark(name=name)

    def _require_stream_for_mark(self) -> None:
        if self._current_ws() is None or self._active_stream() is None:
            label = self._PROVIDER_LABEL
            logger.debug("Cannot send mark: no active %s stream", label)
            raise RuntimeError(f"Cannot send {label} mark without an active stream")

    async def _send_mark_or_raise(self, *frames: Mapping[str, Any]) -> None:
        if not await self._send_frames("send mark", *frames):
            label = self._PROVIDER_LABEL
            raise RuntimeError(f"Cannot send {label} mark: {label} disconnected")

    # ── Outbound frames ───────────────────────────────────────────

    async def _send_frames(self, action: str, *frames: Mapping[str, Any]) -> bool:
        """Send *frames* in order; return False once the peer is gone."""
        ws = self._current_ws()
        if ws is None:
            return False
        try:
            for frame in frames:
                await ws.send(json.dumps(frame))
        except websockets.exceptions.ConnectionClosed:
            logger.debug("Cannot %s: %s disconnected", action, self._PROVIDER_LABEL)
            await self._release_closed_peer(ws)
            return False
        return True

    async def _send_clear_frame(self) -> None:
        """Discard audio queued at the carrier for the active stream."""
        ws = self._current_ws()
        if ws is None or self._active_stream() is None:
            return
        try:
            await ws.send(json.dumps(self._clear_frame()))
        except websockets.exceptions.ConnectionClosed:
            logger.debug("Cannot clear audio: %s disconnected", self._PROVIDER_LABEL)


def encode_media_payload(payload: bytes) -> str:
    """Return the base64 text carriers expect inside a ``media`` message."""
    return base64.b64encode(payload).decode("ascii")
