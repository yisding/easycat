"""Speaks the text of the agent, and stops speaking it.

It runs the output processors over the text, has the :class:`TTSSynthesizer` put
the audio on the outbound queue, and ends or cancels the turn that speaks.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING, Any

from easycat.audio.queue import BoundedAudioQueue
from easycat.cancel import CancelToken
from easycat.events import EventBus
from easycat.session._journal_sink import SessionJournalSink
from easycat.session._run_context import RunContext
from easycat.session._stages.tts import TTSStage
from easycat.session._tts_synthesizer import TTSSynthesizer, TTSSynthResult
from easycat.session.interruption import RewrittenTTSInput
from easycat.session.turn_manager import TurnManager, TurnManagerState
from easycat.text.processors import (
    LLMOutputProcessor,
    apply_output_processors,
)
from easycat.timeouts import TimeoutConfig
from easycat.tts.input import TTSInput, resolve_tts_input_policy, strip_ssml_tags

if TYPE_CHECKING:
    from easycat._internal.epoch import Lease
    from easycat.session._audio_input import AudioInput
    from easycat.session._audio_output import AudioOutput
    from easycat.session._turn_context import TurnContext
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
        audio_input: AudioInput,
        audio_output: AudioOutput,
        outbound_queue: BoundedAudioQueue,
        timeout_config: TimeoutConfig | None,
        audio_gate: Callable[[], bool] | None,
        # Config
        output_processors: list[LLMOutputProcessor],
        strip_markdown_enabled: bool,
    ) -> None:
        self._tts_getter = wiring.tts
        self._turn_manager = turn_manager
        self._journal_sink = journal_sink
        self._run_ctx = run_ctx
        self._no_turn = no_turn
        self._audio_input = audio_input
        self._audio_output = audio_output

        self._output_processors = output_processors
        self._strip_markdown = strip_markdown_enabled

        self._current_turn = wiring.current_turn
        self._capture_identity = wiring.capture_identity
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
            direct_first_audio=audio_output.try_send_first_audio_inline,
        )
        self._synth.bind_stage(
            tts_stage,
            run_ctx_getter=lambda: self._run_ctx,
            turn_getter=lambda: self._current_turn() or self._no_turn,
        )

        self._current_tts_task: asyncio.Task[None] | None = None
        #: The helper tasks of a turn, each with the task that waits for it.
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
        """The ``TurnRunner.on_turn_ended`` task: the agent's stream and the TTS both."""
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
        """End a turn that spoke: run its actions, wait for the playout, and clear it.

        The manager stays in BOT_SPEAKING until the listener has heard the
        reply, not merely until it has been synthesized. Speech during that
        tail is therefore a barge-in: it flushes the queue, clears the
        transport and corrects the agent's memory, like any other barge-in. A
        session that cannot notice such speech waits only until everything has
        been sent, because it hears the caller again once the manager is idle.

        Another turn can begin during both waits, so this one is cleared only if
        it is still the current one. Returns whether an action ended the session.
        """
        identity = identity or self._capture_identity()
        activity = activity or self._turn_manager.capture_activity()
        should_stop = await self._drain_session_actions()
        settled_activity: Lease[TurnManagerState] | None = None
        try:
            still_speaking = partial(self._still_speaking, turn, identity, activity)
            if not still_speaking():
                return should_stop
            if self._audio_input.hears_caller_during_playback:
                await self._audio_output.await_playout(turn, still_wanted=still_speaking)
            else:
                await self._audio_output.await_drain()
                if still_speaking():
                    await self._audio_output.flush_trailing_playback_mark(turn)
            if still_speaking():
                settled_activity = await self._turn_manager.bot_stopped_speaking()
        finally:
            actions = self._session_actions()
            if actions is not None:
                actions.clear_no_interrupt()
        if (
            identity.holds(turn)
            and settled_activity is not None
            and settled_activity.holds(TurnManagerState.IDLE)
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
        return identity.holds(turn) and activity.holds(TurnManagerState.BOT_SPEAKING)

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
            # Let the provider send its request before the handlers run.
            await asyncio.sleep(0)
            if lifecycle_ready is not None:
                allowed = await asyncio.shield(lifecycle_ready)
                if not allowed:
                    task.cancel()
                    barrier.set()
                    await asyncio.gather(task, return_exceptions=True)
                    return task
            # Another turn may have begun while the handlers ran.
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

    # ── Cancellation ───────────────────────────────────────────

    def adopt_turn_child_task(self, child: asyncio.Task[Any]) -> None:
        """Note that the calling task waits for ``child``.

        An event handler in ``child`` may cancel the turn. It must not cancel or
        await the calling task then, because that one waits for the handler.
        """
        parent = asyncio.current_task()
        if parent is None or child.done():
            return
        self._turn_child_parents[child] = parent
        child.add_done_callback(self._forget_turn_child_task)

    def _forget_turn_child_task(self, child: asyncio.Task[Any]) -> None:
        self._turn_child_parents.pop(child, None)

    def enclosing_turn_tasks(self) -> set[asyncio.Task[Any]]:
        """The calling task and those that wait for it, which it must not cancel or await."""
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
        """Cancel the task of the turn and return it, for :meth:`finish_turn_cancel`.

        A caller inside that task gets ``None``: the turn ends by itself after
        the caller returns, and nobody may wait for it before that.
        """
        task = self._current_tts_task
        if task is None or task.done():
            return task
        if self._caller_runs_inside(task):
            return None
        task.cancel()
        return task

    async def finish_turn_cancel(self, task: asyncio.Task[None] | None) -> None:
        """Stop the provider, and wait for what :meth:`request_turn_cancel` returned."""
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
        original_text: str,
        stripped_text: str,
        turn_id: str | None = None,
    ) -> None:
        """Append a journal record when final-response markdown stripping runs."""
        self._journal_sink.append_record(
            name="markdown_stripped",
            turn_id=turn_id,
            data={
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
