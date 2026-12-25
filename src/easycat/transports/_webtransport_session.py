"""Stream multiplexing for one WebTransport CONNECT session."""

from __future__ import annotations

import asyncio
import json
import logging
import struct
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from easycat._internal.event_tasks import RuntimeTaskScope
from easycat.audio.convert import PCM16StreamResampler
from easycat.audio.format import AudioChunk, AudioFormat
from easycat.transports.base import (
    _DEGRADED_CONTROL_DECODE_FAILED,
    _DEGRADED_INVALID_SAMPLE_RATE,
    _enqueue_inbound_chunk,
)
from easycat.transports.websocket import _valid_config_sample_rate
from easycat.transports.webtransport_config import _MAX_STREAM_DATA

if TYPE_CHECKING:
    from aioquic.asyncio.protocol import QuicConnectionProtocol
    from aioquic.h3.connection import H3Connection

logger = logging.getLogger(__name__)


# Stream-purpose tags written as the first byte on each client-opened stream.
_TAG_AUDIO = 0x01
_TAG_CONTROL = 0x02

# High-water mark (bytes) on aioquic's *unsent + unacked* per-stream send
# buffer for the server→client audio stream.  ``send_stream_data`` only
# appends to that buffer; bytes leave only as QUIC flow control / congestion
# permit.  A stalled or slow-reading client lets the buffer grow without
# bound, so the outbound writer pauses draining ``_out_queue`` once it crosses
# this mark — restoring ``outbound_max_pending`` as the real memory bound.
# Four windows tolerates a healthy bandwidth-delay product while still capping
# a stalled client at ~256 KiB of buffered TTS.
_OUTBOUND_SEND_BUFFER_HIGH_WATER = 4 * _MAX_STREAM_DATA
# Limit each write handed to aioquic to one stream window.  The writer reserves
# this full amount before dequeuing a fragment, so even an unexpectedly large
# TTS chunk cannot jump the QUIC send buffer past the high-water mark in one
# call to ``send_stream_data``.
_OUTBOUND_SEND_WRITE_MAX_BYTES = _MAX_STREAM_DATA
# Poll interval while waiting for the per-stream send buffer to drain below
# the high-water mark.  Short enough to stay responsive to a recovering
# client; cheap because it only runs while actually backpressured.
_OUTBOUND_BACKPRESSURE_POLL_SEC = 0.05

# DoS bounds on the control framing layer.  A single JSON control frame is
# never larger than a few hundred bytes in practice; capping at 64 KiB lets us
# reject crafted length prefixes (a malicious uint32 can advertise up to 4 GB
# and pin app-side buffers indefinitely while bytes trickle in).
_MAX_CONTROL_FRAME_BYTES = 64 * 1024
_WEBTRANSPORT_WRITER_TASK_NAME = "webtransport_writer"
_WEBTRANSPORT_WRITER_COHORT = "transport-write"

# Cap on the number of streams whose purpose tag has not yet arrived.  A
# malicious client can open many bidi streams and never write the first byte;
# this bounds ``_pending_tags``.  No per-stream byte cap is needed — the tag
# is byte 0, so a stream is dispatched (and forgotten) the instant any byte
# arrives, and a single delivery is already bounded by the QUIC flow-control
# window (``_MAX_STREAM_DATA``).
_MAX_PENDING_TAG_STREAMS = 4

# Cap on the number of classified-but-rejected client streams tracked at
# once (duplicate audio/control streams, or streams with an unknown tag).  A
# rejected id must stay ignored until its QUIC stream FINs — see
# ``_reject_stream`` — so a misbehaving client that opens and abandons many
# such streams could otherwise grow this set without bound.  A legitimate
# client never produces a single rejected stream; a flood is a malicious-peer
# signal, so the session is torn down past this cap (mirrors the poisoned
# control-codec path) rather than silently dropping tracking and reopening
# the misroute the set exists to prevent.
_MAX_REJECTED_STREAMS = 32

# Truncation cap for user-controlled values that end up in log messages.
_LOG_TRUNC = 64

