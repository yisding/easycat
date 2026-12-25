"""Ask the agent for a reply, and speak it while it is still being written.

Two tasks share a queue. One reads the agent's stream and puts a payload on the queue for
each sentence (``consume_agent_stream`` does the cutting). The other turns each payload
into audio. When both are done, or the caller has cut in, the turn is settled: queued
actions run, and the agent is told how much of the reply was heard.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from easycat._internal.epoch import Lease
from easycat.agents.runner import PreparedAgentResponse
from easycat.cancel import CancelToken
from easycat.events import AgentFinal, Error, ErrorStage
from easycat.journal.records import JournalRecordKind
from easycat.session._streaming import AgentStreamResult, consume_agent_stream
from easycat.session._tts_synthesizer import TTSSynthResult
from easycat.session._turn_context import TurnContext
from easycat.session.interruption import TtsChunk, estimate_and_notify_interruption
from easycat.session.turn_manager import TurnManagerState
from easycat.text.markdown import strip_markdown
from easycat.timeouts import AgentTimeoutError, TTSTimeoutError, with_agent_timeout
from easycat.tts.input import TTSInput

if TYPE_CHECKING:
    from easycat.session._turn_parts import TurnParts

logger = logging.getLogger(__name__)


def _new_first_tts_payload_gate() -> asyncio.Future[bool]:
    """Create the per-turn first-payload admission future on the active loop."""
    return asyncio.get_running_loop().create_future()


def _tts_consumer_is_gone(st: _Reply) -> bool:
    """Whether the TTS consumer has stopped, or is about to.

    A cancelled consumer is not ``done()`` yet, but nobody reads the queue any more,
    and the agent's side would block on it.
    """
    task = st.tts_consumer_task
    if task is None:
        return False
    return task.done() or task.cancelling() > 0


@dataclass
class _Reply:
    """One reply in progress, shared by the task that writes it and the one that speaks it."""

    turn: TurnContext
    identity: Lease[TurnContext | None]
    activity: Lease[TurnManagerState]
    token: CancelToken | None
    queue: asyncio.Queue[TTSInput | None]
    #: Set once the bot has started to speak, or has nothing to say, so that
    #: ``AgentFinal`` cannot overtake ``BotStartedSpeaking``.
    first_tts_lifecycle_ready: asyncio.Event = field(default_factory=asyncio.Event)
    #: Resolves when the ``AgentDelta`` of the first payload has been handled: to
    #: ``False`` when that failed, and the payload is then not spoken.
    first_tts_payload_ready: asyncio.Future[bool] = field(
        default_factory=_new_first_tts_payload_gate
    )
    #: Set once ``AgentFinal`` was emitted or skipped. The turn is not settled before.
    agent_output_settled: asyncio.Event = field(default_factory=asyncio.Event)
    #: Set before the agent task is cancelled after an error, so that it drops the
    #: sentence it had begun.
    agent_stream_aborted: asyncio.Event = field(default_factory=asyncio.Event)
    tts_consumer_task: asyncio.Task[None] | None = None
    #: The consumer read the stop sentinel, so nothing more is coming.
    sentinel_received: bool = False
    #: The consumer received its first payload and decided gating/playback.
    synth_started: bool = False
    #: Whether the classification gate was closed at the first payload.
    gated: bool = False
    playback_started: bool = False
    #: A barge-in stopped the playback, as opposed to the reply ending by itself.
    playback_cut_short: bool = False
    should_stop: bool = False
    chunks: list[TtsChunk] = field(default_factory=list)
    error: Exception | None = None


class SpokenReply:
    """Runs the agent and the TTS for one turn at a time."""

    def __init__(self, parts: TurnParts) -> None:
        self._tts = parts.tts
        self._audio_input = parts.audio_input
        self._turn = parts.turn
        self._turn_manager = parts.turn_manager
        self._agent_stage = parts.agent_stage
        self._run_ctx = parts.run_ctx
        self._journal_sink = parts.journal_sink
        self._journal_enabled = parts.journal_enabled
        self._timeout_config = parts.timeout_config
        self._on_agent_failure = parts.config.on_agent_failure
        # How the agent learns what the caller heard of a reply that was cut off.
        self._interruption_mode = parts.config.interruption_mode
        self._interruption_latency_ms = max(0, parts.config.interruption_latency_compensation_ms)
        self._interruption_ack_stale_ms = max(0, parts.config.interruption_ack_stale_ms)
        self._interruption_ack_tail_cap_ms = max(0, parts.config.interruption_ack_tail_cap_ms)
        self._is_gated = parts.wiring.is_gated
        self._session_actions = parts.wiring.session_actions
        self._drain_session_actions = parts.wiring.drain_session_actions
        self._fence_session_actions = parts.wiring.fence_session_actions
        self._caller_id_system_message = parts.wiring.caller_id_system_message
        self._cut_off_tts_for_text_replacement = parts.wiring.cut_off_tts_for_text_replacement
        self._reset_turn_state = parts.wiring.reset_turn_state
        self._stop = parts.wiring.stop
        self._emit = parts.wiring.emit

    async def run(
        self,
        transcript: str,
        token: CancelToken | None,
        *,
        turn: TurnContext | None = None,
        identity: Lease[TurnContext | None] | None = None,
        activity: Lease[TurnManagerState] | None = None,
        prepared_response: PreparedAgentResponse | None = None,
        system_prefix_override: str | None = None,
        input_role: Literal["system", "user"] = "user",
    ) -> str:
        """Ask the agent, speak its reply while it arrives, and return its text."""
        identity = identity or self._turn.capture_identity()
        activity = activity or self._turn_manager.capture_activity()
        if turn is None:
            turn = identity.value
        assert turn is not None
        if not identity.holds(turn) or not activity.guard():
            return ""
        st = _Reply(
            turn=turn,
            identity=identity,
            activity=activity,
            token=token,
            # Bounded, so that a fast agent waits for a slow TTS. The consumer reads
            # until the sentinel, even after a TTS error, so this cannot deadlock.
            queue=asyncio.Queue(maxsize=64),
        )

        agent_result: AgentStreamResult | None = None
        accumulated_text = ""
        system_prefix = (
            system_prefix_override
            if system_prefix_override is not None
            else self._caller_id_system_message()
        )

        async def _run_agent_consumer() -> None:
            nonlocal agent_result
            agent_result = await consume_agent_stream(
                stream_factory=lambda: self._agent_stage.execute_streaming(
                    transcript,
                    self._run_ctx,
                    turn,
                    cancel_token=token,
                    system_prefix=system_prefix,
                    prepared_response=prepared_response,
                    input_role=input_role,
                    commit_guard=lambda: self._streaming_turn_is_current(st),
                ),
                cancel_token=token,
                tts_queue=st.queue,
                emit=self._emit,
                prepare_tts_payload=self._tts.prepare,
                strip_md=self._tts.strip_markdown_enabled,
                turn=turn,
                first_tts_payload_ready=st.first_tts_payload_ready,
                abort_event=st.agent_stream_aborted,
                is_active=lambda: self._streaming_turn_is_current(st),
                on_tts_replacement_conflict=self._cut_off_tts_for_text_replacement,
                consumer_gone=lambda: _tts_consumer_is_gone(st),
            )

        agent_task = asyncio.create_task(_run_agent_consumer())
        tts_task = asyncio.create_task(self._consume_tts_payloads(st))
        st.tts_consumer_task = tts_task
        # An event handler that runs in one of these can call ``cancel_turn()``,
        # which must not cancel or await the task it is called from.
        self._tts.adopt_turn_child_task(agent_task)
        self._tts.adopt_turn_child_task(tts_task)

        try:
            try:
                caught_exc = await self._await_agent_task_recording_cancel(
                    st, agent_task, tts_task
                )
                # Not inside ``_await_agent_task``: a slow handler of
                # BotStartedSpeaking must not count against the agent's timeout.
                await self._await_first_tts_lifecycle_ready(st, tts_task)
                agent_error = caught_exc or (agent_result.error if agent_result else None)
                interrupted = agent_result.interrupted if agent_result else False
                accumulated_text = agent_result.text if agent_result else ""
                structured_output = agent_result.structured_output if agent_result else None
                stream_succeeded = agent_error is None and self._streaming_turn_is_current(st)

                if self._tts.strip_markdown_enabled and accumulated_text and stream_succeeded:
                    accumulated_text = self._finalize_streamed_text(turn, accumulated_text)

                if (accumulated_text or structured_output is not None) and stream_succeeded:
                    await self._emit(
                        AgentFinal(text=accumulated_text, structured_output=structured_output)
                    )
                await self._maybe_speak_agent_failure_fallback(st, agent_error)
            finally:
                st.agent_output_settled.set()

            await self._await_tts_task_recording_cancel(st, tts_task)
        except BaseException:
            # Neither task may outlive the turn and speak into the next one.
            await self._cancel_and_drain(agent_task, tts_task)
            raise

        if agent_error is not None and st.error is not None:
            await self._emit(
                Error(
                    exception=ExceptionGroup(
                        "streaming turn failed",
                        [agent_error, st.error],
                    ),
                    stage=ErrorStage.PIPELINE,
                    turn_id=turn.id,
                )
            )

        self._record_streaming_interruption(st, interrupted=interrupted)

        if st.should_stop:
            await self._stop()
            return accumulated_text

        self._record_voice_total_latency(turn)

        # If a newer turn started (e.g. barge-in), avoid clobbering its state.
        if (
            st.identity.holds(turn)
            and st.activity.guard()
            and st.activity.value is not TurnManagerState.IDLE
        ):
            self._reset_turn_state()
        return accumulated_text

    async def _await_agent_task_recording_cancel(
        self,
        st: _Reply,
        agent_task: asyncio.Task[None],
        tts_task: asyncio.Task[None],
    ) -> Exception | None:
        try:
            return await self._await_agent_task(st, agent_task, tts_task)
        except asyncio.CancelledError:
            self._record_streaming_interruption(
                st,
                interrupted=st.turn.last_barge_in_time is not None,
                source="streaming_turn_cancelled",
            )
            raise

    async def _await_agent_task(
        self,
        st: _Reply,
        agent_task: asyncio.Task[None],
        tts_task: asyncio.Task[None],
    ) -> Exception | None:
        """Wait for the agent, no longer than its timeout. Returns the error it failed with."""
        try:
            if self._timeout_config and self._timeout_config.agent_timeout:
                await with_agent_timeout(
                    asyncio.shield(agent_task),
                    timeout=self._timeout_config.agent_timeout,
                )
            else:
                await asyncio.shield(agent_task)
        except asyncio.CancelledError:
            await self._cancel_and_drain(agent_task, tts_task)
            raise
        except Exception as exc:
            # The TTS task goes on: it settles the turn, and the ``on_agent_failure``
            # text can still be spoken before that.
            st.agent_stream_aborted.set()
            await self._cancel_and_drain(agent_task)
            if not isinstance(exc, AgentTimeoutError):
                logger.exception("Streaming agent error")
            await self._emit(Error(exception=exc, stage=ErrorStage.AGENT))
            return exc
        return None

    async def _await_first_tts_lifecycle_ready(
        self,
        st: _Reply,
        tts_task: asyncio.Task[None],
    ) -> None:
        """Wait until the bot has started to speak, or has nothing to say."""
        ready_task = asyncio.create_task(st.first_tts_lifecycle_ready.wait())
        try:
            done, _pending = await asyncio.wait(
                (ready_task, tts_task),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if ready_task in done:
                await ready_task
        except asyncio.CancelledError:
            await self._cancel_tts_for_streaming_turn(st, tts_task)
            raise
        finally:
            if not ready_task.done():
                ready_task.cancel()
                await asyncio.gather(ready_task, return_exceptions=True)

    def _finalize_streamed_text(self, turn: TurnContext, accumulated_text: str) -> str:
        """Strip the markdown from the whole reply, in the agent's history too."""
        original_text = accumulated_text
        stripped = strip_markdown(accumulated_text, normalize_code_spans=True)
        self._tts._record_markdown_strip(
            original_text=original_text,
            stripped_text=stripped,
            turn_id=turn.id,
        )
        if stripped != original_text:
            self._agent_stage.replace_last_assistant_text(
                stripped, ctx=self._run_ctx, turn_id=turn.id
            )
            return stripped
        return accumulated_text

    async def _await_tts_task_recording_cancel(
        self,
        st: _Reply,
        tts_task: asyncio.Task[None],
    ) -> None:
        """Wait for the TTS task, and tell its cancellation from our own."""
        try:
            await asyncio.shield(tts_task)
        except asyncio.CancelledError:
            current_task = asyncio.current_task()
            if current_task is None or current_task.cancelling() == 0:
                # The TTS task was cancelled on its own, so it has settled.
                return

            await self._cancel_tts_for_streaming_turn(st, tts_task)
            raise

    async def _cancel_tts_for_streaming_turn(
        self,
        st: _Reply,
        tts_task: asyncio.Task[None],
    ) -> None:
        if st.token and st.token.is_cancelled and not tts_task.done():
            # Cut off after synthesis had finished, while the caller was still
            # listening to the end of the reply.
            st.playback_cut_short = True
        await self._cancel_and_drain(tts_task)
        self._record_streaming_interruption(
            st,
            interrupted=st.turn.last_barge_in_time is not None,
            source="streaming_turn_cancelled",
        )

    @staticmethod
    async def _cancel_and_drain(*tasks: asyncio.Task[None]) -> None:
        for t in tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _consume_tts_payloads(self, st: _Reply) -> None:
        """TTS consumer task: synthesize queued payloads, then settle the turn."""
        cancelled = False
        try:
            await self._synthesize_queued_payloads(st)
        except asyncio.CancelledError:
            cancelled = True
        except TTSTimeoutError:
            # Not ``self._tts.cancel()``: that awaits the task of the turn, which
            # awaits this one.
            await self._tts.synthesizer.cancel()
        except Exception as exc:
            st.error = exc
            logger.exception("TTS streaming error")
            await self._emit(Error(exception=exc, stage=ErrorStage.TTS))

        # In case no payload got far enough to do it.
        st.first_tts_lifecycle_ready.set()

        # Read it now: once the turn is settled the next one can start, and that
        # cancels this token although the caller heard everything.
        st.playback_cut_short = bool(st.token and st.token.is_cancelled)

        if not cancelled:
            try:
                await self._discard_payloads_until_sentinel(st)
            except asyncio.CancelledError:
                cancelled = True

        while not st.queue.empty():
            remaining = st.queue.get_nowait()
            if remaining is not None:
                st.chunks.append(TtsChunk.for_payload(remaining, 0, False))

        if cancelled:
            raise asyncio.CancelledError
        await self._settle_turn_after_tts(st)

    async def _synthesize_queued_payloads(self, st: _Reply) -> None:
        """Drain the payload queue through the synthesizer until the sentinel."""
        while True:
            payload = await st.queue.get()
            if payload is None:
                st.sentinel_received = True
                st.first_tts_lifecycle_ready.set()
                break
            if not self._streaming_turn_is_current(st):
                st.first_tts_lifecycle_ready.set()
                st.chunks.append(TtsChunk.for_payload(payload, 0, False))
                break
            if st.token and st.token.is_cancelled:
                st.first_tts_lifecycle_ready.set()
                st.chunks.append(TtsChunk.for_payload(payload, 0, False))
                break
            if self._tts.is_playback_suppressed:
                # Keep reading: after ``cancel_tts_playback`` the agent goes on
                # writing, and would block once the queue is full.
                st.first_tts_lifecycle_ready.set()
                st.chunks.append(TtsChunk.for_payload(payload, 0, False))
                continue

            progress = TTSSynthResult()
            try:
                result = await self._synthesize_payload(st, payload, progress)
            except BaseException:
                # A barge-in usually lands here, part-way through a sentence, and
                # the caller has heard the part that was made.
                st.chunks.append(TtsChunk.for_payload(payload, progress.audio_bytes, False))
                raise
            if result is None:
                st.chunks.append(TtsChunk.for_payload(payload, 0, False))
                break
            st.chunks.append(
                TtsChunk.for_payload(
                    payload,
                    result.audio_bytes,
                    result.completed,
                )
            )
            if (
                result.first_audio_time is not None
                and st.turn.first_tts_audio_time is None
                and self._streaming_turn_is_current(st)
            ):
                st.turn.first_tts_audio_time = result.first_audio_time

    async def _synthesize_payload(
        self,
        st: _Reply,
        payload: TTSInput,
        progress: TTSSynthResult,
    ) -> TTSSynthResult | None:
        """Synthesize one payload; ``None`` means the turn no longer owns playback."""
        if not st.synth_started:
            try:
                return await self._synthesize_first_payload(
                    st,
                    payload,
                    lifecycle_ready=st.first_tts_payload_ready,
                    lifecycle_started=st.first_tts_lifecycle_ready,
                    progress=progress,
                )
            finally:
                st.synth_started = True
                st.first_tts_lifecycle_ready.set()
        return await self._tts.synthesizer.synthesize(
            payload,
            st.token,
            is_active=(
                None
                if self._is_gated()
                else lambda: (
                    not self._tts.is_playback_suppressed
                    and st.identity.holds(st.turn)
                    and st.activity.holds(TurnManagerState.BOT_SPEAKING)
                )
            ),
            progress=progress,
        )

    async def _synthesize_first_payload(
        self,
        st: _Reply,
        payload: TTSInput,
        *,
        lifecycle_ready: asyncio.Future[bool] | None = None,
        lifecycle_started: asyncio.Event | None = None,
        progress: TTSSynthResult | None = None,
    ) -> TTSSynthResult | None:
        """Speak the first payload, or have it held back by the classification gate."""
        # Read once: the gate can open during the synthesis, and the turn must then
        # still be settled as a gated one.
        st.gated = self._is_gated()
        if not self._streaming_turn_is_current(st):
            return None
        if st.gated:
            if lifecycle_ready is not None and not await asyncio.shield(lifecycle_ready):
                return None
            if not self._streaming_turn_is_current(st):
                return None
            return await self._tts.synthesizer.synthesize(
                payload,
                st.token,
                is_active=None,
                progress=progress,
            )

        task = await self._tts.begin_synthesis_with_bot_start(
            payload,
            st.token,
            is_active=lambda: (
                not self._tts.is_playback_suppressed and self._streaming_turn_is_current(st)
            ),
            lifecycle_ready=lifecycle_ready,
            activity_started=lambda activity: setattr(st, "activity", activity),
            progress=progress,
        )
        if lifecycle_started is not None:
            lifecycle_started.set()
        st.playback_started = st.activity.holds(TurnManagerState.BOT_SPEAKING)
        return await self._await_owned_first_synthesis(task)

    @staticmethod
    async def _await_owned_first_synthesis(
        task: asyncio.Task[TTSSynthResult],
    ) -> TTSSynthResult:
        """Wait for the synthesis; when cancelled, end it first."""
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise

    def _streaming_turn_is_current(self, st: _Reply) -> bool:
        """Whether no newer turn has taken over."""
        return st.identity.holds(st.turn) and st.activity.guard()

    @staticmethod
    async def _discard_payloads_until_sentinel(st: _Reply) -> None:
        """Keep reading after synthesis stopped early, for example on a TTS error.

        The agent may still be talking. If nobody read its payloads, a long
        reply would fill the queue and leave the agent, and then this turn,
        waiting forever.
        """
        current_task = asyncio.current_task()
        if current_task is not None and current_task.cancelling() > 0:
            # The agent does not wait for a cancelled consumer.
            return
        while not st.sentinel_received:
            payload = await st.queue.get()
            if payload is None:
                st.sentinel_received = True
            else:
                st.chunks.append(TtsChunk.for_payload(payload, 0, False))

    async def _settle_turn_after_tts(self, st: _Reply) -> None:
        """Return the TurnManager toward IDLE (or keep the gated turn alive)."""
        current_task = asyncio.current_task()
        if current_task is None or current_task.cancelling() == 0:
            await st.agent_output_settled.wait()
        # After a barge-in the next turn can be under way already.
        if not st.identity.holds(st.turn) or not st.activity.guard():
            return
        if st.synth_started and st.activity.holds(TurnManagerState.BOT_SPEAKING):
            st.should_stop = await self._tts.finalize_speaking_turn(
                st.turn,
                identity=st.identity,
                activity=st.activity,
            )
            return
        if st.playback_started:
            # Someone else has ended the bot's speech, and settled the turn with it.
            return
        # ``finalize_speaking_turn`` runs the queued actions of a turn that spoke. An
        # agent can also end the call without a word.
        await self._settle_unspoken_turn_actions(st)
        if st.synth_started:
            if st.gated:
                # The turn lives on: its agent is still writing, and the replay
                # after the gate opens counts its playback marks. Both use the token.
                self._audio_input.reset_speech_detection()
                self._turn_manager.reset(preserve_token=True)
            else:
                self._reset_turn_state()

    async def _settle_unspoken_turn_actions(self, st: _Reply) -> None:
        """Run the queued actions of a turn that never spoke, or drop those of a cancelled one."""
        if (st.token and st.token.is_cancelled) or st.playback_cut_short:
            await self._fence_session_actions("turn ended without speaking")
            return
        st.should_stop = await self._drain_session_actions() or st.should_stop
        actions = self._session_actions()
        if actions is not None:
            actions.clear_no_interrupt()

    async def _maybe_speak_agent_failure_fallback(
        self,
        st: _Reply,
        error: Exception | None,
    ) -> None:
        if (
            error is None
            or st.error is not None
            or st.turn.audio_bytes_sent > 0
            or st.synth_started
            or not st.queue.empty()
            or (st.token and st.token.is_cancelled)
            or self._tts.is_playback_suppressed
            or not st.identity.holds(st.turn)
            or not st.activity.holds(TurnManagerState.PROCESSING)
        ):
            return
        await self._speak_agent_failure_fallback(st, error)

    def _resolve_agent_failure_fallback(self, error: Exception) -> str | None:
        policy = self._on_agent_failure
        if policy is None:
            return None
        try:
            text = policy(error) if callable(policy) else policy
        except Exception:
            logger.warning("on_agent_failure callback raised; fallback skipped", exc_info=True)
            return None
        if not isinstance(text, str) or not text.strip():
            logger.warning("on_agent_failure must resolve to non-empty text; fallback skipped")
            return None
        return text.strip()

    async def _speak_agent_failure_fallback(
        self,
        st: _Reply,
        error: Exception,
    ) -> None:
        text = self._resolve_agent_failure_fallback(error)
        if text is None:
            return
        self._journal_sink.append_record(
            name="agent_failure_fallback",
            turn_id=st.turn.id,
            data={
                "text": text,
                "error_type": type(error).__name__,
            },
        )
        try:
            payload = self._tts.prepare(text, is_streaming=False, is_final=True)
            progress = TTSSynthResult()
            try:
                result = await self._synthesize_first_payload(st, payload, progress=progress)
            except BaseException:
                st.chunks.append(TtsChunk.for_payload(payload, progress.audio_bytes, False))
                raise
            finally:
                st.synth_started = True
            assert result is not None
            st.chunks.append(
                TtsChunk.for_payload(
                    payload,
                    result.audio_bytes,
                    result.completed,
                )
            )
            if result.first_audio_time is not None and self._streaming_turn_is_current(st):
                st.turn.first_tts_audio_time = result.first_audio_time
            if self._streaming_turn_is_current(st):
                await self._emit(AgentFinal(text=text))
        except asyncio.CancelledError:
            raise
        except TTSTimeoutError as fallback_error:
            st.error = fallback_error
            logger.exception("Agent failure fallback TTS timed out")
        except Exception as fallback_error:
            st.error = fallback_error
            logger.exception("Agent failure fallback TTS failed")
            await self._emit(
                Error(
                    exception=fallback_error,
                    stage=ErrorStage.TTS,
                    turn_id=st.turn.id,
                )
            )

    def _record_streaming_interruption(
        self,
        st: _Reply,
        *,
        interrupted: bool,
        source: str = "streaming_turn",
    ) -> None:
        """Estimate what the caller heard and record a barge-in, if any."""
        interruption_notification = estimate_and_notify_interruption(
            self._agent_stage,
            st.token,
            st.turn,
            st.chunks,
            tts_playback_started=st.playback_started,
            tts_playback_cut_short=st.playback_cut_short,
            interrupted=interrupted,
            interruption_mode=self._interruption_mode,
            latency_compensation_ms=self._interruption_latency_ms,
            ack_stale_ms=self._interruption_ack_stale_ms,
            ack_tail_cap_ms=self._interruption_ack_tail_cap_ms,
            ctx=self._run_ctx,
        )
        if interruption_notification is not None:
            self._journal_sink.record_interruption(
                source=source,
                mode=interruption_notification.mode,
                text_spoken=interruption_notification.text_spoken,
                notified=interruption_notification.notified,
                turn_id=st.turn.id,
            )

    def _record_voice_total_latency(self, turn: TurnContext) -> None:
        """Record the turn's total latency from speech end to first audio."""
        if not self._journal_enabled or turn.end_time is None or turn.first_tts_audio_time is None:
            return
        elapsed_ms = max(0.0, (turn.first_tts_audio_time - turn.end_time) * 1000.0)
        self._journal_sink.append_record(
            kind=JournalRecordKind.METRIC,
            name="turn_total_latency_ms",
            turn_id=turn.id,
            data={
                "value": elapsed_ms,
                "from": "turn_ended",
                "to": "first_tts_audio",
            },
        )
