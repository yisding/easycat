"""Stop the bot: barge-in, a cancelled turn, and speech cut off on request.

Each way first silences what the caller hears, and only then cleans up behind it. A
barge-in waits for the first part alone, so that the caller's new words are not held up.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING

from easycat._internal import telemetry
from easycat._internal.log_context import bind_turn
from easycat._internal.teardown_budgets import SESSION_BARGE_IN_CUTOFF_TIMEOUT_S
from easycat.cancel import CancelToken
from easycat.events import Interruption, TurnStarted, VADStartSpeaking
from easycat.providers import clear_audio_if_supported
from easycat.session._turn_context import TurnContext
from easycat.session.turn_manager import TurnManagerState

if TYPE_CHECKING:
    from easycat.session._session import Session

logger = logging.getLogger(__name__)

BARGE_IN_CLEANUP_TASK = "barge_in_cleanup"


class TurnCancellation:
    """Everything that ends a turn, or its sound, before it is finished."""

    def __init__(self, session: Session) -> None:
        self._session = session

    async def silence_bot(self) -> None:
        """Stop whatever the bot is saying or about to say. It goes on listening."""
        session = self._session
        session._greeting.request_interrupt()
        if session._turn_manager.state not in (
            TurnManagerState.PROCESSING,
            TurnManagerState.BOT_SPEAKING,
        ):
            await self.cut_off_speech()
            return
        turn = session._turn
        manager_token, tts_task, prompt_cleanup = await self._cut_off_turn_playback(
            turn, barge_in=False
        )
        await self._finish_turn_cancel(
            turn,
            manager_token,
            tts_task,
            prompt_cleanup,
            barge_in=False,
            successor_expected=False,
            keep_listening=True,
        )

    async def cut_off_speech(self) -> None:
        """Stop the sound of the bot. A reply that the agent still works on is spoken."""
        await self._stop_bot_audio(mute_turn=False, stop_tts=True)

    async def _cut_off_turn_playback(
        self,
        turn: TurnContext | None,
        *,
        barge_in: bool,
    ) -> tuple[CancelToken | None, asyncio.Task[None] | None, asyncio.Task[bool]]:
        """Stop audible output before any provider or application teardown."""
        session = self._session
        cutoff_started = time.monotonic() if barge_in else None
        manager_token = session._turn_manager.cancel_token
        if turn:
            turn.cancel_token.cancel()
        elif manager_token is not None:
            # The turn manager opens a turn before the session has its context.
            manager_token.cancel()
        prompt_token = session._turn_runner.application_prompt_cancel_token
        if prompt_token is not None:
            prompt_token.cancel()
        prompt_cleanup = asyncio.create_task(
            session._turn_runner.cancel_application_prompt(),
            name="application_prompt_cancel_cleanup",
        )
        # When this caller runs inside the prompt itself (a bot-speaking handler),
        # ``cancel_application_prompt`` must see that and not cancel its own caller.
        session._tts_scheduler.adopt_turn_child_task(prompt_cleanup)
        # One loop turn for the cleanup to ask for cancellation, and one for the
        # prompt to notice. A prompt that resists is not waited for here.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        if barge_in:
            # A greeting still playing in front of the reply is cut off with it.
            session._greeting.request_interrupt()
            if turn:
                turn.record_barge_in()
        tts_task = session._tts_scheduler.request_turn_cancel()
        await self._stop_bot_audio()

        if cutoff_started is not None:
            telemetry.record_histogram(
                "easycat.interruption.cutoff_latency",
                time.monotonic() - cutoff_started,
                attributes={"easycat.surface": "vad"},
            )
        return manager_token, tts_task, prompt_cleanup

    async def _stop_bot_audio(self, *, mute_turn: bool = True, stop_tts: bool = False) -> None:
        """Silence the bot now: drop queued audio, then what the transport holds.

        This stops sound only. Cancelling the turn is up to the caller.
        """
        session = self._session
        if mute_turn:
            # Not for a greeting: the caller's new turn is open by then, and
            # its reply has to play.
            session._tts_scheduler.set_playback_suppressed(True)
        session._outbound_queue.flush_for_new_turn()
        session._audio_router.reset_replay_chunks()
        if stop_tts:
            # First: the transport clear below can let in the next turn, which
            # speaks through the same TTS provider.
            await session._tts_scheduler.synthesizer.cancel()
        try:
            async with asyncio.timeout(SESSION_BARGE_IN_CUTOFF_TIMEOUT_S):
                cleared = await clear_audio_if_supported(session.transport)
            if cleared:
                session._audio_router.forget_unplayed_audio()
        except TimeoutError:
            logger.warning(
                "Transport playback clear exceeded %.0f ms",
                SESSION_BARGE_IN_CUTOFF_TIMEOUT_S * 1000,
            )
        except Exception:
            logger.exception("Transport playback clear failed")

    async def cut_off_greeting(self, _event: TurnStarted | VADStartSpeaking) -> None:
        """Stop the greeting when the caller starts talking over it.

        The greeting plays outside any turn, so the turn manager does not see
        it as bot speech to interrupt, unless a reply is already under way
        behind it. While the outbound classification gate is closed the greeting
        keeps playing: "Hello?" from whoever picked up is what the classifier is
        listening to, not a barge-in.

        Runs on ``TurnStarted``, or on ``VADStartSpeaking`` when the STT ends the
        turns: those turns start on a loudness check, which line noise passes.
        """
        session = self._session
        if session._is_gated or session._turn_manager.state in (
            TurnManagerState.PROCESSING,
            TurnManagerState.BOT_SPEAKING,
        ):
            return
        if not session._greeting.request_interrupt():
            return
        # Let the greeting task observe its cancellation, so it cannot queue
        # another chunk behind the flush.
        await asyncio.sleep(0)
        await self._stop_bot_audio(mute_turn=False)
        # Not through ``_emit``: that would count it against the caller's new turn.
        await session.event_bus.emit(Interruption(session_id=session.session_id, turn_id=None))

    def _cancel_cleanup_owns_turn(
        self,
        turn: TurnContext | None,
        manager_token: CancelToken | None,
    ) -> bool:
        """Whether a deferred cancel cleanup may still change turn-wide state.

        A barge-in can start the next turn while the cancel waits for the transport
        to clear, and the cleanup must not tear that turn down. The turn manager
        publishes a turn before the session does, so both owners are compared.
        """
        session = self._session
        active_turn = session._turn
        manager_only_turn_was_installed = (
            turn is None
            and active_turn is not None
            and manager_token is not None
            and active_turn.cancel_token is manager_token
        )
        if active_turn is not turn and not manager_only_turn_was_installed:
            return False
        active_manager_token = session._turn_manager.cancel_token
        if active_manager_token is not None and active_manager_token is not manager_token:
            return False
        if turn is None:
            return True
        return manager_token is None or manager_token is turn.cancel_token

    async def _finish_turn_cancel(
        self,
        turn: TurnContext | None,
        manager_token: CancelToken | None,
        tts_task: asyncio.Task[None] | None,
        prompt_cleanup: asyncio.Task[bool],
        *,
        barge_in: bool,
        successor_expected: bool,
        keep_listening: bool = False,
    ) -> None:
        """Drain captured work after the audible cutoff has completed."""
        session = self._session
        tts_cleanup = asyncio.create_task(
            session._tts_scheduler.finish_turn_cancel(tts_task),
            name="tts_turn_cancel_cleanup",
        )
        stt_cleanup_complete = True
        try:
            if barge_in:
                await session._emit(Interruption(turn_id=turn.id if turn is not None else None))
            if not successor_expected and self._cancel_cleanup_owns_turn(turn, manager_token):
                await session._turn_runner.cancel_preemptive_generation()
                if not keep_listening and self._cancel_cleanup_owns_turn(turn, manager_token):
                    stt_cleanup_complete = await session._stt_committer.cancel(turn)
        finally:
            try:
                await tts_cleanup
            finally:
                await prompt_cleanup

        # Before the raise below: a queued action must not outlive its turn.
        await session._action_runner.fence("turn cancelled")

        if stt_cleanup_complete is False:
            raise RuntimeError(
                "STT provider cleanup remains lifecycle-owned; retry cancellation after it settles"
            )
        if not barge_in and self._cancel_cleanup_owns_turn(turn, manager_token):
            self.reset_turn_state()

    async def begin_barge_in(self) -> bool:
        """Cut off playback inline and detach only old-turn cleanup work.

        The turn manager calls this when the caller talks over the bot, and
        starts no user turn when it returns ``False``: a queued action with
        ``no_interrupt=True`` (an end-call or transfer announcement, say) is
        spoken in full.

        Returns once the transport is cleared, so that the caller's audio flows on.
        Provider cleanup and the application's ``Interruption`` handlers go on in a
        task of their own.
        """
        session = self._session
        if session._action_runner.blocks_barge_in:
            logger.debug("Barge-in suppressed: queued action has no_interrupt=True")
            return False
        turn = session._turn
        manager_token, tts_task, prompt_cleanup = await self._cut_off_turn_playback(
            turn, barge_in=True
        )
        cleanup = session._runtime_scope.create_journaled_task(
            self._finish_turn_cancel(
                turn,
                manager_token,
                tts_task,
                prompt_cleanup,
                barge_in=True,
                successor_expected=True,
            ),
            name=BARGE_IN_CLEANUP_TASK,
            journal_sink=session._journal_sink,
            turn_id=turn.id if turn is not None else None,
        )
        cleanup.add_done_callback(session._runtime_scope.log_task_exception)
        return True

    async def cancel_turn(self, *, barge_in: bool) -> None:
        """Cancel the active turn and wait for the full provider cleanup."""
        session = self._session
        turn = session._turn
        manager_token, tts_task, prompt_cleanup = await self._cut_off_turn_playback(
            turn,
            barge_in=barge_in,
        )
        await self._finish_turn_cancel(
            turn,
            manager_token,
            tts_task,
            prompt_cleanup,
            barge_in=barge_in,
            successor_expected=False,
        )

    async def cancel_tts_playback(self) -> None:
        """Stop the bot's voice, and let the agent finish its answer unheard.

        Never cancel ``active_turn_task`` or the turn's token here: both cover the
        agent's stream too.
        """
        session = self._session
        turn = session._turn
        await self._stop_bot_audio(stop_tts=True)
        # A barge-in can start the next turn during the transport clear.
        if session._turn is turn and session._turn_manager.state == TurnManagerState.BOT_SPEAKING:
            self.reset_turn_state()

    async def cut_off_tts_for_text_replacement(self) -> None:
        """Stop speaking when the agent replaces text the caller may have heard part of.

        Speaking the replacement would repeat that part, so the rest of the reply
        goes to the transcript only.
        """
        await self._stop_bot_audio(stop_tts=True)

    async def reset_state(self) -> None:
        """Cancel everything and return to idle/listening state.

        Also clears agent conversation history if the agent supports it.
        """
        session = self._session
        turn = session._turn
        if turn:
            turn.cancel_token.cancel()
        await session._turn_runner.cancel_application_prompt()

        tts_task = session._tts_scheduler.request_turn_cancel()
        await self._stop_bot_audio()
        await session._turn_runner.cancel_preemptive_generation()
        stt_cleanup_complete = await session._stt_committer.cancel(turn)
        await session._tts_scheduler.finish_turn_cancel(tts_task)
        await session._action_runner.fence("session state reset")
        if stt_cleanup_complete is False:
            raise RuntimeError(
                "STT provider cleanup remains lifecycle-owned; "
                "retry reset_state() after it settles"
            )

        session.agent.reset()
        session._agent_stage.reset_history()

        self.reset_turn_state()

    def reset_turn_state(self) -> None:
        """Clear turn correlation state and reset the turn manager."""
        session = self._session
        turn = session._turn
        bind_turn(None)
        session._stt_committer.cancel_scheduled()
        session._stt_committer.cancel_inflight()
        session._stt_committer.resolve_pending(turn, "")
        session._turn_lifecycle.clear_identity()
        session._audio_router.reset_speech_detection()
        session._audio_router.reset_replay_chunks()
        session._turn_manager.reset()