_DEGRADED_CONTROL_CODEC_POISONED = "control_codec_poisoned"
_DEGRADED_REJECTED_STREAM_FLOOD = "rejected_stream_flood"
_DEGRADED_OUTBOUND_WRITER_CRASHED = "outbound_writer_crashed"
_DEGRADED_BARGE_IN_RESET_FAILED = "barge_in_reset_failed"
# Outbound backpressure relies on reading aioquic's private per-stream send
# buffer (``_quic`` / ``_streams`` / ``sender._buffer``). Server startup
# preflights that exact path and refuses to bind when it is incompatible. This
# degraded event remains as defense in depth for directly-constructed sessions
# and unexpected runtime mutation.
_DEGRADED_OUTBOUND_BACKPRESSURE_BLIND = "outbound_backpressure_blind"

# Signature of the per-session degraded-event emitter injected by
# :class:`WebTransportConnectionTransport`.  ``fatal`` marks conditions that
# tore the session down (vs. a recoverable single-frame drop).
_DegradedEmitter = Callable[..., None]


def _read_aioquic_send_buffer(
    quic_protocol: object,
    stream_id: int,
) -> tuple[Any | None, str | None]:
    """Resolve aioquic's private per-stream send buffer.

    The second tuple item is an incompatibility reason. A missing stream is a
    legitimate lifecycle state and returns ``(None, None)``.
    """
    quic = getattr(quic_protocol, "_quic", None)
    if quic is None:
        return None, "QuicConnectionProtocol._quic missing"
    streams = getattr(quic, "_streams", None)
    if not isinstance(streams, dict):
        return None, "QuicConnection._streams missing"
    stream = streams.get(stream_id)
    if stream is None:
        return None, None
    sender = getattr(stream, "sender", None)
    raw_buffer = getattr(sender, "_buffer", None) if sender is not None else None
    if raw_buffer is None:
        return None, "QuicStream.sender._buffer missing"
    try:
        len(raw_buffer)
    except TypeError:
        return None, "QuicStream.sender._buffer is not sized"
    return raw_buffer, None


def _noop_degraded(reason: str, detail: str = "", *, fatal: bool = False) -> None:
    """Default :data:`_DegradedEmitter` — used when no event bus is wired
    (e.g. a directly-constructed session in a unit test)."""


def _trunc_for_log(value: object) -> str:
    """``repr(value)`` truncated to keep adversarial inputs out of large log
    lines.  ``repr`` already escapes control characters, so this only bounds
    size, not content sanitization."""
    s = repr(value)
    return s if len(s) <= _LOG_TRUNC else s[:_LOG_TRUNC] + "...(truncated)"


class _ControlCodec:
    """Length-prefixed (4-byte BE) UTF-8 JSON framing.

    Bounded: a length prefix above ``_MAX_CONTROL_FRAME_BYTES`` poisons the
    codec.  Once poisoned, no further frames are decoded — callers should
    treat a poisoned codec as a malicious peer signal and tear down the
    inbound control stream.
    """

    def __init__(self, on_malformed: Callable[[str], None] = lambda problem: None) -> None:
        self._on_malformed = on_malformed
        self._buf = bytearray()
        self._poisoned = False

    @property
    def poisoned(self) -> bool:
        return self._poisoned

    def feed(self, data: bytes) -> list[dict[str, Any]]:
        if self._poisoned:
            return []
        self._buf.extend(data)
        out: list[dict[str, Any]] = []
        while True:
            if len(self._buf) < 4:
                break
            (length,) = struct.unpack_from(">I", self._buf, 0)
            if length > _MAX_CONTROL_FRAME_BYTES:
                logger.warning(
                    "WebTransport control frame length %d exceeds %d-byte cap — poisoning codec",
                    length,
                    _MAX_CONTROL_FRAME_BYTES,
                )
                self._poisoned = True
                self._buf.clear()
                break
            if len(self._buf) < 4 + length:
                break
            payload = bytes(self._buf[4 : 4 + length])
            del self._buf[: 4 + length]
            try:
                msg = json.loads(payload.decode("utf-8"))
            except (RecursionError, ValueError):
                logger.warning("Ignoring malformed WebTransport control frame")
                self._on_malformed("control frame is not valid JSON")
                continue
            if isinstance(msg, dict):
                out.append(msg)
            else:
                logger.warning("Ignoring non-object WebTransport control frame")
                self._on_malformed("control frame is not a JSON object")
        return out

    @staticmethod
    def encode(msg: dict[str, Any]) -> bytes:
        body = json.dumps(msg, separators=(",", ":")).encode("utf-8")
        return struct.pack(">I", len(body)) + body


