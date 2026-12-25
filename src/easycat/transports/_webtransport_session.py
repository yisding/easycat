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

# How many bytes aioquic may hold for the audio stream before the writer waits (see
# ``_await_outbound_capacity``). Four windows are enough for a fast connection with a
# long round trip, and cap a client that stopped reading at 256 KiB.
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

# How many streams may be open without having sent their first byte, which says what the
# stream is for. A hostile client could open any number of them.
_MAX_PENDING_TAG_STREAMS = 4

# How many rejected streams a session remembers (see ``_reject_stream``). A proper client
# has none, so past this number the session is closed.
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
        audio_format: AudioFormat,
        in_queue: asyncio.Queue[AudioChunk | None],
        out_queue: asyncio.Queue[AudioChunk | None],
        on_close: asyncio.Event,
        emit_degraded: _DegradedEmitter,
        writer_tasks: RuntimeTaskScope,
    ) -> None:
        self._h3 = h3
        self._emit_degraded = emit_degraded
        self._quic_protocol = quic_protocol
        self._session_id = session_id
        self._audio_format = audio_format
        # Placeholder until the inline mic-rate header is parsed; never used
        # to wrap audio before then (see ``_handle_audio_bytes``).
        self._inbound_format = audio_format
        # Each audio stream starts with its sample rate, so these are reset when one ends.
        self._inbound_rate: int | None = None
        self._inbound_rate_hdr = bytearray()
        self._inbound_resampler = PCM16StreamResampler(audio_format.sample_rate)
        # Sample rate of the currently-open server→client audio stream, or
        # None when no audio stream is open.  A change opens a fresh stream
        # (see ``_outbound_writer`` / ``_end_audio_stream``).
        self._outbound_rate: int | None = None
        self._in_queue = in_queue
        self._out_queue = out_queue
        self._on_close = on_close
        self._writer_tasks = writer_tasks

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
            # Rejected, so ignored until it ends (see ``_reject_stream``).
            pass
        elif stream_id == self._inbound_audio_stream_id:
            self._handle_audio_bytes(data)
        elif stream_id == self._inbound_control_stream_id:
            self._handle_control_bytes(data)
        else:
            self._dispatch_untagged_stream(stream_id, data)

        if ended:
            # The end of one stream does not end the session: the client may open
            # another one, which needs a clean start.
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
                # Half a frame can be left in the codec. The next control stream must
                # not be read as its second half.
                self._control_codec = self._new_control_codec()

    def _dispatch_untagged_stream(self, stream_id: int, data: bytes) -> None:
        """Route a stream by its first byte.

        A stream without a byte yet waits in ``_pending_tags``, and only those count against
        ``_MAX_PENDING_TAG_STREAMS``. Never refuse a delivery that has bytes: without its first
        byte, the rest of the stream could not be routed any more.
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
        """Ignore every later chunk of a stream that nobody can use, until it ends.

        Its first byte is gone, so a chunk that happens to begin with ``0x01`` or ``0x02`` would
        otherwise be taken for a new audio or control stream.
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
                valid = self._audio_format.sample_rate
                logger.warning(
                    "Invalid WebTransport inbound sample rate %s — assuming %d",
                    _trunc_for_log(rate),
                    valid,
                )
                self._emit_degraded(
                    _DEGRADED_INVALID_SAMPLE_RATE,
                    f"invalid inbound sample_rate {rate}; assuming {valid}",
                )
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
        if msg_type in ("start", "stop"):
            logger.debug("Client sent WebTransport %s signal", msg_type)
        else:
            logger.debug("Unknown WebTransport control message type: %s", _trunc_for_log(msg_type))

    def _send_stream_bytes(self, stream_id: int, data: bytes) -> None:
        """Write raw bytes onto a WebTransport stream.

        They must be plain QUIC data. ``H3Connection.send_data`` would wrap them in an HTTP/3
        ``DATA`` frame, and the client closes the connection on one of those here.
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
        """Throw away the audio that aioquic has not sent yet, for a barge-in.

        Emptying the application's queue is not enough: about two seconds of speech can wait in
        aioquic. The next chunk opens a new stream.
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
        """Wait until aioquic can take one more write of the audio stream.

        aioquic accepts any number of bytes, and a client that stops reading would make it fill
        the memory. While this waits, ``_out_queue`` fills up and ``send_audio`` returns
        ``False``.

        It waits before the queue ``get()`` in :meth:`_outbound_writer`, so that a barge-in never
        interrupts a half-written chunk. aioquic has no public way to ask for the number of
        bytes; server startup checks that the private one exists, and if it goes missing later
        this reports ``outbound_backpressure_blind`` and lets everything through.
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
            # Leave room for one whole write, which is at most this large.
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
                # No ``await`` from here to ``transmit()``. A barge-in resets the audio
                # stream synchronously, and must never find this task in the middle of
                # a chunk.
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
