"""Owns TTS payload preparation and synthesis for a Session.

Responsibilities:

- Apply output processors (markdown stripping, phonetic replacement,
  pauses) to raw agent text and produce a :class:`TTSInput` payload.
- Drive the underlying :class:`TTSSynthesizer` to produce audio chunks
  and feed them to the outbound audio queue owned by :class:`AudioRouter`.
- Provide the single-shot :meth:`synthesize_bypass` path used by
  greeting announcements.
- Track the in-flight synthesis task so cancellation can target it.
- Reserve the future :meth:`_synthesize_sentences` private hook for
  sentence-level pipelining.

Outbound queue ownership note: the :class:`BoundedAudioQueue` that
carries TTS audio out to the transport lives on :class:`Session`
because :class:`Session.start` may rebuild it when the previous queue
was closed.  :class:`AudioRouter` holds the live reference for draining
and :class:`TTSSynthesizer` (owned by this scheduler) holds the same
reference for writing.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING, Any

from easycat._bounded_queue import BoundedAudioQueue
from easycat._tts_synthesizer import TTSSynthesizer, TTSSynthResult
from easycat.cancel import CancelToken
from easycat.events import EventBus
from easycat.llm_output_processing import (
    LLMOutputProcessor,
    apply_output_processors,
)
from easycat.runtime.context import RunContext
from easycat.session._journal_sink import SessionJournalSink
from easycat.session.interruption import RewrittenTTSInput
from easycat.stages.tts import TTSStage
from easycat.timeouts import TimeoutConfig
from easycat.tts.input import TTSInput, resolve_tts_input_policy, strip_ssml_tags
from easycat.turn_manager import TurnManager, TurnManagerState

if TYPE_CHECKING:
    from easycat._epoch import Lease
    from easycat._turn_context import TurnContext
    from easycat.session._audio_router import AudioRouter
    from easycat.session._wiring import SessionWiringContext

logger = logging.getLogger(__name__)


class TTSScheduler:
    """Prepares and synthesizes TTS payloads for a Session."""

    def __init__(
        self,
        *,
        wiring: SessionWiringContext,
        tts_stage: TTSStage,
        turn_manager: TurnManager,
        event_bus: EventBus,
        journal_sink: SessionJournalSink,
        run_ctx: RunContext,
        no_turn: TurnContext,
        audio_router: AudioRouter,
        outbound_queue: BoundedAudioQueue,
        timeout_config: TimeoutConfig | None,
        audio_gate: Callable[[], bool] | None,
        # Config
        output_processors: list[LLMOutputProcessor],
        strip_markdown_enabled: bool,
    ) -> None:
        self._tts_getter = wiring.tts
        self._tts_stage = tts_stage
        self._turn_manager = turn_manager
        self._event_bus = event_bus
        self._journal_sink = journal_sink
        self._run_ctx = run_ctx
        self._no_turn = no_turn
        self._audio_router = audio_router

        self._output_processors = output_processors
        self._strip_markdown = strip_markdown_enabled

        self._current_turn = wiring.current_turn
        self._capture_identity = wiring.capture_identity
        self._is_gated = wiring.is_gated
        self._session_actions = wiring.session_actions
        self._drain_session_actions = wiring.drain_session_actions
        self._clear_turn = wiring.clear_turn

        self._synth = TTSSynthesizer(
            tts=wiring.tts(),
            event_bus=event_bus,
            outbound_queue=outbound_queue,
            timeout_config=timeout_config,
            correlation_ids=wiring.correlation_ids,
            audio_gate=audio_gate,
            direct_first_audio=audio_router.try_send_first_audio_inline,
        )
        self._synth.bind_stage(
            tts_stage,
            run_ctx_getter=lambda: self._run_ctx,
            turn_getter=lambda: self._current_turn() or self._no_turn,
        )

        self._current_tts_task: asyncio.Task[None] | None = None
        #: Child task -> the task that spawned it, for helper tasks that run
        #: on behalf of a turn task (the streaming agent and TTS consumers and
        #: their synthesis tasks). Lets cancellation recognize a caller that
        #: runs *inside* the active turn task, not just as that task itself.
        self._turn_child_parents: dict[asyncio.Task[Any], asyncio.Task[Any]] = {}
        self._playback_suppressed: bool = False

    # ── Properties ─────────────────────────────────────────────

    @property
    def is_playback_suppressed(self) -> bool:
        return self._playback_suppressed

    def set_playback_suppressed(self, value: bool) -> None:
        self._playback_suppressed = value

    @property
    def active_turn_task(self) -> asyncio.Task[None] | None:
        """The in-flight ``TurnRunner.on_turn_ended`` task for the active turn.

        This is the *whole* end-of-turn coroutine (STT finalize → agent stream →
        TTS), not just the TTS synthesis step. Cancelling it aborts the agent
        stream, so ``Session.cancel_tts_playback`` must leave it running.
        """
        return self._current_tts_task

    @active_turn_task.setter
    def active_turn_task(self, task: asyncio.Task[None] | None) -> None:
        self._current_tts_task = task

    @property
    def strip_markdown_enabled(self) -> bool:
        return self._strip_markdown

    @property
    def synthesizer(self) -> TTSSynthesizer:
        """Underlying :class:`TTSSynthesizer` for low-level access.

        Session ``start()`` uses this to swap the outbound queue when
        rebuilding the queue after a prior teardown.
        """
        return self._synth

    def replace_outbound_queue(self, queue: BoundedAudioQueue) -> None:
        """Point the underlying synthesizer at a rebuilt outbound queue.

        Session.start() re-creates the queue after a prior teardown; this
        keeps the producer side (the synthesizer) pointed at the same
        instance the :class:`AudioRouter` drains, without Session reaching
        into synthesizer internals.
        """
        self._synth.replace_outbound_queue(queue)

    # ── Payload preparation ────────────────────────────────────

    def prepare(self, text: str, *, is_streaming: bool, is_final: bool) -> TTSInput:
        original_payload = TTSInput(text=text, format="plain")
        payload = original_payload
        processed_payload = apply_output_processors(
            payload,
            self._output_processors,
            is_final=is_final,
            is_streaming=is_streaming,
        )
        payload = processed_payload
        input_policy = resolve_tts_input_policy(self._tts_getter())
        ssml_downgraded = processed_payload.format == "ssml" and not input_policy.accepts("ssml")
        if ssml_downgraded:
            payload = TTSInput(text=strip_ssml_tags(processed_payload.text), format="plain")
        self._record_tts_payload_prepared(
            original_text=original_payload.text,
            original_format=original_payload.format,
            prepared_payload=payload,
            ssml_downgraded=ssml_downgraded,
            is_streaming=is_streaming,
            is_final=is_final,
        )
        if payload.text != text:
            return RewrittenTTSInput(payload.text, payload.format, agent_text=text)
        return payload

    # ── Synthesis ──────────────────────────────────────────────

    async def finalize_speaking_turn(
        self,
        turn: TurnContext | None,
        *,
        identity: Lease[TurnContext | None] | None = None,
        activity: Lease[TurnManagerState] | None = None,
    ) -> bool:
        """Run the end-of-turn actions → playout → stop → clear sequence.

        The single owner of the bot-speaking stop / turn-clear decision:
        the streaming agent path (``TurnRunner._process_tts``) calls this
        so the barge-in / clear semantics live in exactly one place.

        The manager stays in BOT_SPEAKING until the listener has heard the
        reply, not merely until it has been synthesized. Speech during that
        tail is therefore a barge-in: it flushes the queue, clears the
        transport and corrects the agent's memory, like any other barge-in. A
        session that cannot notice such speech waits only until everything has
        been sent, because it hears the caller again once the manager is idle.

        Pending session actions (end_call, transfer) are drained first; the
        Session makes the ones that would cut the audio off wait for playout.
        Since both waits can yield to cancellation-resistant application
        cleanup or a barge-in, every later manager transition is guarded
        against a successor.

        The turn pointer is only cleared while the captured identity remains
        current and the exact bot-speaking transition still owns the manager
        activity. Replacement or same-object/state republication fences the
        stale finalizer.

        Returns ``True`` if a drained session action signalled that the
        session should stop.
        """
        identity = identity or self._capture_identity()
        activity = activity or self._turn_manager.capture_activity()
        should_stop = await self._drain_session_actions()
        settled_activity: Lease[TurnManagerState] | None = None
        try:
            still_speaking = partial(self._still_speaking, turn, identity, activity)
            if not still_speaking():
                return should_stop
            if self._audio_router.hears_caller_during_playback:
                await self._audio_router.await_playout(turn, still_wanted=still_speaking)
            else:
                await self._audio_router.await_drain()
                if still_speaking():
                    await self._audio_router.flush_trailing_playback_mark(turn)
            if still_speaking():
                settled_activity = await self._turn_manager.bot_stopped_speaking()
        finally:
            actions = self._session_actions()
            if actions is not None:
                actions.clear_no_interrupt()
        if (
            self._turn_is_current(turn, identity)
            and settled_activity is not None
            and self._activity_is_current(settled_activity, TurnManagerState.IDLE)
        ):
            self._clear_turn()
        return should_stop

    def _still_speaking(
        self,
        turn: TurnContext | None,
        identity: Lease[TurnContext | None],
        activity: Lease[TurnManagerState],
    ) -> bool:
        """Whether ``turn`` is still the one the bot is speaking for."""
        return self._turn_is_current(turn, identity) and self._activity_is_current(
            activity, TurnManagerState.BOT_SPEAKING
        )

    def _turn_is_current(
        self,
        turn: TurnContext | None,
        identity: Lease[TurnContext | None],
    ) -> bool:
        """Whether a finalizer's captured identity still owns ``turn``."""
        return identity.value is turn and identity.guard()

    @staticmethod
    def _activity_is_current(
        activity: Lease[TurnManagerState],
        state: TurnManagerState,
    ) -> bool:
        """Whether a finalizer still owns the expected manager activity."""
        return activity.value is state and activity.guard()

    async def synthesize_bypass(self, text: str) -> None:
        """Synthesize text via TTS, bypassing the classification gate.

        Used for hold audio and screening responses that must reach the
        transport even while the gate is closed.
        """
        await self._synth.synthesize(text, token=None, bypass_gate=True)

    async def begin_synthesis_with_bot_start(
        self,
        payload: TTSInput,
        token: CancelToken | None,
        *,
        is_active: Callable[[], bool] | None,
        lifecycle_ready: asyncio.Future[bool] | None = None,
        activity_started: Callable[[Lease[TurnManagerState]], None] | None = None,
        progress: TTSSynthResult | None = None,
    ) -> asyncio.Task[TTSSynthResult]:
        """Start provider work while dispatching ``BotStartedSpeaking``.

        The provider request starts first and may receive its first event while
        agent-delta and lifecycle handlers run. A synthesizer barrier keeps
        that event private until the optional first-payload admission future
        succeeds and every ``BotStartedSpeaking`` handler completes. If either
        dispatch fails or is cancelled, speculative synthesis is drained.
        """
        barrier = asyncio.Event()
        task = asyncio.create_task(
            self._synth.synthesize(
                payload,
                token,
                is_active=is_active,
                start_barrier=barrier,
                progress=progress,
            )
        )
        self.adopt_turn_child_task(task)

        try:
            # Give the provider task one loop turn to issue its network request
            # and settle on either network I/O or the first-event barrier. Keep
            # the yield inside the cleanup guard because cancellation can land
            # at this first suspension point.
            await asyncio.sleep(0)
            if lifecycle_ready is not None:
                allowed = await asyncio.shield(lifecycle_ready)
                if not allowed:
                    task.cancel()
                    barrier.set()
                    await asyncio.gather(task, return_exceptions=True)
                    return task
            # The lifecycle wait above can run arbitrary event handlers. An
            # exact identity/activity guard must still admit this turn before
            # it publishes BOT_SPEAKING; cancellation is only cooperative and
            # cannot stand in for this commit boundary.
            if is_active is not None and not is_active():
                task.cancel()
                barrier.set()
                await asyncio.gather(task, return_exceptions=True)
                return task
            activity = await self._turn_manager.bot_started_speaking()
            if activity is not None and activity_started is not None:
                activity_started(activity)
        except BaseException:
            task.cancel()
            barrier.set()
            await asyncio.gather(task, return_exceptions=True)
            raise

        barrier.set()
        return task

    async def _synthesize_sentences(
        self,
        payloads: object,
        cancel_token: CancelToken | None,
        turn: TurnContext,
    ) -> object:
        """Reserved private placeholder for sentence-level pipelining.

        Not yet implemented — current behaviour is one-at-a-time synthesis
        driven by ``TurnRunner._process_tts`` via ``synthesizer.synthesize``.
        Kept private so the scheduler's public surface only advertises
        implemented methods; the hook exists so the pipelining change is a
        local one when it lands.
        """
        raise NotImplementedError("sentence-level TTS pipelining is not implemented yet")

    # ── Cancellation ───────────────────────────────────────────

    def adopt_turn_child_task(self, child: asyncio.Task[Any]) -> None:
        """Record that ``child`` runs on behalf of the calling task.

        The streaming turn spawns helper tasks (agent consumer, TTS consumer,
        speculative synthesis) that the turn task awaits. Event handlers and
        error paths run inside those helpers, so a cancel issued from one of
        them must treat the enclosing turn task like ``asyncio.current_task()``:
        cancelling it would cancel the caller's own awaiter, and awaiting it
        from inside its own child is a circular wait.
        """
        parent = asyncio.current_task()
        if parent is None or child.done():
            return
        self._turn_child_parents[child] = parent
        child.add_done_callback(self._forget_turn_child_task)

    def _forget_turn_child_task(self, child: asyncio.Task[Any]) -> None:
        self._turn_child_parents.pop(child, None)

    def enclosing_turn_tasks(self) -> set[asyncio.Task[Any]]:
        """The calling task plus every turn task it runs inside.

        Walks the adopted-child chain upward, so a handler running in a
        streaming turn's TTS consumer reports both the consumer and the
        ``on_turn_ended`` task that awaits it. Teardown must neither cancel
        nor await any of these from the caller.
        """
        enclosing: set[asyncio.Task[Any]] = set()
        current = asyncio.current_task()
        while current is not None and current not in enclosing:
            enclosing.add(current)
            current = self._turn_child_parents.get(current)
        return enclosing

    def _caller_runs_inside(self, task: asyncio.Task[Any]) -> bool:
        """Whether the calling task is ``task`` or one of its adopted children."""
        return task in self.enclosing_turn_tasks()

    def request_turn_cancel(self) -> asyncio.Task[None] | None:
        """Synchronously cancel and capture the active turn task.

        Returns the exact task that was active at the cutoff boundary.  A
        detached barge-in cleanup can later drain that captured task without
        accidentally cancelling a successor turn installed in the meantime.
        A caller running inside the turn task (directly or from one of its
        adopted child tasks) never cancels its own enclosing turn, and gets
        ``None`` back: the turn winds down cooperatively once the caller
        returns, and handing the task to a detached drain (a fresh task that
        is not adopted) would make that drain wait on the caller's own
        awaiter.
        """
        task = self._current_tts_task
        if task is None or task.done():
            return task
        if self._caller_runs_inside(task):
            return None
        task.cancel()
        return task

    async def finish_turn_cancel(self, task: asyncio.Task[None] | None) -> None:
        """Cancel provider work and drain the task captured at cutoff."""
        await self._synth.cancel()
        if task is None or task.done() or self._caller_runs_inside(task):
            return
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001, S110 intentional boundary or best-effort cleanup
            pass

    async def cancel(self) -> None:
        task = self.request_turn_cancel()
        await self.finish_turn_cancel(task)

    # ── Journal helpers ────────────────────────────────────────

    def _record_markdown_strip(
        self,
        *,
        phase: str,
        original_text: str,
        stripped_text: str,
        turn_id: str | None = None,
    ) -> None:
        """Append a journal record when final-response markdown stripping runs."""
        self._journal_sink.append_record(
            name="markdown_stripped",
            turn_id=turn_id,
            data={
                "phase": phase,
                "changed": original_text != stripped_text,
                "original_text": original_text,
                "stripped_text": stripped_text,
            },
        )

    def _record_tts_payload_prepared(
        self,
        *,
        original_text: str,
        original_format: str,
        prepared_payload: TTSInput,
        ssml_downgraded: bool,
        is_streaming: bool,
        is_final: bool,
        turn_id: str | None = None,
    ) -> None:
        self._journal_sink.append_record(
            name="tts_payload_prepared",
            turn_id=turn_id,
            data={
                "is_streaming": is_streaming,
                "is_final": is_final,
                "changed": (
                    original_text != prepared_payload.text
                    or original_format != prepared_payload.format
                ),
                "original_text": original_text,
                "original_format": original_format,
                "prepared_text": prepared_payload.text,
                "prepared_format": prepared_payload.format,
                "processors": [type(processor).__name__ for processor in self._output_processors],
                "ssml_downgraded": ssml_downgraded,
            },
        )