class _WebTransportSession:
    """State for one WebTransport CONNECT session.

    Multiplexes audio and control streams on top of an :class:`H3Connection`.
    Inbound bytes are pushed into ``in_queue``; outbound audio chunks are
    pulled from ``out_queue`` by a background writer task.
    """

    def __init__(
        self,
        *,
        h3: H3Connection,
        quic_protocol: QuicConnectionProtocol,
        session_id: int,
        target_sample_rate: int,
        audio_format: AudioFormat,
        in_queue: asyncio.Queue[AudioChunk | None],
        out_queue: asyncio.Queue[AudioChunk | None],
        on_close: asyncio.Event,
        emit_degraded: _DegradedEmitter | None = None,
        writer_tasks: RuntimeTaskScope | None = None,
    ) -> None:
        self._h3 = h3
        # Surfaces drop / poison / abort conditions on the session event bus
        # so they land in the journal (see ``_DEGRADED_*``).  No-op until a
        # bus is wired, so a directly-constructed session stays inert.
        self._emit_degraded: _DegradedEmitter = emit_degraded or _noop_degraded
        self._quic_protocol = quic_protocol
        self._session_id = session_id
        self._target_rate = target_sample_rate
        self._audio_format = audio_format
        # Placeholder until the inline mic-rate header is parsed; never used
        # to wrap audio before then (see ``_handle_audio_bytes``).
        self._inbound_format = audio_format
        # Inbound (mic) audio streams are self-describing: each carries a
        # 4-byte BE sample-rate header right after its tag byte, mirroring
        # the server→client framing.  This removes the cross-stream race
        # where mic PCM overtakes a ``config`` control frame and gets
        # wrapped at the wrong rate.  Parsed once per inbound audio stream;
        # reset when that stream ends so a re-opened one re-reads its header.
        self._inbound_rate: int | None = None
        self._inbound_rate_hdr = bytearray()
        self._inbound_resampler = PCM16StreamResampler(target_sample_rate)
        # Sample rate of the currently-open server→client audio stream, or
        # None when no audio stream is open.  A change opens a fresh stream
        # (see ``_outbound_writer`` / ``_end_audio_stream``).
        self._outbound_rate: int | None = None
        self._in_queue = in_queue
        self._out_queue = out_queue
        self._on_close = on_close
        self._writer_tasks = writer_tasks or RuntimeTaskScope(
            owner_label="webtransport-session-writer",
            member_name=_WEBTRANSPORT_WRITER_TASK_NAME,
            cohort=_WEBTRANSPORT_WRITER_COHORT,
            logger=logger,
            failure_message="WebTransport outbound writer failed",
            drop_if_closed=False,
        )

        # Client-opened stream ids (server reads from these halves).
        self._inbound_audio_stream_id: int | None = None
        self._inbound_control_stream_id: int | None = None
        # Server-initiated stream ids (server writes to these halves; the
        # client demultiplexes via its ``incomingBidirectionalStreams``).
        self._outbound_audio_stream_id: int | None = None
        self._outbound_control_stream_id: int | None = None
        self._control_codec = self._new_control_codec()
        # Streams that opened without delivering their tag byte yet.
        self._pending_tags: set[int] = set()
        # Client stream ids we classified and rejected (duplicate
        # audio/control, or unknown tag).  Their leading tag/header byte was
        # already consumed by the rejecting dispatch, so later chunks must be
        # ignored — not re-dispatched — until the stream FINs.
        self._rejected_stream_ids: set[int] = set()
        self._writer_task: asyncio.Task[None] | None = None
        # Latches once the outbound backpressure probe finds aioquic's private
        # send-buffer accessors missing/renamed, so we emit the degraded signal
        # at most once per session instead of on every poll (see
        # ``_await_outbound_capacity`` / ``_DEGRADED_OUTBOUND_BACKPRESSURE_BLIND``).
        self._backpressure_blind_reported = False

    @property
    def session_id(self) -> int:
        return self._session_id

    def _new_control_codec(self) -> _ControlCodec:
        return _ControlCodec(
            on_malformed=lambda problem: self._emit_degraded(
                _DEGRADED_CONTROL_DECODE_FAILED, problem
            )
        )

    async def start(self) -> None:
        writer_task = self._writer_tasks.create_task(
            self._outbound_writer(),
            task_name="webtransport-outbound-writer",
        )
        assert writer_task is not None
        self._writer_task = writer_task
        self._send_control({"type": "ready"})

    async def stop(self) -> None:
        if self._writer_task is not None and not self._writer_task.done():
            current = asyncio.current_task()
            cancellation_count = current.cancelling() if current is not None else 0
            self._writer_task.cancel()
            try:
                await self._writer_task
            except asyncio.CancelledError:
                if current is not None and current.cancelling() > cancellation_count:
                    raise
            if current is not None and current.cancelling() > cancellation_count:
                raise asyncio.CancelledError
        self._writer_task = None
        self._inbound_resampler.reset()
        await self._writer_tasks.release_standalone_if_empty()

    def handle_stream_data(self, stream_id: int, data: bytes, ended: bool) -> None:
        if stream_id in self._rejected_stream_ids:
            # Already classified and rejected (duplicate audio/control
            # stream, or an unknown tag).  The rejecting dispatch consumed
            # this stream's leading tag/header byte, so routing the
            # remainder back through ``_dispatch_untagged_stream`` could
            # misread a PCM byte that happens to equal 0x01/0x02 as a fresh
            # audio/control header.  Keep ignoring every chunk until FIN.
            pass
        elif stream_id == self._inbound_audio_stream_id:
            self._handle_audio_bytes(data)
        elif stream_id == self._inbound_control_stream_id:
            self._handle_control_bytes(data)
        else:
            self._dispatch_untagged_stream(stream_id, data)

        if ended:
            # A single data stream closing does NOT end the WebTransport
            # session — the session lives as long as the QUIC connection /
            # CONNECT stream.  Tearing the whole session down here would let
            # a client that half-closes just its audio (or control) stream
            # kill an otherwise healthy session.  Session teardown happens in
            # ``connection_lost`` -> ``_mark_connection_lost``.  Here we only
            # release per-stream bookkeeping: drop any pending tag buffer (so
            # a half-tagged client can't pin ``_pending_tags`` entries) and
            # forget the inbound stream id so a re-opened stream is accepted.
            self._pending_tags.discard(stream_id)
            self._rejected_stream_ids.discard(stream_id)
            if stream_id == self._inbound_audio_stream_id:
                tail = self._inbound_resampler.finish()
                if tail:
                    _enqueue_inbound_chunk(
                        self._in_queue,
                        AudioChunk(data=tail, format=self._audio_format),
                        emit_degraded=self._emit_degraded,
                        context="WebTransport",
                    )
                self._inbound_audio_stream_id = None
                # A re-opened audio stream is a fresh, self-describing
                # stream; force its inline rate header to be re-read.
                self._inbound_rate = None
                self._inbound_rate_hdr.clear()
            elif stream_id == self._inbound_control_stream_id:
                self._inbound_control_stream_id = None
                # A control stream that closes mid-frame leaves a partial
                # length/payload in the codec.  A re-opened control stream
                # must start from clean framing state, or its first frame is
                # parsed against the previous stream's stale bytes — silently
                # dropped, or (if the stale prefix decodes to an oversized
                # length) poisoning the codec and tearing the session down.
                self._control_codec = self._new_control_codec()

    def _dispatch_untagged_stream(self, stream_id: int, data: bytes) -> None:
        """Identify a stream by its leading tag byte and route it.

        The purpose tag is always byte 0, so nothing is ever buffered while
        waiting for it — ``_pending_tags`` exists only to count streams whose
        deliveries so far were empty.  As soon as any byte is present the
        stream is dispatched (tag + however much payload arrived in the same
        event) and forgotten.

        The ``_MAX_PENDING_TAG_STREAMS`` cap is applied **only** to zero-byte
        pending streams — exactly the unbounded-growth vector (a client that
        opens many bidi streams and never writes).  A *non-empty* first
        delivery is always dispatched immediately and never refused, so the
        tag byte can never be dropped for a well-behaved client (a per-stream
        byte cap, or refusing a non-empty delivery here, would discard the
        tag with the payload and leave the stream permanently mis-routed).
        A single delivery is itself bounded by the QUIC per-stream
        flow-control window (``_MAX_STREAM_DATA``).
        """
        if not data:
            if (
                stream_id not in self._pending_tags
                and len(self._pending_tags) >= _MAX_PENDING_TAG_STREAMS
            ):
                logger.warning(
                    "Refusing untagged WebTransport stream %d — too many pending",
                    stream_id,
                )
                return
            self._pending_tags.add(stream_id)
            return
        self._pending_tags.discard(stream_id)
        tag, payload = data[0], data[1:]
        if tag == _TAG_AUDIO:
            if self._inbound_audio_stream_id is not None:
                logger.warning(
                    "Ignoring extra audio stream %d (already have %d)",
                    stream_id,
                    self._inbound_audio_stream_id,
                )
                self._reject_stream(stream_id)
                return
            self._inbound_audio_stream_id = stream_id
            if payload:
                self._handle_audio_bytes(payload)
        elif tag == _TAG_CONTROL:
            if self._inbound_control_stream_id is not None:
                logger.warning(
                    "Ignoring extra control stream %d (already have %d)",
                    stream_id,
                    self._inbound_control_stream_id,
                )
                self._reject_stream(stream_id)
                return
            self._inbound_control_stream_id = stream_id
            if payload:
                self._handle_control_bytes(payload)
        else:
            logger.warning("Unknown WebTransport stream tag 0x%02x on %d", tag, stream_id)
            self._reject_stream(stream_id)

    def _reject_stream(self, stream_id: int) -> None:
        """Remember a classified-but-unusable stream so every later chunk on
        it is ignored until it FINs.

        The rejecting branch in :meth:`_dispatch_untagged_stream` has already
        consumed (and discarded) this stream's leading tag/header byte.  Left
        untracked, a later chunk would re-enter ``_dispatch_untagged_stream``
        with the tag gone, so a PCM byte that happens to equal
        ``0x01``/``0x02`` could be misread as a fresh audio/control header —
        accepted as a real stream once the original one has ended.  A
        legitimate client never produces a rejected stream; a flood is a
        malicious-peer signal, so the session is torn down past
        ``_MAX_REJECTED_STREAMS`` (mirrors the poisoned control-codec path)
        rather than silently dropping tracking and reopening that misroute.
        """
        self._rejected_stream_ids.add(stream_id)
        if len(self._rejected_stream_ids) > _MAX_REJECTED_STREAMS and not self._on_close.is_set():
            logger.warning(
                "WebTransport session %d exceeded %d rejected streams — closing",
                self._session_id,
                _MAX_REJECTED_STREAMS,
            )
            self._emit_degraded(
                _DEGRADED_REJECTED_STREAM_FLOOD,
                f"session {self._session_id} exceeded {_MAX_REJECTED_STREAMS} rejected streams",
                fatal=True,
            )
            try:
                self.close_connection(reason="too many rejected streams")
            finally:
                self._on_close.set()

    def _handle_audio_bytes(self, data: bytes) -> None:
        if not data:
            return
        if self._inbound_rate is None:
            # Consume the inline [4-byte BE sample-rate] header that
            # prefixes every client→server audio stream (symmetric with the
            # server→client framing).  It may be split across deliveries.
            self._inbound_rate_hdr.extend(data)
            if len(self._inbound_rate_hdr) < 4:
                return
            (rate,) = struct.unpack_from(">I", self._inbound_rate_hdr, 0)
            pcm = bytes(self._inbound_rate_hdr[4:])
            self._inbound_rate_hdr.clear()
            valid = _valid_config_sample_rate(rate)
            if valid is None:
                logger.warning(
                    "Invalid WebTransport inbound sample rate %s — assuming %d",
                    _trunc_for_log(rate),
                    self._target_rate,
                )
                self._emit_degraded(
                    _DEGRADED_INVALID_SAMPLE_RATE,
                    f"invalid inbound sample_rate {rate}; assuming {self._target_rate}",
                )
                valid = self._target_rate
            self._inbound_rate = valid
            self._inbound_format = AudioFormat(
                sample_rate=valid,
                channels=self._audio_format.channels,
                sample_width=self._audio_format.sample_width,
                encoding=self._audio_format.encoding,
            )
            logger.info("Client WebTransport mic format: %s", self._inbound_format)
            if not pcm:
                return
            data = pcm
        converted = self._inbound_resampler.process(
            data,
            self._inbound_format.sample_rate,
        )
        if converted:
            _enqueue_inbound_chunk(
                self._in_queue,
                AudioChunk(data=converted, format=self._audio_format),
                emit_degraded=self._emit_degraded,
                context="WebTransport",
            )

    def _handle_control_bytes(self, data: bytes) -> None:
        for msg in self._control_codec.feed(data):
            self._handle_control_message(msg)
        if self._control_codec.poisoned and not self._on_close.is_set():
            # An oversized length prefix is a malicious-peer signal.  Honor
            # the codec's documented contract: tear the session down rather
            # than silently swallowing all further control frames. The
            # ``_on_close`` guard keeps queued QUIC events dispatched after
            # the close from re-counting the same incident.
            logger.warning(
                "WebTransport control codec poisoned (oversized frame) — closing session %d",
                self._session_id,
            )
            self._emit_degraded(
                _DEGRADED_CONTROL_CODEC_POISONED,
                f"oversized control frame poisoned session {self._session_id}",
                fatal=True,
            )
            try:
                self.close_connection(reason="control framing violation")
            finally:
                self._on_close.set()

    def _handle_control_message(self, msg: dict[str, Any]) -> None:
        msg_type = msg.get("type")
        if msg_type == "config":
            # The mic sample rate now travels inline on the audio stream
            # (see ``_handle_audio_bytes``) so it can't race this frame on
            # an independent QUIC stream.  ``config`` is still accepted for
            # backward tolerance but no longer drives inbound resampling.
            logger.debug("Client sent WebTransport config: %s", _trunc_for_log(msg))
        elif msg_type in ("start", "stop"):
            logger.debug("Client sent WebTransport %s signal", msg_type)
        else:
            logger.debug("Unknown WebTransport control message type: %s", _trunc_for_log(msg_type))

    def _send_stream_bytes(self, stream_id: int, data: bytes) -> None:
        """Write raw bytes onto a WebTransport stream.

        ``H3Connection.create_webtransport_stream`` emits the
        ``WEBTRANSPORT_STREAM`` frame header; everything after it is opaque
        payload that must go out as plain QUIC stream data.  Using
        ``H3Connection.send_data`` here would wrap the bytes in an HTTP/3
        ``DATA`` frame, which the peer rejects with ``FrameUnexpected`` ("DATA
        frame is not allowed in this state") because no response headers were
        sent on a WebTransport stream.
        """
        quic = getattr(self._quic_protocol, "_quic", None)
        if quic is None:
            return
        quic.send_stream_data(stream_id, data, end_stream=False)

    def _send_control(self, msg: dict[str, Any]) -> None:
        if self._outbound_control_stream_id is None:
            self._outbound_control_stream_id = self._h3.create_webtransport_stream(
                self._session_id
            )
            self._send_stream_bytes(self._outbound_control_stream_id, bytes([_TAG_CONTROL]))
        self._send_stream_bytes(self._outbound_control_stream_id, _ControlCodec.encode(msg))
        self._quic_protocol.transmit()

    def _end_audio_stream(self) -> None:
        """FIN the current server→client audio stream (clean end, keep
        already-buffered bytes flowing).

        Used on a TTS sample-rate change: the old-rate bytes still in flight
        should finish playing, so we don't ``reset`` — we FIN, the client
        drains and closes that reader, and the next chunk opens a fresh,
        self-describing stream carrying the new rate in its header.
        """
        if self._outbound_audio_stream_id is None:
            return
        quic = getattr(self._quic_protocol, "_quic", None)
        if quic is not None:
            try:
                quic.send_stream_data(self._outbound_audio_stream_id, b"", end_stream=True)
                self._quic_protocol.transmit()
            except Exception:
                logger.warning("ending WebTransport audio stream failed", exc_info=True)
        self._outbound_audio_stream_id = None
        self._outbound_rate = None

    def reset_audio_stream(self) -> None:
        """Abort the server→client audio stream so already-buffered bytes are
        discarded (barge-in semantics).

        ``QuicConnection.send_stream_data`` writes into aioquic's per-stream
        buffer immediately; once handed off, bytes are transmitted as flow
        control permits — draining the application queue alone is not
        sufficient to stop the client from hearing the next ~2 s of TTS (the
        ``max_stream_data`` window).  Resetting the stream via the underlying
        :class:`QuicConnection` aborts in-flight bytes and frees the slot;
        the next outbound chunk opens a fresh stream.
        """
        if self._outbound_audio_stream_id is None:
            return
        quic = getattr(self._quic_protocol, "_quic", None)
        if quic is None:
            self._outbound_audio_stream_id = None
            self._outbound_rate = None
            return
        try:
            quic.reset_stream(self._outbound_audio_stream_id, error_code=0)
            self._quic_protocol.transmit()
        except Exception:
            # Promoted from debug to warning: if reset_stream silently fails,
            # the client will keep hearing in-flight TTS after a barge-in.
            logger.warning("reset_stream failed for audio stream", exc_info=True)
            self._emit_degraded(
                _DEGRADED_BARGE_IN_RESET_FAILED,
                "reset_stream failed; client may keep hearing TTS after barge-in",
            )
        finally:
            self._outbound_audio_stream_id = None
            # Next chunk opens a fresh stream; force it to re-emit the inline
            # rate header even if the rate is unchanged.
            self._outbound_rate = None

    def close_connection(self, *, reason: str = "") -> None:
        """Send CONNECTION_CLOSE and tear down the QUIC connection.

        ``QuicConnectionProtocol.close`` flushes the close frame itself.
        """
        self._quic_protocol.close(error_code=0, reason_phrase=reason)

    async def _await_outbound_capacity(self) -> None:
        """Reserve room for one bounded write in the current audio stream.

        ``QuicConnection.send_stream_data`` only appends to that buffer; the
        bytes leave the process only as QUIC flow control / congestion
        permit.  When a client stops reading (or its flow-control window
        closes), nothing drains it, so without this gate the writer would
        keep pulling from ``_out_queue`` and aioquic's unsent buffer — and
        process memory — would grow without bound, defeating
        ``outbound_max_pending``.

        Polling happens here, *before* the queue ``get()`` in
        :meth:`_outbound_writer`, so the documented no-await invariant
        between ``get()`` and ``transmit()`` stays intact: a barge-in
        (:meth:`reset_audio_stream`) still can't race a half-written chunk
        because the writer is parked here, not suspended mid-send.  While we
        wait, ``_out_queue`` fills and ``send_audio`` starts returning False
        — i.e. TTS is dropped under sustained backpressure, which is the
        documented behaviour. There is no public aioquic accessor for
        per-stream buffered bytes, so server startup preflights the private
        ``_quic`` / ``_streams`` / ``sender._buffer`` path before binding. The
        defensive checks here still emit
        ``_DEGRADED_OUTBOUND_BACKPRESSURE_BLIND`` for directly-constructed
        sessions or unexpected runtime mutation.
        """
        while not self._on_close.is_set():
            sid = self._outbound_audio_stream_id
            if sid is None:
                # No outbound audio stream open yet — a legitimate idle state,
                # not an aioquic rename, so don't flag the probe as blind.
                return
            raw_buffer, incompatibility = _read_aioquic_send_buffer(
                self._quic_protocol,
                sid,
            )
            if incompatibility is not None:
                self._report_backpressure_blind(incompatibility)
                return
            if raw_buffer is None:
                # Stream not yet registered or already finished — legitimate.
                return
            # Each queued fragment is at most ``_OUTBOUND_SEND_WRITE_MAX_BYTES``.
            # Leave room for that complete write rather than merely checking
            # whether the buffer has already crossed the high-water mark.  A
            # producer is free to emit arbitrarily large ``AudioChunk``
            # objects, so without this reservation one giant chunk could add
            # megabytes to aioquic in a single call before the next loop gets
            # a chance to apply backpressure.
            if len(raw_buffer) <= (
                _OUTBOUND_SEND_BUFFER_HIGH_WATER - _OUTBOUND_SEND_WRITE_MAX_BYTES
            ):
                return
            await asyncio.sleep(_OUTBOUND_BACKPRESSURE_POLL_SEC)

    def _report_backpressure_blind(self, reason: str) -> None:
        """Emit the backpressure-blind degraded signal at most once per session.

        Server startup rejects known-incompatible aioquic versions before
        binding. This runtime signal is defense in depth for custom
        integrations that construct sessions directly or for an accessor that
        disappears unexpectedly after startup.
        """
        if self._backpressure_blind_reported:
            return
        self._backpressure_blind_reported = True
        logger.warning(
            "WebTransport outbound backpressure probe blind (%s) — send-buffer "
            "high-water gate is a no-op; outbound memory is no longer bounded by "
            "this gate",
            reason,
        )
        self._emit_degraded(
            _DEGRADED_OUTBOUND_BACKPRESSURE_BLIND,
            f"outbound backpressure probe blind: {reason}",
        )

    async def _outbound_writer(self) -> None:
        try:
            while True:
                # Apply QUIC send-capacity backpressure *before* taking the
                # next chunk so a slow/stalled client can't grow memory
                # without bound (see _await_outbound_capacity).
                await self._await_outbound_capacity()
                chunk = await self._out_queue.get()
                if chunk is None:
                    return
                # INVARIANT: there must be no ``await`` between the queue
                # ``get()`` above and the ``transmit()`` below.  ``clear_audio``
                # / ``reset_audio_stream`` run synchronously (no await) and rely
                # on this task always being parked at ``get()`` (or in the
                # capacity gate above) — never suspended mid-send — so a
                # barge-in can't race a half-written audio chunk onto the wire.
                rate = chunk.format.sample_rate
                if self._outbound_audio_stream_id is not None and rate != self._outbound_rate:
                    # TTS sample rate changed mid-session: FIN the current
                    # (old-rate) stream so the client closes that reader, then
                    # fall through to open a fresh stream whose inline header
                    # carries the new rate.  Each audio stream is thus
                    # self-describing and rate-constant for its lifetime.
                    self._end_audio_stream()
                if self._outbound_audio_stream_id is None:
                    self._outbound_audio_stream_id = self._h3.create_webtransport_stream(
                        self._session_id
                    )
                    self._outbound_rate = rate
                    self._send_stream_bytes(
                        self._outbound_audio_stream_id,
                        bytes([_TAG_AUDIO]) + struct.pack(">I", rate),
                    )
                self._send_stream_bytes(self._outbound_audio_stream_id, chunk.data)
                self._quic_protocol.transmit()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("WebTransport outbound writer crashed")
            self._emit_degraded(
                _DEGRADED_OUTBOUND_WRITER_CRASHED,
                f"outbound writer crashed: {type(exc).__name__}",
                fatal=True,
            )
            # Signal session teardown so the owning transport disconnects
            # cleanly instead of wedging with send_audio() still returning
            # True while no bytes ever reach the peer.
            self._on_close.set()
