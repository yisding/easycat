"""Sends the bot's audio to the transport, and knows how much of it the listener has heard.

- **Sending.** One task takes chunks from the outbound queue, no faster than the transport
  plays them. The first chunk of a reply can skip the queue.
- **Accounting.** Each delivered chunk is counted on its turn, and playback marks tell which
  of them the far end has played. A barge-in needs both to say what the caller heard.
- **Waiting.** :meth:`AudioOutput.await_drain` waits until everything is sent, and
  :meth:`AudioOutput.await_playout` until it is heard.
- **Replay.** Audio held back by a classification gate is sent once the gate opens.

:class:`~easycat.session._dtmf_burst.DtmfBursts` sends key tones through the same transport.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from easycat._internal.concurrency import SurvivorCapacityError
from easycat._internal.log_context import bind_turn
from easycat._internal.task_cohort import RuntimeMemberPolicy, RuntimeTaskAction, RuntimeTaskPolicy
from easycat._internal.teardown_budgets import (
    SESSION_AUDIO_DRAIN_TIMEOUT_S,
    SESSION_AUDIO_PLAYOUT_MARGIN_S,
    SESSION_INLINE_SEND_CANCEL_GRACE_TIMEOUT_S,
    SESSION_INLINE_SEND_TIMEOUT_S,
)
from easycat.audio.format import AudioChunk
from easycat.audio.queue import BoundedAudioQueue
from easycat.events import (
    AudioOut,
    Error,
    ErrorStage,
    EventBus,
    PlaybackMarkAck,
    TransportAudioDelivered,
    TTSAudio,
)
from easycat.providers import (
    PlaybackAcknowledgements,
    Transport,
    pending_playout_ms,
    playback_acknowledgements,
    transport_reports_audio_delivery,
)
from easycat.session._dtmf_burst import DtmfBursts
from easycat.session._turn_context import TurnContext
from easycat.session.turn_manager import TurnManager, TurnManagerState
from easycat.transports.pacing import StallWatch, TransportPacer

if TYPE_CHECKING:
    from easycat._internal.task_scope import RuntimeScope
    from easycat.session._audio_input import AudioInput
    from easycat.session._echo_reference import EchoReference
    from easycat.session._journal_sink import SessionJournalSink
    from easycat.session._run_context import RunContext
    from easycat.session._stages.transport import TransportStage
    from easycat.session._wiring import SessionWiringContext

logger = logging.getLogger(__name__)

# How often the playout waits look again: one audio frame.
_PLAYOUT_POLL_S = 0.02
# Playback that has not moved for this long is not going to finish.
_PLAYOUT_STALL_S = 2.0

# Bytes between two playback marks: an eighth of a second at 16 kHz.
_PLAYBACK_MARK_INTERVAL_BYTES = 4_000

_DRAIN_TASK_NAME = "audio_outbound_drain"
_INLINE_SEND_TASK_NAME = "audio_inline_send"
_INLINE_SEND_COHORT = "audio-inline-send"
_REPLAY_PLAYOUT_TASK_NAME = "gated_replay_playout"

# A frame is never left half sent, so cancelling the caller of the first-chunk fast path
# does not cancel the write at once. These bounds keep a dead connection from holding up
# a barge-in or a forced stop.
_INLINE_SEND_POLICY = RuntimeTaskPolicy(
    graceful=RuntimeMemberPolicy(
        cohort=_INLINE_SEND_COHORT,
        task_action=RuntimeTaskAction.FINISH,
    ),
    force=RuntimeMemberPolicy(
        cohort=_INLINE_SEND_COHORT,
        task_action=RuntimeTaskAction.CANCEL,
        hard_deadline=(
            SESSION_INLINE_SEND_TIMEOUT_S + 2 * SESSION_INLINE_SEND_CANCEL_GRACE_TIMEOUT_S
        ),
    ),
)


class _PlayoutClock:
    """Estimates when the listener finishes hearing the audio sent so far.

    Assumes each chunk plays right after the previous one. Kept per connection
    rather than per turn, because a reply sent behind a greeting plays after it.
    """

    __slots__ = ("_ends_at",)

    def __init__(self) -> None:
        self._ends_at = 0.0

    def add(self, seconds: float) -> None:
        self._ends_at = max(self._ends_at, time.monotonic()) + seconds

    def clear(self) -> None:
        self._ends_at = 0.0

    def remaining_s(self) -> float:
        return max(0.0, self._ends_at - time.monotonic())


class AudioOutput:
    """The send loop of a session, with its accounting of what was sent and heard."""

    def __init__(
        self,
        *,
        wiring: SessionWiringContext,
        transport: Transport,
        transport_stage: TransportStage,
        audio_input: AudioInput,
        turn_manager: TurnManager,
        event_bus: EventBus,
        echo: EchoReference,
        journal_sink: SessionJournalSink,
        runtime_scope: RuntimeScope,
        run_ctx: RunContext,
        no_turn: TurnContext,
        outbound_queue: BoundedAudioQueue,
    ) -> None:
        self._transport = transport
        self._send_is_nonblocking = bool(getattr(transport, "send_audio_is_nonblocking", False))
        self._transport_reports_audio_delivery = transport_reports_audio_delivery(transport)
        self._playback_ack_transport: PlaybackAcknowledgements | None = playback_acknowledgements(
            transport
        )
        self._transport_stage = transport_stage
        self._audio_input = audio_input
        self._turn_manager = turn_manager
        self._echo = echo
        self._journal_sink = journal_sink
        self._runtime_scope = runtime_scope
        self._inline_send_scope = runtime_scope.create_child("audio-inline-send")
        self._run_ctx = run_ctx
        self._no_turn = no_turn

        self._emit = wiring.emit
        self._is_running = wiring.is_running
        self._current_turn = wiring.current_turn
        self._correlation_ids = wiring.correlation_ids

        # Shared with the TTS synthesizer, which fills it.
        self._outbound_queue = outbound_queue
        self._outbound_task: asyncio.Task[None] | None = None

        # A chunk counts as in flight from the moment it leaves the queue until
        # ``send_audio`` has returned, and the output is idle once neither has any.
        self._outbound_in_flight: int = 0
        self._outbound_idle: asyncio.Event = asyncio.Event()
        self._outbound_idle.set()
        self.send_lock = asyncio.Lock()
        # The task whose event handlers run while it holds ``send_lock``.
        self._send_owner: asyncio.Task[Any] | None = None
        # Failed sends in a row, of which only the first is reported.
        self._outbound_send_failures: int = 0
        self._pacer = TransportPacer()

        self._playout_clock = _PlayoutClock()
        # Tones belong to no turn, so no turn's acknowledgement covers them.
        self._tones_sent_last = False
        # Unique in the session, because an acknowledgement can come after its turn.
        self._playback_mark_seq: int = 0

        # Replayed chunks that are still to be sent, and how many replays are filling
        # the queue right now. Meanwhile the count is ahead of the queue.
        self._replay_chunks_pending: int = 0
        self._replay_enqueue_depth: int = 0

        self.tones = DtmfBursts(
            output=self,
            transport=transport,
            transport_stage=transport_stage,
            echo=echo,
            event_bus=event_bus,
            journal_sink=journal_sink,
            runtime_scope=runtime_scope,
            run_ctx=run_ctx,
            no_turn=no_turn,
            session_id=lambda: wiring.correlation_ids()[0],
        )

    # ── Start and stop ─────────────────────────────────────────

    @property
    def task(self) -> asyncio.Task[None] | None:
        """The running send loop."""
        return self._outbound_task

    def start(self) -> asyncio.Task[None]:
        self._outbound_task = self._runtime_scope.create_journaled_task(
            self._drain_outbound_audio(),
            name=_DRAIN_TASK_NAME,
            journal_sink=self._journal_sink,
        )
        self._outbound_task.add_done_callback(self._runtime_scope.log_task_exception)
        return self._outbound_task

    async def stop(self, *, force: bool = False) -> None:
        """Cancel the send loop, and end the bursts of tones and the first-chunk write.

        A graceful stop lets both of the latter finish, within bounds.
        """
        task = self._outbound_task
        current = asyncio.current_task()
        await self.tones.stop(force=force, called_from_send_loop=current is task)
        if current is not None and task is current:
            self._runtime_scope.discard(task)
        else:
            await self._runtime_scope.cancel_and_drain(_DRAIN_TASK_NAME)
        self.tones.disconnect_pending()
        await self._echo.stop()
        await self._runtime_scope.cancel_and_drain(_REPLAY_PLAYOUT_TASK_NAME)
        if force:
            # A write that ignores its cancellation is parked by the scope. Waiting for
            # it again here would have no limit.
            registry = self._inline_send_scope.survivor_registry
            parked = registry is not None and registry.has_survivors(
                self._inline_send_scope.owner_id
            )
            if not parked:
                await self._inline_send_scope.drain_cohort(_INLINE_SEND_COHORT, force=True)
        else:
            await self._inline_send_scope.cancel_and_drain()
        self._outbound_task = None

    # ── The send loop ──────────────────────────────────────────

    async def _drain_outbound_audio(self) -> None:
        """Send queued outbound audio to the transport with backpressure."""
        while True:
            if not self._is_running() and self._outbound_queue.empty():
                break
            # Before the chunk leaves the queue, so a barge-in can flush it.
            await self._pacer.wait_for_room(self._transport, still_wanted=self._is_running)
            try:
                chunk = await self._outbound_queue.get()
            except asyncio.QueueEmpty:
                break
            replayed_chunk = self._replay_chunks_pending > 0 and chunk._easycat_replay_chunk
            turn = self._current_turn()
            # Before waiting for the lock: the chunk is no longer in the queue, and
            # ``await_drain()`` must not take that for silence.
            self.claim_send()
            try:
                async with self.send_lock:
                    await self._send_outbound_chunk(chunk, turn)
            finally:
                await self.finish_send(replayed_chunk=replayed_chunk)

        await self.flush_trailing_playback_mark()

    def claim_send(self) -> None:
        """Count a chunk as in flight. Every claim needs a :meth:`finish_send`."""
        self._outbound_in_flight += 1
        self._update_outbound_idle()

    async def finish_send(self, *, replayed_chunk: bool = False) -> None:
        """Release one claimed chunk after send and delivery accounting finish."""
        self._outbound_in_flight = max(0, self._outbound_in_flight - 1)
        self._update_outbound_idle()
        replay_pending_finished = False
        if replayed_chunk:
            self._replay_chunks_pending = max(0, self._replay_chunks_pending - 1)
            replay_pending_finished = self._replay_chunks_pending == 0
        if (
            self._replay_chunks_pending > 0
            and self._replay_enqueue_depth == 0
            and self._outbound_queue.empty()
        ):
            # A full queue dropped some of the replay, so nothing is left to count down.
            self._replay_chunks_pending = 0
            replay_pending_finished = True
        if replay_pending_finished and self._turn_manager.state == TurnManagerState.BOT_SPEAKING:
            self.finish_replay()

    def _update_outbound_idle(self) -> None:
        """Set/clear the idle event based on queue depth and in-flight sends."""
        if self._outbound_in_flight == 0 and self._outbound_queue.empty():
            self._outbound_idle.set()
        else:
            self._outbound_idle.clear()

    async def _send_outbound_chunk(self, chunk: AudioChunk, turn: TurnContext | None) -> None:
        """Deliver one claimed chunk. A failure costs this chunk, not the reply."""
        bind_turn(turn.id if turn is not None else None)
        owner = asyncio.current_task()
        self._send_owner = owner
        try:
            self.stamp(chunk, turn)
            delivered = await self._transport_stage.execute(
                chunk, self._run_ctx, turn or self._no_turn
            )
            self._outbound_send_failures = 0
            if delivered and not self._transport_reports_audio_delivery:
                await self._handle_audio_delivery(chunk, turn)
                await self._emit(
                    AudioOut(chunk=chunk, turn_id=turn.id if turn is not None else None)
                )
        except Exception as exc:
            logger.exception("Failed to send audio to transport")
            self._outbound_send_failures += 1
            if self._outbound_send_failures == 1:
                try:
                    await self._emit(Error(exception=exc, stage=ErrorStage.TTS))
                except Exception:
                    logger.debug("Failed to emit outbound send Error", exc_info=True)
        finally:
            if self._send_owner is owner:
                self._send_owner = None

    def stamp(self, chunk: AudioChunk, turn: TurnContext | None) -> None:
        """Note the chunk's session and turn on it, for a transport that reports it later."""
        session_id, _ = self._correlation_ids()
        chunk._easycat_session_id = session_id
        chunk._easycat_turn_id = turn.id if turn is not None else None
        chunk._easycat_turn_ref = turn

    def runs_on_send_path(self, task: asyncio.Task[Any]) -> bool:
        """Whether the event handlers of ``task`` run while it holds ``send_lock``."""
        return task is self._send_owner

    # ── The first chunk of a reply ─────────────────────────────

    async def try_send_first_audio_inline(self, chunk: AudioChunk) -> bool:
        """Send an uncontended first TTS frame without a queue/task handoff."""
        outbound_task = self._outbound_task
        if (
            not self._is_running()
            or outbound_task is None
            or outbound_task.done()
            or self._outbound_in_flight != 0
            or self.send_lock.locked()
            or not self._outbound_queue.empty()
        ):
            return False
        if self._send_is_nonblocking and self._transport_reports_audio_delivery:
            self.claim_send()
            try:
                async with self.send_lock:
                    if not self._can_send_first_audio_inline(outbound_task):
                        return False
                    await self._send_outbound_chunk(chunk, self._current_turn())
                return True
            finally:
                await self.finish_send()

        self.claim_send()
        turn = self._current_turn()
        ownership_started = asyncio.Event()
        try:
            send_task = await self._inline_send_scope.start_owned_task(
                _INLINE_SEND_TASK_NAME,
                lambda: self._send_first_audio_inline_owned(
                    chunk,
                    outbound_task,
                    turn,
                    ownership_started=ownership_started,
                ),
                policy=_INLINE_SEND_POLICY,
            )
        except SurvivorCapacityError:
            await self.finish_send()
            return False
        except BaseException:
            # The task releases the claim once it has started, and this does before.
            if not ownership_started.is_set():
                await self.finish_send()
            raise
        return await self._await_non_cancellable_send(
            send_task,
            timeout=SESSION_INLINE_SEND_TIMEOUT_S,
        )

    def _can_send_first_audio_inline(self, outbound_task: asyncio.Task[None]) -> bool:
        """Recheck first-frame eligibility after acquiring the send lock."""
        return (
            self._is_running()
            and self._outbound_task is outbound_task
            and not outbound_task.done()
            and self._outbound_queue.empty()
        )

    async def _send_first_audio_inline_owned(
        self,
        chunk: AudioChunk,
        outbound_task: asyncio.Task[None],
        turn: TurnContext | None,
        *,
        ownership_started: asyncio.Event,
    ) -> bool:
        """Own the send lock and in-flight count for a cancellable inline write."""
        ownership_started.set()
        try:
            async with self.send_lock:
                if not self._can_send_first_audio_inline(outbound_task):
                    return False
                await self._send_outbound_chunk(chunk, turn)
                return True
        finally:
            await self.finish_send()

    async def _await_non_cancellable_send(
        self,
        task: asyncio.Task[bool],
        *,
        timeout: float,
    ) -> bool:
        """Wait for a write that a cancelled caller may leave only when it has ended.

        A healthy write takes as long as the transport needs. Once the caller is
        cancelled, the write gets ``timeout`` to finish, then its own cancellation,
        and then the transport is disconnected under it.
        """
        cancellation: asyncio.CancelledError | None = None
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError as exc:
                current = asyncio.current_task()
                if current is None or not current.cancelling():
                    raise
                cancellation = cancellation or exc
                break

        if cancellation is None:
            return task.result()

        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except TimeoutError:
            task.cancel()
            done, _ = await asyncio.wait(
                {task},
                timeout=SESSION_INLINE_SEND_CANCEL_GRACE_TIMEOUT_S,
            )
            if not done:
                await self._terminate_stalled_inline_send()
                done, _ = await asyncio.wait(
                    {task},
                    timeout=SESSION_INLINE_SEND_CANCEL_GRACE_TIMEOUT_S,
                )
            if not done:
                logger.warning("Cancelled inline transport audio send remains lifecycle-owned")

        raise cancellation

    async def _terminate_stalled_inline_send(self) -> None:
        """Disconnect the transport, because its write does not return."""
        try:
            async with asyncio.timeout(SESSION_INLINE_SEND_CANCEL_GRACE_TIMEOUT_S):
                await self._transport.disconnect()
        except TimeoutError:
            logger.warning("Transport disconnect timed out while cancelling inline audio")
        except Exception:
            logger.exception("Transport disconnect failed while cancelling inline audio")

    # ── What was sent, and what was heard ──────────────────────

    async def on_audio_delivered(self, event: TransportAudioDelivered) -> None:
        """Count audio that a buffering transport has now sent for good."""
        if event.chunk._easycat_dtmf_tone:
            await self.tones.on_tone_delivered(event.chunk)
            return

        active = self._current_turn()
        turn = None
        if isinstance(event.turn_ref, TurnContext):
            turn = event.turn_ref
        elif active is not None and event.turn_id in (None, active.id):
            turn = active
        elif event.session_id is None:
            # The transport named neither a session nor the active turn, so
            # nothing says which reply this audio was.
            return

        turn_id = event.turn_id or (turn.id if turn is not None else None)
        await self._handle_audio_delivery(event.chunk, turn)
        await self._emit(AudioOut(chunk=event.chunk, turn_id=turn_id))

    async def _handle_audio_delivery(self, chunk: AudioChunk, turn: TurnContext | None) -> None:
        """Count one delivered chunk, and mark its position every so often."""
        await self._echo.feed_sent(chunk, turn)
        self._playout_clock.add(chunk.duration_ms / 1000.0)
        self._tones_sent_last = False
        # ``_no_turn`` lives as long as the session, so nothing is counted on it.
        if turn is None or turn is self._no_turn:
            return

        turn.record_audio_sent(len(chunk.data), chunk.duration_ms)
        if not chunk.data or self._playback_ack_transport is None:
            return

        if turn.bytes_since_last_mark >= _PLAYBACK_MARK_INTERVAL_BYTES or (
            turn.bytes_since_last_mark > 0
            and self._turn_manager.state != TurnManagerState.BOT_SPEAKING
            and self._outbound_queue.empty()
        ):
            turn.bytes_since_last_mark = 0
            await self._send_playback_mark(turn)

    def tone_delivered(self, chunk: AudioChunk) -> None:
        """Count a DTMF tone, which belongs to no turn."""
        self._playout_clock.add(chunk.duration_ms / 1000.0)
        self._tones_sent_last = True

    async def flush_trailing_playback_mark(self, turn: TurnContext | None = None) -> None:
        """Mark the last bytes of a turn, which were too few for a mark of their own."""
        turn = turn or self._current_turn()
        if turn and turn.bytes_since_last_mark > 0 and self._playback_ack_transport is not None:
            turn.bytes_since_last_mark = 0
            await self._send_playback_mark(turn)

    async def _send_playback_mark(self, turn: TurnContext) -> None:
        if self._playback_ack_transport is None or turn is self._no_turn:
            return
        self._playback_mark_seq += 1
        requested_mark_name = f"ec_playback_{self._playback_mark_seq}"
        turn.playback_mark_to_bytes[requested_mark_name] = turn.audio_bytes_sent
        try:
            mark_name = await self._playback_ack_transport.send_playback_mark(
                name=requested_mark_name
            )
            if mark_name != requested_mark_name:
                acked_bytes = turn.playback_mark_to_bytes.pop(requested_mark_name, None)
                if acked_bytes is not None:
                    turn.playback_mark_to_bytes[mark_name] = acked_bytes
        except Exception:
            turn.playback_mark_to_bytes.pop(requested_mark_name, None)
            logger.debug("Failed to send playback mark", exc_info=True)

    def on_playback_ack(self, event: PlaybackMarkAck) -> None:
        """Track acknowledged playout byte positions for the active turn."""
        if self.tones.on_playback_ack(event):
            return
        turn = self._current_turn()
        if not turn:
            return
        acked_bytes = turn.playback_mark_to_bytes.pop(event.mark_name, None)
        if acked_bytes is None or event.retired:
            # A retired mark is settled, but it confirms no playout position.
            return
        if turn.playback_ack_log and acked_bytes < turn.playback_ack_log[-1][1]:
            acked_bytes = turn.playback_ack_log[-1][1]
        turn.playback_ack_log.append((event.timestamp, acked_bytes))

    def forget_unplayed_audio(self) -> None:
        """Stop expecting audio that the transport has discarded."""
        self._playout_clock.clear()
        self.tones.forget_unplayed()

    # ── Waiting for playback ───────────────────────────────────

    async def await_drain(self, timeout: float = SESSION_AUDIO_DRAIN_TIMEOUT_S) -> None:
        """Wait until everything queued has been sent, and a local speaker has played it.

        ``timeout`` is for output that has stopped moving. A long reply that is still
        playing takes as long as it takes, because the speaker says how much it has left.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        if not await self._await_outbound_idle_while_moving(lambda: True, stall_timeout=timeout):
            return
        remaining_ms = pending_playout_ms(self._transport)
        if remaining_ms is not None and remaining_ms > 0:
            deadline = max(
                deadline,
                loop.time() + remaining_ms / 1000.0 + SESSION_AUDIO_PLAYOUT_MARGIN_S,
            )
        await self._await_playout_drain(deadline)

    async def _await_playout_drain(self, deadline: float) -> None:
        """Wait until the transport's local playout buffer empties or time runs out.

        No-op for transports that do not expose ``pending_playout_ms``.
        """
        loop = asyncio.get_running_loop()
        while True:
            remaining = pending_playout_ms(self._transport)
            if remaining is None or remaining <= 0:
                return
            if loop.time() >= deadline:
                logger.warning("Transport playout drain timed out")
                return
            await asyncio.sleep(0.01)

    async def await_playout(
        self,
        turn: TurnContext | None,
        *,
        still_wanted: Callable[[], bool],
        confirm: bool = False,
    ) -> None:
        """Wait until the listener has heard the audio queued for ``turn``.

        Synthesis usually finishes long before playback does: TTS services
        produce speech faster than it is spoken, and the transport, the browser
        or the phone provider buffers the difference. The bot is still talking
        until that buffer runs out.

        A transport with a ``pending_playout_ms`` hook reports its own buffer.
        For the rest the end is estimated from when each chunk was sent and how
        long it lasts, and playback acknowledgements end the wait early.
        ``confirm=True`` additionally gives a transport that acknowledges
        playback a short margin to acknowledge the last byte, for callers about
        to do something that would discard unheard audio.

        Returns early once ``still_wanted()`` is false or nobody is listening any
        more. Unlike :meth:`await_drain`, the wait has no fixed limit, because a
        long reply takes long to play; it gives up only when playback stops.
        """
        caller = self._audio_input
        if not await self._await_outbound_idle_while_moving(
            lambda: still_wanted() and not caller.call_has_ended,
            stall_timeout=SESSION_AUDIO_DRAIN_TIMEOUT_S,
        ):
            return
        await self.flush_trailing_playback_mark(turn)
        ack_deadline = (
            time.monotonic() + self._remaining_playout_s(turn) + SESSION_AUDIO_PLAYOUT_MARGIN_S
        )
        playback = StallWatch(_PLAYOUT_STALL_S)
        while still_wanted() and not caller.caller_has_left:
            remaining = self._remaining_playout_s(turn)
            if remaining <= 0:
                acknowledged = not (confirm and self._playback_ack_outstanding(turn))
                if acknowledged or time.monotonic() >= ack_deadline:
                    return
            elif playback.stalled(remaining):
                logger.warning("Transport playback stopped with %.1fs unheard", remaining)
                return
            await asyncio.sleep(min(remaining, _PLAYOUT_POLL_S) or _PLAYOUT_POLL_S)

    def _playback_ack_outstanding(self, turn: TurnContext | None) -> bool:
        """Whether an acknowledging transport has yet to confirm all of ``turn``."""
        return (
            turn is not None
            and self._playback_ack_transport is not None
            and turn.audio_bytes_sent > 0
            and not turn.all_sent_audio_acknowledged
        )

    async def _await_outbound_idle_while_moving(
        self,
        still_wanted: Callable[[], bool],
        *,
        stall_timeout: float,
    ) -> bool:
        """Wait for the outbound queue to empty; return ``False`` if it stalls.

        Synthesis is over by now, so the queue only gets shorter, and while the
        next chunk waits for room in the transport, the transport's buffer does.
        """
        unsent = StallWatch(stall_timeout)
        while still_wanted():
            if self._outbound_task is None or self._outbound_task.done():
                return True
            self._update_outbound_idle()
            if self._outbound_idle.is_set():
                return True
            transport_ms = pending_playout_ms(self._transport) or 0.0
            if unsent.stalled((self._outbound_queue.qsize(), transport_ms)):
                logger.warning("Outbound queue drain timed out after %.1fs", stall_timeout)
                return False
            try:
                await asyncio.wait_for(self._outbound_idle.wait(), timeout=_PLAYOUT_POLL_S)
            except TimeoutError:
                pass
        return False

    def _remaining_playout_s(self, turn: TurnContext | None) -> float:
        """Seconds of sent audio the listener has yet to hear."""
        reported_ms = pending_playout_ms(self._transport)
        if reported_ms is not None:
            return max(0.0, reported_ms / 1000.0)
        if turn is not None and turn.all_sent_audio_acknowledged and not self._tones_sent_last:
            return 0.0
        return self._playout_clock.remaining_s()

    # ── Replay after a classification gate ─────────────────────

    async def gated_replay(self, events: list[Any]) -> None:
        """Send the TTS audio that a classification gate held back.

        The bot counts as speaking meanwhile, so the caller can barge in. A second call,
        for audio that reached the gate late, adds to a replay that is still running.
        """
        already_replaying = self._turn_manager.state == TurnManagerState.BOT_SPEAKING
        if not already_replaying:
            self._outbound_queue.flush()
        chunks = [ev.chunk for ev in events if isinstance(ev, TTSAudio)]
        if chunks:
            # The count is raised before the chunks are queued. Without the depth,
            # ``finish_send`` would see a count without a queue and end the replay.
            self._replay_enqueue_depth += 1
            try:
                self._replay_chunks_pending += len(chunks)
                if not already_replaying:
                    await self._turn_manager.bot_started_speaking()
                for chunk in chunks:
                    # Other audio can share the queue, and must not count down the replay.
                    chunk._easycat_replay_chunk = True
                    await self._outbound_queue.put(chunk)
            finally:
                self._replay_enqueue_depth -= 1
                await self._reconcile_abandoned_replay()

    async def _reconcile_abandoned_replay(self) -> None:
        """End a replay that was cancelled before it queued anything.

        Nothing would be sent that could end it, and the bot would count as speaking
        for good.
        """
        if self._replay_enqueue_depth != 0:
            return
        if self._replay_chunks_pending <= 0 or not self._outbound_queue.empty():
            return
        # Zero the tally before awaiting so the state stays consistent even if
        # a cancelled caller cuts the emit short.
        self._replay_chunks_pending = 0
        if self._turn_manager.state == TurnManagerState.BOT_SPEAKING:
            await self._turn_manager.bot_stopped_speaking()

    @property
    def is_replaying(self) -> bool:
        """Whether replayed audio is still to be sent."""
        return self._replay_chunks_pending > 0

    def finish_replay(self) -> None:
        """Leave BOT_SPEAKING once the replayed audio has been heard.

        Runs as its own task because the caller is the outbound drain loop,
        which has to keep sending while the far end plays what it buffered.
        """
        activity = self._turn_manager.capture_activity()
        turn = self._current_turn()

        def _still_replaying() -> bool:
            return (
                activity.guard()
                and self._turn_manager.state == TurnManagerState.BOT_SPEAKING
                and self._replay_chunks_pending == 0
            )

        async def _finish() -> None:
            await self.await_playout(turn, still_wanted=_still_replaying)
            if _still_replaying():
                await self._turn_manager.bot_stopped_speaking()

        task: asyncio.Task[None] = self._runtime_scope.create_task(
            _REPLAY_PLAYOUT_TASK_NAME, _finish()
        )
        task.add_done_callback(self._runtime_scope.log_task_exception)

    def forget_replay(self) -> None:
        """Stop counting a replay whose audio was flushed with the queue."""
        self._replay_chunks_pending = 0


__all__ = ["AudioOutput"]
