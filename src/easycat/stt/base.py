"""STT provider base class with shared logic."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from typing import Any

from easycat._internal.concurrency import shielded_cleanup
from easycat._internal.task_scope import (
    RuntimeMemberPolicy,
    RuntimeScope,
    RuntimeTaskAction,
    RuntimeTaskPolicy,
)
from easycat.audio.convert import validate_pcm16_format
from easycat.audio.format import AudioChunk
from easycat.events import STTEvent, WordTimestamp

logger = logging.getLogger(__name__)

_AUDIO_SEND_TASK = "stt_audio_send"
_STT_RUNTIME_CANCEL_POLICY = RuntimeTaskPolicy(
    graceful=RuntimeMemberPolicy(
        cohort="stt-runtime",
        signal_token=False,
        task_action=RuntimeTaskAction.CANCEL,
    ),
    force=RuntimeMemberPolicy(
        cohort="stt-runtime",
        signal_token=False,
        task_action=RuntimeTaskAction.CANCEL,
    ),
)
_STT_RECEIVE_FINISH_POLICY = RuntimeTaskPolicy(
    graceful=RuntimeMemberPolicy(
        cohort="stt-receive",
        signal_token=False,
        task_action=RuntimeTaskAction.FINISH,
    ),
    force=RuntimeMemberPolicy(
        cohort="stt-receive",
        signal_token=False,
        task_action=RuntimeTaskAction.FINISH,
    ),
)


class _CleanupDebt:
    """A cleanup hook that has to succeed before the provider can be used again.

    The provider keeps the debt when the hook fails, so that no socket is left behind.
    """

    def __init__(self, name: str, hook: Callable[[], Coroutine[Any, Any, None]]) -> None:
        self._name = name
        self._hook = hook
        self.pending = False

    async def pay(self) -> asyncio.CancelledError | None:
        """Run the hook to its end, and return a cancellation that came in the meantime."""
        self.pending = True
        settlement = await shielded_cleanup(self._hook)
        if settlement.error is not None:
            raise settlement.error
        self.pending = False
        return asyncio.CancelledError() if settlement.cancellation_requests else None

    async def pay_if_pending(self) -> None:
        if not self.pending:
            return
        try:
            cancellation = await self.pay()
        except BaseException as cleanup_error:
            raise RuntimeError(
                f"Previous STT {self._name} cleanup is incomplete; "
                "retry close() or start_stream() after cleanup recovers"
            ) from cleanup_error
        if cancellation is not None:
            raise cancellation


class STTBase:
    """Concrete base class for STT providers.

    Handles event queue management, audio format validation, and stream
    lifecycle. Subclasses override ``_on_start``, ``_on_audio``, and
    ``_on_end`` to add provider-specific behaviour.
    """

    def __init__(
        self,
        *,
        allow_end_during_audio_send: bool = False,
    ) -> None:
        self._event_queue: asyncio.Queue[STTEvent | None] = asyncio.Queue()
        self._running = False
        self._allow_end_during_audio_send = allow_end_during_audio_send
        # Serialize queue replacement/closure with provider hooks. Batch providers
        # may emit events after awaiting a cap-triggered transcription in
        # ``send_audio``; without this lock, ``end_stream``/``start_stream`` could
        # close or replace the queue underneath that in-flight emit.
        self._lifecycle_lock = asyncio.Lock()
        # Streaming sockets need ordered writes but must still let end_stream()
        # preempt a reconnect-stalled send. Batch providers keep the historical
        # lifecycle lock across _on_audio so a cap-triggered HTTP transcription
        # cannot emit into a replaced queue.
        self._audio_send_lock = asyncio.Lock()
        self._active_audio_send_task: asyncio.Task[None] | None = None
        self._runtime_scope: RuntimeScope | None = None
        self._owns_runtime_scope = False
        # Distinguish work queued for an old stream from work admitted after
        # a rapid end/start cycle. Without a generation check, an audio send
        # waiting on ``_audio_send_lock`` can leak into the successor stream.
        self._stream_generation = 0
        # Kept apart, because ending a stream can fail after its transcript is out. Then only
        # the cleanup may run again.
        self._start_cleanup = _CleanupDebt("failed-start", lambda: self._on_start_failed())
        self._end_cleanup = _CleanupDebt("end", lambda: self._on_end_cleanup())

    def set_runtime_scope(self, parent: RuntimeScope, *, name: str) -> None:
        """Attach interruptible provider work to an application lifecycle."""
        if not name:
            raise ValueError("STT RuntimeScope name must be non-empty")
        current = self._runtime_scope
        active_send = self._active_audio_send_task
        if current is not None:
            if current.parent is parent:
                return
            if current.tasks() or (active_send is not None and not active_send.done()):
                raise RuntimeError("Cannot reattach STT runtime work while audio is active")
        self._runtime_scope = parent.create_child(name)
        self._owns_runtime_scope = False

    def _ensure_runtime_scope(self) -> RuntimeScope:
        scope = self._runtime_scope
        if scope is None:
            scope = RuntimeScope(name="stt-provider-runtime")
            self._runtime_scope = scope
            self._owns_runtime_scope = True
        return scope

    async def start_stream(self) -> None:
        """Begin a new STT stream session."""
        async with self._public_lifecycle_operation():
            if self._running:
                raise RuntimeError(
                    "Stream already started; call end_stream() before start_stream()"
                )
            active_send = self._active_audio_send_task
            if active_send is not None:
                if not active_send.done():
                    raise RuntimeError(
                        "Previous STT audio send is still shutting down; cannot start a new stream"
                    )
                self._forget_audio_send_if_done(active_send)
            await self._end_cleanup.pay_if_pending()
            await self._start_cleanup.pay_if_pending()
            self._event_queue = asyncio.Queue()
            self._running = True
            try:
                await self._on_start()
            except BaseException as startup_error:
                # Roll back after a cancellation too, for example when the session stops while
                # it warms up. The same provider can start again.
                self._running = False
                try:
                    cancellation = await self._start_cleanup.pay()
                except BaseException as cleanup_error:
                    logger.warning("STT failed-start cleanup failed", exc_info=True)
                    raise startup_error from cleanup_error
                if cancellation is not None and not isinstance(
                    startup_error, asyncio.CancelledError
                ):
                    raise cancellation from startup_error
                raise
            self._stream_generation += 1

    async def send_audio(self, chunk: AudioChunk) -> None:
        """Send an audio chunk to the active STT stream."""
        if self._allow_end_during_audio_send:
            stream_generation = self._stream_generation
            async with self._audio_send_lock:
                async with self._lifecycle_lock:
                    if not self._running or stream_generation != self._stream_generation:
                        raise RuntimeError("Stream not started; call start_stream() first")
                    self._validate_audio(chunk)
                    chunk = self._prepare_audio(chunk)
                    if not chunk.data:
                        return
                # Run the provider write in an owned task. end_stream() can
                # cancel that task without cancelling the long-lived audio
                # ingress task that called send_audio().
                scope = self._ensure_runtime_scope()
                send_task = scope.create_task(
                    _AUDIO_SEND_TASK,
                    self._on_audio(chunk),
                    task_name=_AUDIO_SEND_TASK,
                    policy=_STT_RUNTIME_CANCEL_POLICY,
                )
                self._active_audio_send_task = send_task
                current = asyncio.current_task()
                cancellation_requests = current.cancelling() if current is not None else 0
                try:
                    await asyncio.shield(send_task)
                except asyncio.CancelledError:
                    if current is not None and current.cancelling() > cancellation_requests:
                        send_task.cancel()
                        await scope.drain(_AUDIO_SEND_TASK, cancel=True)
                        raise
                    if self._running and stream_generation == self._stream_generation:
                        # Provider-side cancellation unrelated to lifecycle
                        # teardown remains observable to the caller.
                        raise
                    # end_stream() cancelled the owned provider write. Treat
                    # that as an accepted lifecycle cutoff, not cancellation
                    # of the caller's ingress loop.
                finally:
                    self._forget_audio_send_if_done(send_task)
            return

        async with self._lifecycle_lock:
            if not self._running:
                raise RuntimeError("Stream not started; call start_stream() first")
            self._validate_audio(chunk)
            chunk = self._prepare_audio(chunk)
            if not chunk.data:
                return
            await self._on_audio(chunk)

    async def commit_segment(self) -> bool:
        """Finalize the current segment without closing the stream.

        Returns ``True`` when the provider accepted the segment commit request.
        The default implementation returns ``False`` for providers that only
        support whole-stream finalization.
        """
        if self._allow_end_during_audio_send:
            stream_generation = self._stream_generation
            # Segment-control writes share the provider socket with audio.
            # Preserve wire order so a finalize message cannot overtake an
            # append that is still suspended under transport backpressure.
            async with self._audio_send_lock, self._lifecycle_lock:
                if not self._running or stream_generation != self._stream_generation:
                    return False
                return await self._on_commit_segment()
        async with self._lifecycle_lock:
            if not self._running:
                return False
            return await self._on_commit_segment()

    async def end_stream(self) -> None:
        """Signal that no more audio will be sent for the current stream."""
        async with self._public_lifecycle_operation():
            if not self._running:
                await self._reap_retained_audio_send()
                await self._end_cleanup.pay_if_pending()
                await self._start_cleanup.pay_if_pending()
                return
            self._running = False
            active_send = self._active_audio_send_task
            if active_send is not None and not active_send.done():
                active_send.cancel()
            try:
                if active_send is not None:
                    try:
                        # Do not finalize or close provider state until the
                        # write has actually stopped. Shielding lets an outer
                        # STT timeout still cancel end_stream() promptly if a
                        # broken provider ignores cancellation.
                        current = asyncio.current_task()
                        cancellation_requests = current.cancelling() if current is not None else 0
                        await asyncio.shield(active_send)
                    except asyncio.CancelledError:
                        if current is not None and current.cancelling() > cancellation_requests:
                            raise
                        # Expected: end_stream() cancelled the owned send.
                    except Exception:
                        logger.debug(
                            "STT audio send failed while ending stream",
                            exc_info=True,
                        )
                    finally:
                        self._forget_audio_send_if_done(active_send)
                await self._on_end()
            except BaseException:
                # The transcript can be out already, so only the cleanup may run again.
                self._end_cleanup.pending = True
                raise
            finally:
                await self._event_queue.put(None)

    async def _reap_retained_audio_send(self) -> None:
        """Finish an audio write retained by an interrupted ``end_stream``."""
        active_send = self._active_audio_send_task
        if active_send is None:
            return
        if active_send is asyncio.current_task():
            raise RuntimeError("STT audio send cannot reap itself during cleanup")
        if not active_send.done():
            active_send.cancel()
        current = asyncio.current_task()
        cancellation_requests = current.cancelling() if current is not None else 0
        try:
            await asyncio.shield(active_send)
        except asyncio.CancelledError:
            if current is not None and current.cancelling() > cancellation_requests:
                # Keep the task handle and failed-end ledger intact. A later
                # close() retry resumes ownership instead of false-succeeding.
                raise
            # The owned provider write accepted cancellation.
        except Exception:
            logger.debug(
                "STT retained audio send failed while retrying cleanup",
                exc_info=True,
            )
        self._forget_audio_send_if_done(active_send)

    def _forget_audio_send_if_done(self, task: asyncio.Task[None]) -> None:
        """Release a settled audio-send handle from both provider owners."""
        if not task.done():
            return
        if self._runtime_scope is not None:
            self._runtime_scope.discard(task)
        if self._active_audio_send_task is task:
            self._active_audio_send_task = None

    async def events(self) -> AsyncIterator[STTEvent]:
        """Return an async iterator of provider-scoped STT events."""
        while True:
            event = await self._event_queue.get()
            if event is None:
                break
            yield event

    async def close(self) -> None:
        """End an active stream, then drain provider-scoped error emissions."""
        try:
            await self.end_stream()
        finally:
            try:
                await self._drain_provider_error_tasks()
            finally:
                await self._close_owned_runtime_scope_if_idle()

    async def _close_owned_runtime_scope_if_idle(self) -> None:
        scope = self._runtime_scope
        if not self._owns_runtime_scope or scope is None or not scope.empty:
            return
        await scope.close()
        if self._runtime_scope is scope:
            self._runtime_scope = None
            self._owns_runtime_scope = False

    # -- Protected helpers for subclasses ----------------------------------

    @asynccontextmanager
    async def _public_lifecycle_operation(self) -> AsyncIterator[None]:
        """Serialize lifecycle work, then join provider Error publication.

        Provider resource rollback and retained-cleanup ledgers must settle
        while the lifecycle lock is held. Error subscribers cannot be joined
        there, though: a subscriber may initiate session teardown and re-enter
        :meth:`close`. Always release the lock before draining those tasks.
        """
        try:
            async with self._lifecycle_lock:
                yield
        finally:
            await self._drain_provider_error_tasks()

    async def _drain_provider_error_tasks(self) -> None:
        """No-op hook overridden by the provider error-emitter mixin."""

    def _emit_event(self, event: STTEvent) -> None:
        """Enqueue an STTEvent for consumers of ``events()``."""
        self._event_queue.put_nowait(event)

    def _validate_audio(self, chunk: AudioChunk) -> None:
        """Reject anything but PCM16. Any sample rate is fine.

        Each provider resamples to its own target rate in ``_on_audio``, so
        callers can swap providers without matching their input rate to them.
        """
        validate_pcm16_format("STT input", chunk.format)

    def _prepare_audio(self, chunk: AudioChunk) -> AudioChunk:
        """Normalize a validated chunk before passing it to the provider hook."""
        return chunk

    # -- Hooks for subclasses to override ----------------------------------

    async def _on_start(self) -> None:
        """Called when a new stream starts. Override in subclass."""

    async def _on_start_failed(self) -> None:
        """Roll back resources allocated by a partial ``_on_start``."""
        await self._on_end()

    async def _on_end_cleanup(self) -> None:
        """Release resources after a failed ``_on_end`` without finalizing again."""

    async def _on_audio(self, chunk: AudioChunk) -> None:
        """Called for each audio chunk. Override in subclass."""

    async def _on_commit_segment(self) -> bool:
        """Finalize the current segment without closing the stream."""
        return False

    async def _on_end(self) -> None:
        """Called when the stream ends. Override in subclass."""

    # -- Provider metadata ----------------------------------------------------

    def version_info(self) -> dict[str, str]:
        """Return stable-shape dict identifying this provider.

        Keys: ``provider``, ``model``, ``api_version``, ``sdk_version``.
        Unknown fields are ``"unknown"`` rather than omitted.
        """
        return {
            "provider": type(self).__name__,
            "model": "unknown",
            "api_version": "unknown",
            "sdk_version": "unknown",
        }


def word_timestamps_from_words(words: Any) -> list[WordTimestamp] | None:
    """Read a provider's JSON word list, skipping entries without text or usable times."""
    if not isinstance(words, list):
        return None

    timestamps: list[WordTimestamp] = []
    for item in words:
        if not isinstance(item, dict):
            continue
        word = item.get("word")
        if not isinstance(word, str):
            word = item.get("text")
        start = item.get("start")
        end = item.get("end")
        if not isinstance(word, str) or start is None or end is None:
            continue
        try:
            start_float = float(start)
            end_float = float(end)
        except (TypeError, ValueError):
            continue
        timestamps.append(WordTimestamp(word=word, start=start_float, end=end_float))

    return timestamps or None
