"""Answer the caller once they have finished speaking.

This waits for the rest of the transcript, and gives it to :class:`SpokenReply`. When the
caller starts a new turn before the answer is done, the new one waits until the old one
has let go of the STT and the agent.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from easycat._internal.epoch import Lease
from easycat._internal.log_context import bind_turn, reset_turn
from easycat._internal.teardown_budgets import SESSION_TURN_ENDED_PREDECESSOR_DRAIN_TIMEOUT_S
from easycat.cancel import CancelToken
from easycat.events import AgentRequestStarted, TurnEnded
from easycat.session._turn_context import TurnContext
from easycat.session.turn_manager import TurnManagerState

if TYPE_CHECKING:
    from easycat.session._application_turns import ApplicationTurns
    from easycat.session._preemptive import PreemptiveReply
    from easycat.session._spoken_reply import SpokenReply
    from easycat.session._turn_parts import TurnParts

logger = logging.getLogger(__name__)


class TurnRunner:
    """Takes a turn from the end of the caller's speech to the end of the reply."""

    def __init__(
        self,
        parts: TurnParts,
        *,
        preemptive: PreemptiveReply,
        spoken_reply: SpokenReply,
        application_turns: ApplicationTurns,
    ) -> None:
        self._preemptive = preemptive
        self._spoken_reply = spoken_reply
        self._application_turns = application_turns
        self._stt = parts.stt
        self._tts = parts.tts
        self._turn = parts.turn
        self._turn_manager = parts.turn_manager
        self._runtime_scope = parts.runtime_scope
        self._journal_sink = parts.journal_sink
        self._journal_enabled = parts.journal_enabled
        self._session_id = parts.session_id
        self._agent_on_hold = parts.wiring.agent_on_hold
        self._fence_session_actions = parts.wiring.fence_session_actions
        self._reset_turn_state = parts.wiring.reset_turn_state
        self._emit = parts.wiring.emit
        # Every ``on_turn_ended`` task that has not finished yet.
        self._turn_ended_tasks: set[asyncio.Task[None]] = set()

    def schedule_turn_ended(self, event: TurnEnded) -> None:
        """Answer the caller in a task of its own, so that other handlers are not held up."""
        if self._application_turns.owns(event.turn_id):
            return
        # The in-flight commit too: OpenAI Realtime refuses a second commit when its
        # audio buffer is already empty.
        self._stt.cancel_scheduled()
        self._stt.cancel_inflight()
        # The new task waits for every unfinished one, not only the last: that one can
        # have been cancelled while it waited for another.
        self._turn_ended_tasks = {task for task in self._turn_ended_tasks if not task.done()}
        current = self._tts.active_turn_task
        if current is not None and not current.done():
            self._turn_ended_tasks.add(current)
        predecessors = frozenset(self._turn_ended_tasks)
        for task in predecessors:
            task.cancel()
        identity = self._turn.capture_identity()
        activity = self._turn_manager.capture_activity()
        turn_token = bind_turn(event.turn_id)
        try:
            turn_ended = self.on_turn_ended(event, identity, activity, predecessors=predecessors)
            if self._journal_enabled:
                new_task = self._runtime_scope.create_journaled_task(
                    turn_ended,
                    name="on_turn_ended",
                    journal_sink=self._journal_sink,
                    turn_id=event.turn_id,
                )
            else:
                new_task = self._runtime_scope.create_task("on_turn_ended", turn_ended)
        finally:
            reset_turn(turn_token)
        self._tts.active_turn_task = new_task
        self._turn_ended_tasks.add(new_task)
        new_task.add_done_callback(self._turn_ended_tasks.discard)
        new_task.add_done_callback(self._runtime_scope.log_task_exception)

    async def on_turn_ended(
        self,
        event: TurnEnded,
        identity: Lease[TurnContext | None],
        activity: Lease[TurnManagerState],
        *,
        predecessors: frozenset[asyncio.Task[None]] | None = None,
    ) -> None:
        """Wait for the turns before this one to end, then answer the caller."""
        turn_token = bind_turn(event.turn_id)
        try:
            if predecessors:
                await self._drain_superseded_turn_tasks(predecessors)
            if not identity.guard() or not activity.holds(TurnManagerState.PROCESSING):
                return
            turn = identity.value
            if turn and turn.cancel_token.is_cancelled:
                return
            if turn:
                turn.end_time = event.timestamp
            await self.handle_end_of_speech(
                turn=turn,
                identity=identity,
                activity=activity,
            )
        finally:
            reset_turn(turn_token)

    async def _drain_superseded_turn_tasks(
        self,
        tasks: frozenset[asyncio.Task[None]],
    ) -> None:
        """Wait until the cancelled turns before this one have let go of the agent.

        An agent must never see two ``run()`` calls at once. The wait is limited: a task
        that ignores its cancellation is logged, and does not hold up the caller.
        """
        await self._fence_session_actions("turn superseded")
        current = asyncio.current_task()
        pending = {task for task in tasks if not task.done() and task is not current}
        if not pending:
            return
        done, _still_pending = await asyncio.wait(
            pending, timeout=SESSION_TURN_ENDED_PREDECESSOR_DRAIN_TIMEOUT_S
        )
        stuck = pending - done
        if stuck:
            logger.warning(
                "%d superseded on_turn_ended task(s) did not unwind within %.1fs; "
                "the new turn proceeds and agent calls may overlap",
                len(stuck),
                SESSION_TURN_ENDED_PREDECESSOR_DRAIN_TIMEOUT_S,
            )

    async def handle_end_of_speech(
        self,
        turn: TurnContext | None = None,
        *,
        identity: Lease[TurnContext | None] | None = None,
        activity: Lease[TurnManagerState] | None = None,
    ) -> None:
        """Get the final transcript, and have it answered.

        ``turn`` defaults to the active session turn. The session itself always
        passes it.
        """
        identity = identity or self._turn.capture_identity()
        activity = activity or self._turn_manager.capture_activity()
        if turn is None:
            turn = identity.value
        token = turn.cancel_token if turn else None
        if turn is not None:
            self._preemptive.close_for(turn)

        transcript, stt_close_task = self._take_committed_transcript(turn)
        if not transcript:
            transcript = await self._finalize_turn_transcript(
                turn,
                identity=identity,
                activity=activity,
            )

        if not transcript or (token and token.is_cancelled) or self._agent_on_hold():
            await self._preemptive.cancel()
            if identity.holds(turn) and activity.guard():
                self._reset_turn_state()
            if stt_close_task is not None:
                await asyncio.shield(stt_close_task)
            return

        try:
            await self._emit(
                AgentRequestStarted(
                    session_id=self._session_id,
                    turn_id=turn.id if turn is not None else None,
                )
            )
            prepared_response = await self._preemptive.take(transcript, turn)
            # The caller can have gone on talking meanwhile. Asking the agent now
            # would put the abandoned transcript in its history.
            if not self._is_active_voice_turn(turn, token, identity, activity):
                return
            await self._spoken_reply.run(
                transcript,
                token,
                turn=turn,
                prepared_response=prepared_response,
                identity=identity,
                activity=activity,
            )
        finally:
            if stt_close_task is not None:
                await asyncio.shield(stt_close_task)

    def _take_committed_transcript(
        self,
        turn: TurnContext | None,
    ) -> tuple[str, asyncio.Task[bool] | None]:
        """Return the transcript if it is final already, and close the STT meanwhile.

        That holds once the provider has accounted for all audio it was sent and no
        commit is pending. A session with a journal closes the stream first, so that
        its records stay in the same order from run to run.
        """
        self._stt.cancel_scheduled()
        if (
            self._journal_enabled
            or turn is None
            or turn.stt_has_uncommitted_audio
            or turn.pending_stt_segment_futures
        ):
            return "", None
        transcript = turn.transcript_text
        if not transcript:
            return "", None

        stt_needs_close = self._stt.is_active
        self._stt.mark_inactive()
        if not stt_needs_close:
            return transcript, None
        close_task = self._runtime_scope.create_task(
            self._stt.FINAL_CLOSE_TASK_NAME,
            self._stt.end_stream(turn),
        )
        return transcript, close_task

    async def _finalize_turn_transcript(
        self,
        turn: TurnContext | None,
        *,
        identity: Lease[TurnContext | None],
        activity: Lease[TurnManagerState],
    ) -> str:
        """Stop STT input, wait for pending commits, and return the final transcript.

        Returns ``""`` when nothing was said, or when a newer turn has taken over.
        """
        self._stt.cancel_scheduled()

        # Stop forwarding audio to STT immediately so trailing frames
        # from continuous transports don't leak into the transcript.
        stt_needs_close = self._stt.is_active
        self._stt.mark_inactive()

        await self._stt.await_inflight_commit()
        if not self._is_active_voice_turn(turn, token=None, identity=identity, activity=activity):
            return ""

        pending_ready = await self._stt.await_pending(turn)
        if not self._is_active_voice_turn(turn, token=None, identity=identity, activity=activity):
            return ""
        if not pending_ready:
            # No final arrived in time. Close the stream before the next turn opens one.
            await self._stt.cancel(turn)
            return ""

        if stt_needs_close and not await self._end_stt_stream_if_owned(
            turn,
            identity=identity,
            activity=activity,
        ):
            return ""

        pending_ready = await self._stt.await_pending(turn)
        if not self._is_active_voice_turn(turn, token=None, identity=identity, activity=activity):
            return ""
        if not pending_ready:
            await self._stt.cancel(turn)
            return ""

        return turn.transcript_text if turn is not None else ""

    async def _end_stt_stream_if_owned(
        self,
        turn: TurnContext | None,
        *,
        identity: Lease[TurnContext | None],
        activity: Lease[TurnManagerState],
    ) -> bool:
        """Close the STT stream. Returns whether the turn may go on."""
        if (await self._stt.end_stream(turn)) is False:
            return False
        return self._is_active_voice_turn(
            turn,
            token=None,
            identity=identity,
            activity=activity,
        )

    def _is_active_voice_turn(
        self,
        turn: TurnContext | None,
        token: CancelToken | None,
        identity: Lease[TurnContext | None],
        activity: Lease[TurnManagerState],
    ) -> bool:
        """Whether the turn is still the current one, to be asked after each wait."""
        return bool(
            turn is not None
            and not (token and token.is_cancelled)
            and identity.holds(turn)
            and activity.guard()
        )
