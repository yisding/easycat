"""The per-session WebTransport transport handed to session handlers."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import TYPE_CHECKING

from easycat._internal.concurrency import LifecycleGate, shielded_cleanup
from easycat._internal.event_tasks import RuntimeTaskScope
from easycat._internal.task_scope import RuntimeScope
from easycat.audio.format import AudioChunk, AudioFormat
from easycat.transports._webtransport_session import (
    _OUTBOUND_SEND_WRITE_MAX_BYTES,
    _WEBTRANSPORT_WRITER_COHORT,
    _WEBTRANSPORT_WRITER_TASK_NAME,
    _WebTransportSession,
)
from easycat.transports.base import (
    AudioQueueMixin,
    _raise_rollback_cancellation,
    make_version_info,
)
from easycat.transports.webtransport_config import WebTransportTransportConfig

if TYPE_CHECKING:
    from aioquic.asyncio.protocol import QuicConnectionProtocol
    from aioquic.h3.connection import H3Connection

logger = logging.getLogger(__name__)


# WebTransport-specific ``TransportDegraded.reason`` codes emitted on the
# session event bus.  These mirror conditions that previously only reached
# ``logger.warning``; emitting them keeps the journal the single source of
# truth for observability (a dropped frame / torn-down session is now visible
# in an exported debug bundle, not just the process log).  The cross-transport
# ``inbound_queue_full`` code is shared from ``base`` (imported above).
_DEGRADED_OUTBOUND_QUEUE_FULL = "outbound_queue_full"


class WebTransportConnectionTransport(AudioQueueMixin):
    """Per-session :class:`~easycat.providers.Transport`.

    Normally yielded to your config factory by
    :func:`easycat.server.run_webtransport_config_server` /
    :func:`easycat.server.serve_webtransport_config_sessions` or to your lower-level handler
    by :class:`WebTransportServer`.  You can also construct one directly if
    you're managing your own aioquic server — pass the H3Connection, the
    QuicConnectionProtocol, and the CONNECT stream id via the
    underscore-prefixed kwargs.
    """

    transport_kind = "webtransport"
    default_echo_cancellation_enabled = False

    def __init__(
        self,
        *,
        config: WebTransportTransportConfig | None = None,
        _h3: H3Connection | None = None,
        _quic_protocol: QuicConnectionProtocol | None = None,
        _session_id: int | None = None,
    ) -> None:
        self._config = config or WebTransportTransportConfig()
        self._audio_format = self._config.audio_format
        self._init_audio_queue(
            self._config.max_pending_chunks,
            self._config.max_pending_bytes,
        )
        self._out_queue: asyncio.Queue[AudioChunk | None] = asyncio.Queue(
            maxsize=self._config.outbound_max_pending,
        )
        self._on_close = asyncio.Event()
        self._writer_tasks = RuntimeTaskScope(
            owner_label="webtransport-connection-writer",
            member_name=_WEBTRANSPORT_WRITER_TASK_NAME,
            cohort=_WEBTRANSPORT_WRITER_COHORT,
            logger=logger,
            failure_message="WebTransport outbound writer failed",
            drop_if_closed=False,
        )
        # Cleanup ownership survives the public connected-state flip. A failed
        # provider/session stop must remain retryable instead of making the next
        # disconnect silently return.
        self._session_stop_pending = False
        self._connection_close_pending = False
        self._disconnect_cleanup_error: Exception | None = None
        self._lifecycle = LifecycleGate(type(self).__name__)
        # ``_event_bus`` / ``_emit_tasks`` / ``_emit_degraded`` come from
        # ``AudioQueueMixin`` (initialised by ``_init_audio_queue`` above).
        # Session attaches the bus post-construction via
        # ``_maybe_attach_event_bus``; the session built below is handed the
        # bound ``_emit_degraded`` and reads the bus live at emit time.
        if _h3 is None or _quic_protocol is None or _session_id is None:
            self._session: _WebTransportSession | None = None
            self._needs_external_session = True
        else:
            self._session = _WebTransportSession(
                h3=_h3,
                quic_protocol=_quic_protocol,
                session_id=_session_id,
                target_sample_rate=self._audio_format.sample_rate,
                audio_format=self._audio_format,
                in_queue=self._in_queue,
                out_queue=self._out_queue,
                on_close=self._on_close,
                emit_degraded=self._emit_degraded,
                writer_tasks=self._writer_tasks,
            )
            self._needs_external_session = False

    def _bind_task_scopes(self, scope: RuntimeScope) -> None:
        self._writer_tasks.bind(scope)

    def _bind_runtime_scope(self, scope: RuntimeScope) -> None:
        """Share an existing transport child with a wrapper owner."""
        self._event_tasks.bind(scope)
        self._bind_task_scopes(scope)

    # ── Transport protocol ────────────────────────────────────────

    @property
    def audio_format(self) -> AudioFormat:
        return self._audio_format

    async def connect(self) -> None:
        async with self._lifecycle.enter("connect") as entered:
            if not entered:
                return
            await self._connect_unlocked()

    async def _connect_unlocked(self) -> None:
        """Connect while the caller holds the lifecycle gate."""
        if self._connected:
            return
        if self._disconnect_cleanup_error is not None:
            raise RuntimeError(
                "WebTransport connection cleanup is incomplete; call disconnect() "
                "again before reconnecting"
            ) from self._disconnect_cleanup_error
        if self._session is None:
            raise RuntimeError(
                "WebTransportConnectionTransport has no underlying session. "
                "Use WebTransportServer or pass _h3/_quic_protocol/_session_id."
            )
        # Do NOT reset the inbound queue here.  This transport is built
        # fresh per accepted CONNECT session, and the aioquic protocol can
        # feed early mic frames via ``_feed_stream_data`` into ``_in_queue``
        # before this coroutine — scheduled as a task by the server — runs.
        # Resetting would discard the start of the user's first utterance.
        # There is no stale per-session state to clear (a fresh queue was
        # created in ``__init__``; sentinels are only enqueued at teardown).
        while not self._out_queue.empty():
            try:
                self._out_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        self._session_stop_pending = True
        self._connection_close_pending = True
        try:
            await self._session.start()
        except BaseException as startup_error:
            settlement = await shielded_cleanup(
                self._disconnect_unlocked,
            )
            cancellation = (
                asyncio.CancelledError()
                if settlement.cancellation_requests
                and not isinstance(startup_error, asyncio.CancelledError)
                else None
            )
            if settlement.error is not None:
                if self._disconnect_cleanup_error is None:
                    self._disconnect_cleanup_error = RuntimeError(
                        "WebTransport connect rollback was interrupted"
                    )
                _raise_rollback_cancellation(cancellation, startup_error, settlement.error)
                raise startup_error from settlement.error
            _raise_rollback_cancellation(cancellation, startup_error)
            raise
        self._connected = True
        self._client_connected.set()

    async def disconnect(self) -> None:
        async with self._lifecycle.enter("disconnect") as entered:
            if not entered:
                return
            try:
                await self._disconnect_unlocked()
            except asyncio.CancelledError:
                self._publish_interrupted_disconnect()
                raise

    async def _disconnect_unlocked(self) -> None:
        """Disconnect while the caller holds the lifecycle gate."""
        if (
            not self._connected
            and not self._session_stop_pending
            and not self._connection_close_pending
            and not self._emit_tasks
            and self._disconnect_cleanup_error is None
        ):
            return
        cleanup_errors: list[Exception] = []
        self._connected = False
        self._client_connected.clear()
        session = self._session
        if session is not None and self._session_stop_pending:
            try:
                await session.stop()
            except Exception as exc:
                logger.exception("WebTransport session cleanup failed", exc_info=exc)
                cleanup_errors.append(exc)
            else:
                self._session_stop_pending = False
        if session is not None and self._connection_close_pending:
            try:
                # Actively tear the QUIC connection down so a server-initiated
                # end-of-session reaches the client immediately rather than
                # lingering until the idle timeout.
                session.close_connection(reason="session ended")
            except Exception as exc:
                logger.exception("WebTransport connection close failed", exc_info=exc)
                cleanup_errors.append(exc)
            else:
                self._connection_close_pending = False
        self._enqueue_sentinel()
        self._enqueue_out_sentinel()
        self._on_close.set()
        try:
            await self._drain_emit_tasks()
        except Exception as exc:
            logger.exception("WebTransport diagnostic cleanup failed", exc_info=exc)
            cleanup_errors.append(exc)
        self._disconnect_cleanup_error = cleanup_errors[0] if cleanup_errors else None
        if cleanup_errors:
            raise cleanup_errors[0]

    def _publish_interrupted_disconnect(self) -> None:
        """Retain retry ownership before preserving caller cancellation."""
        self._connected = False
        self._client_connected.clear()
        self._enqueue_sentinel()
        self._enqueue_out_sentinel()
        self._on_close.set()
        self._disconnect_cleanup_error = RuntimeError(
            "WebTransport disconnect was interrupted by cancellation"
        )

    def force_close(self, *, reason: str = "") -> None:
        """Actively terminate the QUIC connection, even before ``connect()``.

        :meth:`disconnect` early-returns when ``_connected`` is False, so it
        cannot tear down a session that was accepted at the HTTP/3 layer but
        never handed to a handler (e.g. one rejected by the
        ``max_concurrent_sessions`` cap).  This sends CONNECTION_CLOSE so the
        over-cap connection is released immediately instead of lingering
        until its idle timeout.  Safe to call regardless of connect state and
        idempotent (the eventual ``connection_lost`` is a no-op once closed).
        """
        self._connected = False
        self._client_connected.clear()
        try:
            if self._session is not None:
                self._session.close_connection(reason=reason)
        finally:
            self._enqueue_sentinel()
            self._enqueue_out_sentinel()
            self._on_close.set()

    async def send_audio(self, chunk: AudioChunk) -> bool:
        if not self._connected:
            return False
        # Keep one application queue slot and one aioquic write bounded to a
        # stream window.  Splitting here (rather than while the writer holds a
        # chunk) preserves its no-await get→send invariant, so ``clear_audio``
        # can still synchronously discard every not-yet-written fragment.
        fragment_count = max(
            1,
            (len(chunk.data) + _OUTBOUND_SEND_WRITE_MAX_BYTES - 1)
            // _OUTBOUND_SEND_WRITE_MAX_BYTES,
        )
        available_slots = self._out_queue.maxsize - self._out_queue.qsize()
        if fragment_count > available_slots:
            logger.debug("WebTransport outbound queue full — dropping TTS frame")
            self._emit_degraded(
                _DEGRADED_OUTBOUND_QUEUE_FULL,
                f"dropped {len(chunk.data)}-byte TTS frame; outbound queue full",
            )
            return False
        try:
            if not chunk.data:
                self._out_queue.put_nowait(chunk)
            else:
                for offset in range(0, len(chunk.data), _OUTBOUND_SEND_WRITE_MAX_BYTES):
                    self._out_queue.put_nowait(
                        replace(
                            chunk,
                            data=chunk.data[offset : offset + _OUTBOUND_SEND_WRITE_MAX_BYTES],
                        )
                    )
            return True
        except asyncio.QueueFull:
            # ``send_audio`` has no suspension points, so the capacity check
            # above is atomic with the puts.  Keep this defensive fallback for
            # alternative queue implementations.
            logger.debug("WebTransport outbound queue full — dropping TTS frame")
            self._emit_degraded(
                _DEGRADED_OUTBOUND_QUEUE_FULL,
                f"dropped {len(chunk.data)}-byte TTS frame; outbound queue full",
            )
            return False

    async def clear_audio(self) -> None:
        drained = 0
        while True:
            try:
                self._out_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            drained += 1
        # Aborting the QUIC audio stream is what actually stops the client
        # from hearing already-handed-off bytes — draining the app queue
        # alone leaves up to ``max_stream_data`` (~2 s @ 16 kHz) buffered.
        if self._session is not None:
            self._session.reset_audio_stream()
        if drained:
            logger.debug("Cleared %d pending WebTransport TTS frames", drained)

    # ── Lifetime helpers used by the server ───────────────────────

    async def wait_closed(self, timeout: float | None = None) -> None:
        """Block until the underlying QUIC connection terminates."""
        if timeout is None:
            await self._on_close.wait()
        else:
            await asyncio.wait_for(self._on_close.wait(), timeout=timeout)

    def _feed_stream_data(self, stream_id: int, data: bytes, ended: bool) -> None:
        if self._session is not None:
            self._session.handle_stream_data(stream_id, data, ended)

    def _enqueue_out_sentinel(self) -> None:
        """Put the ``None`` writer sentinel on the outbound queue, making
        room if it is full.

        The sentinel is what lets
        :meth:`_WebTransportSession._outbound_writer` exit; a full
        ``_out_queue`` (e.g. a stalled client) must not be allowed to
        swallow it, otherwise the writer wedges.  Mirrors
        :meth:`AudioQueueMixin._enqueue_sentinel`.
        """
        try:
            self._out_queue.put_nowait(None)
            return
        except asyncio.QueueFull:
            pass
        try:
            self._out_queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
        try:
            self._out_queue.put_nowait(None)
        except asyncio.QueueFull:
            logger.debug("Outbound queue full when enqueueing writer sentinel; ignoring")

    def _mark_connection_lost(self) -> None:
        # The QUIC connection is gone: bytes can no longer reach the peer,
        # so mark this transport disconnected.  Leaving ``_connected`` True
        # would let ``send_audio()`` keep returning True and enqueuing TTS
        # that can never be delivered, and would leave handlers that watch
        # transport state wedged until a later explicit ``disconnect()``.
        self._connected = False
        self._client_connected.clear()
        # The peer is already gone, but the local writer/session task still
        # needs its normal async stop when the handler reaches disconnect().
        self._connection_close_pending = False
        self._on_close.set()
        # Unblock receive_audio() and the outbound writer.
        self._enqueue_sentinel()
        self._enqueue_out_sentinel()

    # ``_emit_degraded`` is inherited from ``AudioQueueMixin`` — it reads
    # ``self._event_bus`` live and tags events with ``transport_kind``.

    def version_info(self) -> dict[str, str]:
        return make_version_info("webtransport-connection", "aioquic", api_version="h3")
