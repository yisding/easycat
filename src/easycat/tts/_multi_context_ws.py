"""One WebSocket that many utterances share, each in a context of its own.

:class:`MultiContextWSManager` opens the socket, sends the frames, and hands each incoming
message to the utterance that it belongs to. It does not know what a message says: a provider
describes that in a :class:`MultiContextAdapter`.

- One task reads the socket for all contexts, because a WebSocket allows only one reader.
- One lock keeps the frames of different senders apart.
- After a reconnect, every utterance that is still wanted is sent again from the top.
- A cancelled context gets no more messages, however late they come.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from easycat._internal.numeric import require_positive_int
from easycat._internal.task_scope import (
    BackgroundTaskScope,
    RuntimeMemberPolicy,
    RuntimeScope,
    RuntimeScopeState,
    RuntimeTaskAction,
    RuntimeTaskPolicy,
)
from easycat.reconnecting_ws import ReconnectCallback

logger = logging.getLogger(__name__)

# Marks in the queue of a context, between the messages.
_TERMINAL = object()
_REPLAY_BOUNDARY = object()

# An interruption must be fast, so a cancel that cannot be sent at once closes the socket.
_CANCEL_SEND_TIMEOUT = 0.5
_SOCKET_CLOSE_SEND_TIMEOUT = 0.5
_READER_TASK = "tts_receive_loop"
_CLOSE_FINALIZER = "tts-socket-close"
_TTS_RECEIVE_FINISH_POLICY = RuntimeTaskPolicy(
    graceful=RuntimeMemberPolicy(
        cohort="tts-receive",
        signal_token=False,
        task_action=RuntimeTaskAction.FINISH,
    ),
    force=RuntimeMemberPolicy(
        cohort="tts-receive",
        signal_token=False,
        task_action=RuntimeTaskAction.FINISH,
    ),
)


def _closed_mid_stream(ws: Any) -> ConnectionError:
    error = ConnectionError("TTS WebSocket closed mid-stream")
    error.__cause__ = ws.last_drop
    return error


@dataclass(frozen=True)
class MultiContextAdapter:
    """What a provider has to say about its messages. The manager calls these functions."""

    # Make a new socket that calls the given function after a reconnect.
    connect_factory: Callable[[ReconnectCallback], Any]
    # Decode a message, or return None to ignore it.
    parse_frame: Callable[[Any], Any | None]
    # The id of the context that a message belongs to, or None.
    route_key: Callable[[Any], str | None]
    # What to send to end one context.
    context_cancel_frames: Callable[[str], list[str]]
    # Called when the messages of an utterance start again from the top.
    on_context_replay: Callable[[str], None]
    # What to send before the socket is closed.
    socket_close_frames: Callable[[], list[str]]
    # Called with a message that belongs to no context, such as an error.
    on_global_frame: Callable[[Any], None]
    # How many messages may wait for a slow reader.
    context_queue_maxsize: int = 256

    def __post_init__(self) -> None:
        require_positive_int("context_queue_maxsize", self.context_queue_maxsize)


@dataclass
class _Context:
    """Per-utterance handle owned by the manager."""

    context_id: str
    queue: asyncio.Queue[Any]
    on_replay: Callable[[str], None]
    done: asyncio.Event = field(default_factory=asyncio.Event)
    cancelled: bool = False
    # What to send again after a reconnect. None until it has been sent the first time.
    pending_frames: list[str] | None = None
    # Why the utterance cannot be finished.
    error: BaseException | None = None

    async def frames(self):
        """Yield the messages of this utterance until it ends.

        Raises when the connection was lost before the last message, unless the utterance was
        cancelled.
        """
        while True:
            # What has arrived comes first. The last message may be among it, and then the lost
            # connection does not matter.
            if self.queue.empty() and self.done.is_set():
                if self.error is not None and not self.cancelled:
                    raise self.error
                return
            item = await self.queue.get()
            if item is _TERMINAL:
                if self.error is not None and not self.cancelled:
                    raise self.error
                return
            if item is _REPLAY_BOUNDARY:
                if not self.cancelled:
                    self.on_replay(self.context_id)
                continue
            if self.cancelled:
                continue
            yield item


class MultiContextWSManager:
    """Owns one persistent socket shared across many context-scoped utterances."""

    def __init__(
        self,
        adapter: MultiContextAdapter,
        *,
        runtime_scope: RuntimeScope | None = None,
    ) -> None:
        self._adapter = adapter
        self._runtime_scope = runtime_scope or RuntimeScope(name="tts-multi-context-runtime")
        self._owns_runtime_scope = runtime_scope is None
        self._ws: Any | None = None
        # A socket that failed to close. A new one is not opened before it does.
        self._pending_socket_close: Any | None = None
        self._socket_close_error: BaseException | None = None
        self._contexts: dict[str, _Context] = {}
        self._reader_task: asyncio.Task[None] | None = None
        # Held to send. The order is always connect lock, then send lock.
        self._send_lock = asyncio.Lock()
        # Held to open or close the socket.
        self._connect_lock = asyncio.Lock()
        # The task that closes, to notice a close that calls itself.
        self._close_owner_task: asyncio.Task[Any] | None = None
        self._close_waiters = BackgroundTaskScope(name="tts-close-finalizer-waiters")
        self._close_waiter_sequence = 0
        self._runtime_scope.add_finalizer(_CLOSE_FINALIZER, self._aclose_transaction)
        self._closed = False
        # Closing on purpose, so the end of the reader is not an error.
        self._closing = False
        self._fallback_close_waiters = 0

    @property
    def runtime_cleanup_complete(self) -> bool:
        """Whether no socket or reader cleanup remains for a scope owner."""
        return (
            self._pending_socket_close is None
            and self._ws is None
            and self._reader_task is None
            and self._close_owner_task is None
        )

    def rehome_runtime_scope(self, source: RuntimeScope, target: RuntimeScope) -> None:
        """Move the reader and the close from *source* to *target*, the scope of the session."""
        if target is self._runtime_scope:
            return
        reader = self._reader_task
        source_tasks = source.tasks()
        if self._runtime_scope is not source or any(task is not reader for task in source_tasks):
            raise RuntimeError("Cannot reattach active TTS manager runtime work")
        moved_reader: asyncio.Task[None] | None = None
        if reader is not None and reader in source_tasks:
            source.discard(reader)
            try:
                target.add_task(
                    _READER_TASK,
                    reader,
                    policy=_TTS_RECEIVE_FINISH_POLICY,
                )
                moved_reader = reader
            except BaseException:
                source.add_task(
                    _READER_TASK,
                    reader,
                    policy=_TTS_RECEIVE_FINISH_POLICY,
                )
                raise
        try:
            source._move_finalizer_to(_CLOSE_FINALIZER, target)
        except BaseException:
            if moved_reader is not None:
                target.discard(moved_reader)
                source.add_task(
                    _READER_TASK,
                    moved_reader,
                    policy=_TTS_RECEIVE_FINISH_POLICY,
                )
            raise
        self._runtime_scope = target
        self._owns_runtime_scope = False

    # ── public surface ────────────────────────────────────────────

    async def connect(self) -> None:
        """Open the socket before the first utterance needs it."""
        if self._closed:
            raise RuntimeError("MultiContextWSManager is closed")
        await self._ensure_socket()

    async def open_context(self) -> _Context:
        """Start an utterance. Opens the socket when there is none."""
        if self._closed:
            raise RuntimeError("MultiContextWSManager is closed")
        await self.connect()
        # The manager may have been closed while we connected.
        if self._closed:
            raise RuntimeError("MultiContextWSManager is closed")
        ctx = _Context(
            context_id=str(uuid4()),
            queue=asyncio.Queue(maxsize=self._adapter.context_queue_maxsize),
            on_replay=self._adapter.on_context_replay,
        )
        self._contexts[ctx.context_id] = ctx
        return ctx

    async def send(self, ctx: _Context, frames: list[str]) -> None:
        """Send *frames* for one utterance. After a reconnect they are sent again."""
        async with self._send_lock:
            await self._send_frames_unlocked(frames, ctx=ctx)
            # Under the lock, so that a close cannot come in between.
            ctx.pending_frames = list(frames)

    async def cancel_context(self, ctx: _Context) -> None:
        """End one utterance at once, and keep the socket for the next.

        When the socket is not connected, or does not take the message quickly, it is closed. The
        next utterance then opens a new one.
        """
        ctx.cancelled = True
        ctx.pending_frames = None
        try:
            cancel_frames = self._adapter.context_cancel_frames(ctx.context_id)
            if cancel_frames and self._ws is not None:
                if not getattr(self._ws, "is_connected", True):
                    # Mid-reconnect: do not block waiting for the socket to come
                    # back. Drop the socket and let the next turn reconnect.
                    await self._close_socket_only()
                else:
                    try:
                        await asyncio.wait_for(
                            self._send_frames(cancel_frames),
                            timeout=_CANCEL_SEND_TIMEOUT,
                        )
                    except Exception:
                        # Covers TimeoutError from wait_for and any send failure.
                        logger.debug(
                            "Multi-context cancel send failed/timed out; closing socket",
                            exc_info=True,
                        )
                        await self._close_socket_only()
        finally:
            # Also when the socket could not be closed: the reader of the context must not wait.
            self.finish_context(ctx)

    async def cancel_all(self) -> None:
        """Cancel every utterance that is not cancelled yet."""
        for ctx in list(self._contexts.values()):
            if not ctx.cancelled:
                await self.cancel_context(ctx)

    async def aclose(self) -> None:
        """Close for good. When the socket fails to close, a later call tries again."""
        if self._close_owner_task is asyncio.current_task():
            # A callback of the socket called us from inside the close. Waiting would be forever.
            return
        if self._closed and self.runtime_cleanup_complete:
            await self._close_owned_runtime_scope_if_idle()
            return
        # Before the first ``await``, so that a connect which starts now sees it.
        self._closed = True
        self._closing = True
        await self._await_close_finalizer()
        await self._close_owned_runtime_scope_if_idle()

    # ── reconnect hook ────────────────────────────────────────────

    async def _on_reconnect(self) -> None:
        """Send every utterance that is still wanted again."""
        for ctx in list(self._contexts.values()):
            if ctx.cancelled or ctx.pending_frames is None:
                continue
            # Behind the messages of the old connection, which may still wait for the reader.
            if not await self._put_context_item(ctx, _REPLAY_BOUNDARY):
                continue
            pending_frames = ctx.pending_frames
            if (
                ctx.cancelled
                or pending_frames is None
                or self._contexts.get(ctx.context_id) is not ctx
            ):
                continue
            try:
                # Without the lock: the send that found the drop still holds it, and it waits for
                # this callback.
                await self._send_frames_unlocked(pending_frames, ctx=ctx)
            except Exception:
                # A context that ended in the meantime needs no replay. For others, the new
                # connection is of no use.
                if (
                    ctx.cancelled
                    or ctx.done.is_set()
                    or self._contexts.get(ctx.context_id) is not ctx
                ):
                    continue
                raise

    # ── internals ─────────────────────────────────────────────────

    async def _ensure_socket(self) -> None:
        async with self._connect_lock:
            # The manager may have been closed while we waited for the lock.
            if self._closed:
                raise RuntimeError("MultiContextWSManager is closed")
            await self._retry_pending_socket_close()
            if self._ws is not None:
                return
            ws = self._adapter.connect_factory(self._on_reconnect)
            self._ws = ws
            try:
                await ws.connect()
            except BaseException as connect_error:
                self._ws = None
                try:
                    await self._close_owned_socket(ws)
                except BaseException as cleanup_error:
                    raise connect_error from cleanup_error
                raise
            if self._closed:
                # The close waits for our lock, and will close this socket.
                raise RuntimeError("MultiContextWSManager closed during connect")
            self._reader_task = self._runtime_scope.create_task(
                _READER_TASK,
                self._reader_loop(),
                task_name="tts_multi_context_reader",
                policy=_TTS_RECEIVE_FINISH_POLICY,
            )

    async def _aclose_transaction(self) -> None:
        """Close the socket, once nobody is connecting or sending any more."""
        self._closed = True
        self._closing = True
        self._close_owner_task = asyncio.current_task()
        try:
            async with self._connect_lock:  # noqa: SIM117 intentional transition lock order
                async with self._send_lock:
                    # The reader sets ``self._ws`` to None when it ends.
                    ws = self._pending_socket_close
                    if ws is None:
                        ws = self._ws
                    close_frames: list[str] = []
                    if self._pending_socket_close is None and self._ws is not None:
                        with contextlib.suppress(Exception):
                            close_frames = self._adapter.socket_close_frames()
                    if close_frames:
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(
                                self._send_frames_unlocked(close_frames, allow_closing=True),
                                timeout=_SOCKET_CLOSE_SEND_TIMEOUT,
                            )
                    await self._cancel_background_tasks()
                    self._ws = None
                    try:
                        if ws is not None:
                            await self._close_owned_socket(ws)
                    finally:
                        for ctx in list(self._contexts.values()):
                            self.finish_context(ctx)
                        self._contexts.clear()
        finally:
            self._close_owner_task = None

    async def _await_close_finalizer(self) -> None:
        """Wait for the close, and tell our own cancellation from one inside the close."""
        self._close_waiter_sequence += 1
        attempt = self._close_waiters.create_task(
            f"tts_close_finalizer_waiter_{self._close_waiter_sequence}",
            self._runtime_scope.run_finalizer(_CLOSE_FINALIZER),
            log_errors=False,
        )
        waiter = asyncio.current_task()
        # Let a cancellation that waits already arrive here, and not below.
        if waiter is not None and waiter.cancelling():
            await asyncio.sleep(0)
        cancellation_requests = waiter.cancelling() if waiter is not None else 0
        try:
            await asyncio.shield(attempt)
        except asyncio.CancelledError as exc:
            if waiter is not None and waiter.cancelling() > cancellation_requests:
                # We were cancelled. The close goes on for the others who wait for it.
                raise
            # The close was cancelled from inside. That is a failure that can be tried again.
            close_error = self._socket_close_error
            if close_error is None:
                close_error = exc
            raise RuntimeError(
                "Multi-context WebSocket cleanup was cancelled internally; "
                "retry close() to finish cleanup"
            ) from close_error

    async def _close_owned_socket(self, ws: Any) -> None:
        """Close *ws*, and remember it when that fails."""
        try:
            await ws.close()
        except BaseException as exc:
            self._pending_socket_close = ws
            self._socket_close_error = exc
            raise
        else:
            if self._pending_socket_close is ws:
                self._pending_socket_close = None
            self._socket_close_error = None

    async def _retry_pending_socket_close(self) -> None:
        ws = self._pending_socket_close
        if ws is None:
            return
        try:
            await self._close_owned_socket(ws)
        except BaseException as exc:
            raise RuntimeError(
                "Previous multi-context WebSocket cleanup is incomplete; "
                "retry close() or connect() after cleanup recovers"
            ) from exc

    async def _close_owned_runtime_scope_if_idle(self) -> None:
        """Close the scope that we made ourselves, once nothing is left in it."""
        scope = self._runtime_scope
        if (
            not self._owns_runtime_scope
            or scope.state is not RuntimeScopeState.OPEN
            or not scope.empty
            or not self.runtime_cleanup_complete
        ):
            return
        await scope.close()

    def _require_send_admission(self, ctx: _Context | None = None) -> None:
        if self._closed or self._closing:
            raise RuntimeError("MultiContextWSManager is closing")
        if ctx is not None and (
            ctx.cancelled or ctx.done.is_set() or self._contexts.get(ctx.context_id) is not ctx
        ):
            raise RuntimeError("MultiContextWSManager context is not active")

    async def _send_frames(
        self,
        frames: list[str],
        *,
        ctx: _Context | None = None,
    ) -> None:
        async with self._send_lock:
            await self._send_frames_unlocked(frames, ctx=ctx)

    async def _send_frames_unlocked(
        self,
        frames: list[str],
        *,
        ctx: _Context | None = None,
        allow_closing: bool = False,
    ) -> None:
        if not allow_closing:
            self._require_send_admission(ctx)
        ws = self._ws
        if ws is None:
            raise RuntimeError("MultiContextWSManager socket is not connected")
        for frame in frames:
            await ws.send(frame)
            if not allow_closing:
                # The manager or the context may have closed while the socket was busy.
                self._require_send_admission(ctx)

    async def _reader_loop(self) -> None:
        """Single demux reader: route every frame to its owning context."""
        ws = self._ws
        if ws is None:
            return
        err: BaseException | None = None
        try:
            async for frame in ws.recv_iter():
                await self._dispatch_frame(frame)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            err = exc
            logger.debug("Multi-context reader loop ended on error", exc_info=True)
        finally:
            self._finalize_reader(err or _closed_mid_stream(ws))

    async def _dispatch_frame(self, frame: Any) -> None:
        """Decode a message, and give it to its context."""
        # An error in the decoder must not end the reader, on which every context depends.
        try:
            parsed = self._adapter.parse_frame(frame)
        except Exception:  # noqa: BLE001 intentional boundary or best-effort cleanup
            logger.debug("Multi-context parse_frame raised; ignoring frame")
            return
        if parsed is None:
            return
        try:
            key = self._adapter.route_key(parsed)
        except Exception:  # noqa: BLE001 intentional boundary or best-effort cleanup
            logger.debug("Multi-context route_key raised; treating as global")
            key = None
        ctx = self._contexts.get(key) if key is not None else None
        if ctx is None:
            # Also for an unknown context, so that no error gets lost.
            try:
                self._adapter.on_global_frame(parsed)
            except Exception:
                logger.debug("Multi-context on_global_frame raised; ignoring", exc_info=True)
            return
        if ctx.cancelled:
            return
        # A full queue makes the reader wait, and then the server. No message is dropped, because
        # it could be the last one.
        await self._put_context_item(ctx, parsed)

    async def _put_context_item(self, ctx: _Context, item: Any) -> bool:
        """Queue *item*, and return False when the context ends before there is room for it."""
        if ctx.done.is_set():
            return False
        try:
            ctx.queue.put_nowait(item)
            return True
        except asyncio.QueueFull:
            pass

        async with asyncio.TaskGroup() as race:
            put_task = race.create_task(
                ctx.queue.put(item),
                name="tts_context_queue_put",
            )
            done_task = race.create_task(
                ctx.done.wait(),
                name="tts_context_done_wait",
            )
            done, _ = await asyncio.wait(
                (put_task, done_task),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if put_task in done:
                await put_task
                queued = True
            else:
                queued = False
            for task in (put_task, done_task):
                if not task.done():
                    task.cancel()
        return queued

    def _finalize_reader(self, err: BaseException) -> None:
        """End every context when the reader ends."""
        self._ws = None
        if not self._closing:
            for ctx in list(self._contexts.values()):
                if not ctx.cancelled:
                    ctx.error = err
        # Keep what has arrived: with the last message in it, the utterance is complete.
        for ctx in list(self._contexts.values()):
            self.finish_context(ctx, drain=False)

    def finish_context(self, ctx: _Context, *, drain: bool = True) -> None:
        """End one utterance. More calls do nothing.

        ``drain`` drops the messages that nobody has read yet, which wakes a reader that waits for
        room in the queue. Without it, the consumer can still read them.
        """
        if not ctx.done.is_set():
            ctx.done.set()
            if drain:
                while True:
                    try:
                        ctx.queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
            with contextlib.suppress(asyncio.QueueFull):
                ctx.queue.put_nowait(_TERMINAL)
        self._contexts.pop(ctx.context_id, None)

    async def _close_socket_only(self) -> None:
        """Close the socket but not the manager. The next utterance opens a new one."""
        self._fallback_close_waiters += 1
        try:
            async with self._connect_lock:
                # ``aclose`` closes everything.
                if self._closed:
                    return
                # Not before we have the lock: a reader that failed until then is a real error.
                self._closing = True
                await self._retry_pending_socket_close()
                ws = self._ws
                # The other contexts did not ask for this, so they get an error.
                terminal_error = ConnectionError(
                    "TTS WebSocket closed after context cancellation failed"
                )
                for ctx in list(self._contexts.values()):
                    if not ctx.cancelled:
                        ctx.error = terminal_error
                await self._cancel_background_tasks()
                for ctx in list(self._contexts.values()):
                    self.finish_context(ctx)
                self._ws = None
                if ws is not None:
                    # Close before waiting for the send lock: only that wakes a send that hangs.
                    await self._close_owned_socket(ws)
                async with self._send_lock:
                    pass
        finally:
            self._fallback_close_waiters -= 1
            if self._fallback_close_waiters == 0 and not self._closed:
                self._closing = False

    async def _cancel_background_tasks(self) -> None:
        if self._reader_task is not None:
            await self._runtime_scope.cancel_and_drain(_READER_TASK)
        self._reader_task = None
