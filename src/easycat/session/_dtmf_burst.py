"""Sends a burst of DTMF tones that nothing may split.

A phone menu reads the tones as one key sequence. So a burst waits for the speech before it,
keeps all other audio out while it is sent, and goes on when a barge-in cancels the turn that
asked for it. On a :class:`~easycat.providers.ProtectedPlayback` transport it also keeps a
barge-in from discarding tones that the transport has buffered.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, Final

from easycat._internal.log_context import bind_turn
from easycat._internal.teardown_budgets import SESSION_AUDIO_DRAIN_TIMEOUT_S
from easycat.audio.dtmf_tones import (
    DTMF_MARK_PREFIX,
    DTMFPlaybackCancelled,
    DTMFPlaybackOutcome,
    DTMFTonePlayback,
)
from easycat.audio.format import AudioChunk
from easycat.events import AudioOut, EventBus, PlaybackMarkAck
from easycat.providers import (
    PROTECTED_PLAYBACK_CHUNK_ATTR,
    ProtectedPlayback,
    Transport,
    playback_acknowledgements,
    protected_playback,
    transport_reports_audio_delivery,
)
from easycat.session._stages.capture import REDACT_CAPTURE_CHUNK_ATTR

if TYPE_CHECKING:
    from easycat._internal.task_scope import RuntimeScope
    from easycat.session._audio_output import AudioOutput
    from easycat.session._echo_reference import EchoReference
    from easycat.session._journal_sink import SessionJournalSink
    from easycat.session._run_context import RunContext
    from easycat.session._stages.transport import TransportStage
    from easycat.session._turn_context import TurnContext

logger = logging.getLogger(__name__)

# A burst on a transport that cannot name its active stream is not bound to one.
_NO_STREAM_BINDING: Final = object()
# The transport failed to name its stream, so a burst cannot tell whether it changed.
_STREAM_PROBE_FAILED: Final = object()

# A transport that reports each frame when it plays has a bounded queue. Keep at most
# this much tone audio in it, and give up when it plays nothing for this long.
_TONE_PACING_AHEAD_MS = 500.0
_TONE_PACING_STALL_S = 2.0

# How long after the last tone should have ended its completion mark may still come.
_COMPLETION_MARGIN_S = 5.0

_TASK_NAME = "dtmf_tone_playback"


class DtmfBursts:
    """The DTMF bursts of one session, sent one after the other."""

    def __init__(
        self,
        *,
        output: AudioOutput,
        transport: Transport,
        transport_stage: TransportStage,
        echo: EchoReference,
        event_bus: EventBus,
        journal_sink: SessionJournalSink,
        runtime_scope: RuntimeScope,
        run_ctx: RunContext,
        no_turn: TurnContext,
        session_id: Callable[[], str | None],
    ) -> None:
        self._output = output
        self._transport = transport
        self._transport_reports_audio_delivery = transport_reports_audio_delivery(transport)
        self._playback_ack_transport = playback_acknowledgements(transport)
        self._transport_stage = transport_stage
        self._echo = echo
        self._event_bus = event_bus
        self._journal_sink = journal_sink
        self._runtime_scope = runtime_scope
        self._run_ctx = run_ctx
        self._no_turn = no_turn
        self._session_id = session_id

        self._lock = asyncio.Lock()
        # The burst that is being sent. Handlers of its ``AudioOut`` events run on it.
        self._sending: asyncio.Task[Any] | None = None
        # How long each burst may take, for a graceful stop.
        self._budgets: dict[asyncio.Task[Any], float] = {}

        # The handles that callers can still wait on, each with its timeout, and the
        # completion marks that will resolve them.
        self._pending: dict[asyncio.Future[DTMFPlaybackOutcome], asyncio.TimerHandle | None] = {}
        self._mark_waiters: dict[str, asyncio.Future[DTMFPlaybackOutcome]] = {}
        self._mark_seq: int = 0

        # Tone audio that a reporting transport has accepted and not played yet, from
        # all bursts together.
        self._ms_in_flight: float = 0.0
        self._progress = asyncio.Event()

    # ── Sending ────────────────────────────────────────────────

    def reject_reentrant_call(self) -> None:
        """Raise when the caller runs on the outbound send path.

        ``AudioOut`` and ``Error`` handlers run on the task that holds the send lock. A
        burst awaited there would wait for that lock, and the lock's holder for the burst.
        """
        current = asyncio.current_task()
        if current is not None and self._runs_on_send_path(current):
            raise RuntimeError(
                "play_dtmf_tones() cannot be awaited from a handler on the outbound "
                "audio send path (AudioOut/Error); schedule it with asyncio.create_task()"
            )

    def _runs_on_send_path(self, task: asyncio.Task[Any]) -> bool:
        return task is self._sending or self._output.runs_on_send_path(task)

    def active_stream(self) -> object:
        """What identifies the stream that is up now, to pass to :meth:`send`.

        The caller takes it before it renders the tones: a transport can accept another
        call meanwhile, and the keys must not be pressed on that one.
        """
        probe = getattr(self._transport, "protected_playback_stream_id", None)
        if protected_playback(self._transport) is None or not callable(probe):
            return _NO_STREAM_BINDING
        try:
            return probe()
        except Exception:
            logger.debug("Failed to read the protected-playback stream", exc_info=True)
            return _STREAM_PROBE_FAILED

    async def send(
        self,
        chunks: Sequence[AudioChunk],
        *,
        key_count: int,
        duration_ms: int,
        fence_timeout_s: float,
        bound_stream: object,
        should_continue: Callable[[], bool] | None = None,
    ) -> DTMFTonePlayback:
        """Send ``chunks`` as one burst, and return once the transport has accepted them.

        The steps:

        1. wait until the queued speech has been sent;
        2. take the send lock, so that no other audio gets in between;
        3. on a ``ProtectedPlayback`` transport, wait up to ``fence_timeout_s`` until what
           it has buffered is played, and then arm its guard;
        4. send every frame;
        5. ask for a completion mark, or estimate the end if the transport has none.

        The burst is called off with :class:`DTMFPlaybackCancelled` if ``should_continue()``
        is false or ``bound_stream`` is gone when its first tone could be sent. After that
        nothing but ``stop(force=True)`` ends it, not even the cancellation of the caller.
        """
        self.reject_reentrant_call()
        task: asyncio.Task[DTMFTonePlayback] = self._runtime_scope.create_task(
            _TASK_NAME,
            self._send_owned(
                tuple(chunks),
                key_count=key_count,
                duration_ms=duration_ms,
                fence_timeout_s=fence_timeout_s,
                bound_stream=bound_stream,
                should_continue=should_continue,
            ),
        )
        self._budgets[task] = (
            SESSION_AUDIO_DRAIN_TIMEOUT_S
            + fence_timeout_s
            + duration_ms / 1000
            + _COMPLETION_MARGIN_S
        )
        task.add_done_callback(_consume_task_result)
        task.add_done_callback(lambda done: self._budgets.pop(done, None))
        return await asyncio.shield(task)

    async def _send_owned(
        self,
        chunks: tuple[AudioChunk, ...],
        *,
        key_count: int,
        duration_ms: int,
        fence_timeout_s: float,
        bound_stream: object,
        should_continue: Callable[[], bool] | None,
    ) -> DTMFTonePlayback:
        """The task behind :meth:`send`."""
        output = self._output
        async with self._lock:
            self._sending = asyncio.current_task()
            try:
                await output.await_drain()
                _raise_if_cancelled(should_continue)
                self._raise_if_stream_changed(bound_stream)
                async with output.send_lock:
                    # Again before the fence, which already reaches the stream.
                    self._raise_if_stream_changed(bound_stream)
                    guard = protected_playback(self._transport)
                    fenced = False
                    token: object | None = None
                    if guard is not None:
                        fenced = await guard.wait_playout_fence(timeout_s=fence_timeout_s)
                        if not fenced:
                            logger.debug("DTMF playout fence not confirmed; sending tones anyway")
                    # The last chance to call the burst off. No await may follow until the
                    # guard is armed, and none between the guard and the first frame.
                    _raise_if_cancelled(should_continue)
                    self._raise_if_stream_changed(bound_stream)
                    if guard is not None:
                        token = guard.begin_protected_playback(
                            max_duration_s=duration_ms / 1000 + _COMPLETION_MARGIN_S
                        )
                    completed = False
                    try:
                        with self._echo.tone_burst():
                            self._tag(chunks, token)
                            for chunk in chunks:
                                await self._wait_for_room()
                                await self._send_tone(chunk)
                            mark_name, done = await self._request_completion(
                                guard, token, duration_ms=duration_ms
                            )
                        completed = True
                    finally:
                        if not completed and guard is not None and token is not None:
                            guard.abort_protected_playback(token)
            finally:
                self._sending = None
        # Tones belong to the session, so neither record inherits the active turn.
        self._journal_sink.append_record(
            name="dtmf_tones_sent",
            data={
                "tone_count": key_count,
                "duration_ms": duration_ms,
                "mark_name": mark_name,
                "transport_kind": str(getattr(self._transport, "transport_kind", "unknown")),
                "fence": fenced,
            },
            inherit_turn_id=False,
        )
        done.add_done_callback(
            lambda fut: self._journal_sink.append_record(
                name="dtmf_tones_completed",
                data={"mark_name": mark_name, "outcome": _transport_outcome(fut)},
                inherit_turn_id=False,
            )
        )
        return DTMFTonePlayback(
            key_count=key_count,
            duration_ms=duration_ms,
            mark_name=mark_name,
            _done=done,
        )

    def _raise_if_stream_changed(self, bound_stream: object) -> None:
        """Call a burst off that would press its keys on another call."""
        if bound_stream is _NO_STREAM_BINDING:
            return
        current = self.active_stream()
        if (
            bound_stream is _STREAM_PROBE_FAILED
            or current is _STREAM_PROBE_FAILED
            or current != bound_stream
        ):
            raise DTMFPlaybackCancelled(
                "In-band DTMF burst cancelled: the media stream changed or could not be "
                "identified before any tone was sent"
            )

    def _tag(self, chunks: tuple[AudioChunk, ...], token: object | None) -> None:
        """Give each frame the guard's token, and hide it from captures if asked to."""
        chunks[-1]._easycat_dtmf_burst_end = True
        for chunk in chunks:
            if token is not None:
                setattr(chunk, PROTECTED_PLAYBACK_CHUNK_ATTR, token)
            if self._hides_digits:
                setattr(chunk, REDACT_CAPTURE_CHUNK_ATTR, True)

    @property
    def _hides_digits(self) -> bool:
        """Whether the recordings must not contain the tones, which spell out the digits."""
        return self._journal_sink.redaction == "pii"

    async def _wait_for_room(self) -> None:
        """Hold the next frame while a reporting transport has enough tones to play.

        More would overrun its queue, and it would refuse the end of the key sequence.
        A transport that plays nothing any more is an error. What it has accepted still
        counts as unplayed then: only a clear discards it, see :meth:`forget_unplayed`.
        """
        if not self._transport_reports_audio_delivery:
            return
        while self._ms_in_flight >= _TONE_PACING_AHEAD_MS:
            self._progress.clear()
            try:
                await asyncio.wait_for(self._progress.wait(), _TONE_PACING_STALL_S)
            except TimeoutError:
                raise RuntimeError(
                    "transport playout stalled; in-band DTMF burst stopped"
                ) from None

    async def _send_tone(self, chunk: AudioChunk) -> None:
        """Deliver one tone frame. The caller holds the send lock."""
        self._output.claim_send()
        reporting = self._transport_reports_audio_delivery
        # Before the send: the transport can report the frame before ``send_audio`` returns.
        if reporting:
            self._ms_in_flight += chunk.duration_ms
        accepted = False
        try:
            bind_turn(None)
            self._output.stamp(chunk, None)
            delivered = await self._transport_stage.execute(chunk, self._run_ctx, self._no_turn)
            if not delivered:
                raise RuntimeError("transport rejected DTMF audio")
            accepted = True
            if not reporting:
                await self.on_tone_delivered(chunk)
        finally:
            if reporting and not accepted:
                self._ms_in_flight = max(0.0, self._ms_in_flight - chunk.duration_ms)
            await self._output.finish_send()

    async def on_tone_delivered(self, chunk: AudioChunk) -> None:
        """Account for a tone that was sent, or that a reporting transport has played."""
        self._output.tone_delivered(chunk)
        self._echo.tone_sent(chunk.duration_ms / 1000)
        if self._transport_reports_audio_delivery:
            self._ms_in_flight = max(0.0, self._ms_in_flight - chunk.duration_ms)
            self._progress.set()
        # A reporting transport can hand back a chunk of its own, without the flag.
        hidden = self._hides_digits or getattr(chunk, REDACT_CAPTURE_CHUNK_ATTR, False)
        await self._echo.feed_sent_tone(chunk, hide_capture=hidden)
        shown = AudioChunk(data=bytes(len(chunk.data)), format=chunk.format) if hidden else chunk
        # Not through the session's emit, which would add the turn that is active.
        await self._event_bus.emit(
            AudioOut(chunk=shown, session_id=self._session_id(), turn_id=None)
        )

    def forget_unplayed(self) -> None:
        """Stop expecting tones that the transport has discarded: it never reports them."""
        self._ms_in_flight = 0.0
        self._progress.set()

    # ── Completion ─────────────────────────────────────────────

    async def _request_completion(
        self,
        guard: ProtectedPlayback | None,
        token: object | None,
        *,
        duration_ms: int,
    ) -> tuple[str | None, asyncio.Future[DTMFPlaybackOutcome]]:
        """Send the completion mark and return ``(mark_name, outcome future)``."""
        loop = asyncio.get_running_loop()
        done: asyncio.Future[DTMFPlaybackOutcome] = loop.create_future()
        if guard is not None and token is not None:
            transport_future = await guard.end_protected_playback(token)
            mark_name = getattr(token, "mark_name", None)
            self._pending[done] = None
            transport_future.add_done_callback(
                lambda fut: self._resolve(done, _transport_outcome(fut))
            )
            return (mark_name if isinstance(mark_name, str) else None), done
        ack_transport = self._playback_ack_transport
        if ack_transport is not None:
            self._mark_seq += 1
            requested = f"{DTMF_MARK_PREFIX}{self._mark_seq}"
            self._mark_waiters[requested] = done
            self._pending[done] = None
            try:
                mark_name = await ack_transport.send_playback_mark(name=requested)
            except Exception:
                logger.debug("Failed to send DTMF completion mark", exc_info=True)
                self._mark_waiters.pop(requested, None)
                self._resolve(done, "disconnected")
                return requested, done
            if done.done():
                # Acknowledged before ``send_playback_mark`` returned.
                return mark_name, done
            if mark_name != requested and self._mark_waiters.pop(requested, None) is not None:
                self._mark_waiters[mark_name] = done
            self._pending[done] = loop.call_later(
                duration_ms / 1000 + _COMPLETION_MARGIN_S,
                self._expire_mark,
                mark_name,
            )
            return mark_name, done
        self._pending[done] = loop.call_later(
            duration_ms / 1000,
            self._resolve,
            done,
            "estimated",
        )
        return None, done

    def on_playback_ack(self, event: PlaybackMarkAck) -> bool:
        """Resolve the burst whose completion mark this is. False if it is another mark."""
        waiter = self._mark_waiters.pop(event.mark_name, None)
        if waiter is None:
            return False
        # The transport retires a mark when it discards the audio before it.
        self._resolve(waiter, "disconnected" if event.retired else "played")
        return True

    def _expire_mark(self, mark_name: str) -> None:
        waiter = self._mark_waiters.pop(mark_name, None)
        if waiter is not None:
            self._resolve(waiter, "timeout")

    def _resolve(
        self,
        done: asyncio.Future[DTMFPlaybackOutcome],
        outcome: DTMFPlaybackOutcome,
    ) -> None:
        """Resolve one playback outcome once and drop its pending timer."""
        timer = self._pending.pop(done, None)
        if timer is not None:
            timer.cancel()
        if not done.done():
            done.set_result(outcome)

    # ── Stop ───────────────────────────────────────────────────

    async def stop(self, *, force: bool, called_from_send_loop: bool) -> None:
        """End the bursts. A graceful stop lets them finish, within their budgets.

        A handler that runs on the send path cannot wait for them: they need the lock
        that its own task holds. Their handles are resolved by :meth:`disconnect_pending`.
        """
        current = asyncio.current_task()
        if force:
            # First, because a send can be waiting behind a clear that the guard holds back.
            self._release_guards()
        elif not called_from_send_loop and not (current and self._runs_on_send_path(current)):
            await self._finish_bursts()
            return
        await self._runtime_scope.cancel_and_drain(_TASK_NAME)

    async def _finish_bursts(self) -> None:
        """Join pending DTMF bursts within their budget, then cancel stragglers."""
        current = asyncio.current_task()
        pending = [
            burst
            for burst in self._runtime_scope.tasks(_TASK_NAME)
            if burst is not current and not burst.done()
        ]
        if pending:
            # They run one after the other.
            budget = sum(self._budgets.get(burst, 0.0) for burst in pending)
            _done, still_pending = await asyncio.wait(pending, timeout=budget + 1.0)
            if still_pending:
                logger.warning("In-band DTMF burst did not finish during stop; cancelling it")
                self._release_guards()
                await self._runtime_scope.cancel_and_drain(_TASK_NAME)
                return
        await self._runtime_scope.drain(_TASK_NAME, suppress_errors=True)

    def _release_guards(self) -> None:
        guard = protected_playback(self._transport)
        if guard is None:
            return
        try:
            guard.abort_protected_playback(None)
        except Exception:
            logger.debug("Failed to abort protected playback", exc_info=True)

    def disconnect_pending(self) -> None:
        """Resolve every handle that is still waited on, because nothing else will."""
        self._mark_waiters.clear()
        for done in list(self._pending):
            self._resolve(done, "disconnected")


def _transport_outcome(future: asyncio.Future[Any]) -> DTMFPlaybackOutcome:
    """Map a transport playback future to an outcome (failures = disconnected)."""
    if future.cancelled() or future.exception() is not None:
        return "disconnected"
    result = future.result()
    if result in ("played", "timeout", "disconnected", "estimated"):
        return result
    return "disconnected"


def _raise_if_cancelled(should_continue: Callable[[], bool] | None) -> None:
    if should_continue is not None and not should_continue():
        raise DTMFPlaybackCancelled("In-band DTMF burst cancelled before any tone was sent")


def _consume_task_result(task: asyncio.Task[Any]) -> None:
    """Retrieve the failure of a burst whose caller was cancelled before it."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.debug("In-band DTMF burst failed: %s", type(exc).__name__)


__all__ = ["DtmfBursts"]
