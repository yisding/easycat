"""Ask the agent for a reply before it is certain that the caller has finished.

This is the ``preemptive_generation`` setting. The reply is kept apart from the agent's
history until the turn ends. When the caller goes on talking it is thrown away.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from easycat._internal.epoch import Lease
from easycat.agents.runner import PreparedAgentResponse
from easycat.events import STTFinal
from easycat.session._turn_context import TurnContext
from easycat.timeouts import AgentTimeoutError, with_agent_timeout

if TYPE_CHECKING:
    from easycat.session._turn_parts import TurnParts

logger = logging.getLogger(__name__)

_TASK_NAME = "preemptive_agent_generation"


@dataclass(frozen=True)
class _Result:
    response: PreparedAgentResponse | None = None
    error: Exception | None = None


class PreemptiveReply:
    """Holds at most one early reply, for the transcript as it was when it began."""

    def __init__(self, parts: TurnParts) -> None:
        self._turn = parts.turn
        self._agent_stage = parts.agent_stage
        self._agent_on_hold = parts.wiring.agent_on_hold
        self._runtime_scope = parts.runtime_scope
        self._journal_sink = parts.journal_sink
        self._event_bus = parts.event_bus
        self._timeout_config = parts.timeout_config
        self._task: asyncio.Task[_Result] | None = None
        self._transcript = ""
        self._identity: Lease[TurnContext | None] | None = None
        self._attempts = 0
        self._last_taken_generation = 0

    def begin_turn(self, identity: Lease[TurnContext | None]) -> None:
        """Count the attempts of a new turn from zero."""
        self._identity = identity
        self._attempts = 0

    def close_for(self, turn: TurnContext) -> None:
        """Start no more attempts for a turn that is about to get its real reply.

        The STT can deliver another final transcript after this, while its stream
        closes.
        """
        self._last_taken_generation = max(self._last_taken_generation, turn.generation)

    async def on_stt_final(self, event: STTFinal) -> None:
        """Ask the agent for a reply to what the caller has said so far."""
        candidate = self._candidate(event)
        if candidate is None:
            return
        identity, turn, transcript = candidate
        if self._already_runs_for(turn, transcript):
            return

        # The caller has said more. An agent must never see two ``run()`` calls at once.
        await self.cancel()
        # The turn can have ended during the wait.
        if self._is_too_late_for(turn):
            return
        identity = self._turn.capture_identity()
        if not identity.holds(turn):
            return
        if self._identity is None or not self._identity.holds(turn):
            self._identity = identity
            self._attempts = 0
        if self._attempts >= self._agent_stage.preemptive_max_retries:
            return

        self._attempts += 1
        self._transcript = transcript
        self._identity = identity

        self._task = self._runtime_scope.create_journaled_task(
            self._prepare(identity, turn, transcript),
            name=_TASK_NAME,
            journal_sink=self._journal_sink,
            turn_id=turn.id,
        )

    def _candidate(
        self,
        event: STTFinal,
    ) -> tuple[Lease[TurnContext | None], TurnContext, str] | None:
        """Return the current turn and what was said, if a reply can be started early."""
        if not self._agent_stage.supports_preemptive_generation or self._agent_on_hold():
            return None
        identity = self._turn.capture_identity()
        turn = identity.value
        if not identity.guard() or turn is None or turn.cancel_token.is_cancelled:
            return None
        if self._is_too_late_for(turn):
            return None
        if event.turn_id is not None and event.turn_id != turn.id:
            return None

        transcript = turn.transcript_text
        if not transcript:
            return None
        return identity, turn, transcript

    def _already_runs_for(self, turn: TurnContext, transcript: str) -> bool:
        """Whether the running attempt answers exactly this transcript."""
        return bool(
            self._task is not None
            and self._identity is not None
            and self._identity.holds(turn)
            and self._transcript == transcript
        )

    async def _prepare(
        self,
        identity: Lease[TurnContext | None],
        turn: TurnContext,
        transcript: str,
    ) -> _Result:
        """Ask the agent, unless the turn has ended before this task got to run."""
        try:
            if not identity.holds(turn) or self._is_too_late_for(turn):
                return _Result()
            response = await self._agent_stage.prepare_preemptive(transcript, turn)
            return _Result(response=response)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
            return _Result(error=exc)

    async def take(
        self,
        transcript: str,
        turn: TurnContext | None,
    ) -> PreparedAgentResponse | None:
        """Return the reply to ``transcript`` if one was started, and discard any other."""
        task = self._task
        if (
            task is None
            or turn is None
            or self._identity is None
            or not self._identity.holds(turn)
            or self._transcript != transcript
        ):
            await self.cancel()
            return None

        self._task = None
        self._transcript = ""
        try:
            if self._timeout_config and self._timeout_config.agent_timeout:
                result = await with_agent_timeout(
                    task,
                    timeout=self._timeout_config.agent_timeout,
                    event_bus=self._event_bus,
                )
            else:
                result = await task
        except asyncio.CancelledError:
            current_task = asyncio.current_task()
            if current_task is not None and current_task.cancelling():
                raise
            return None
        except AgentTimeoutError:
            logger.debug("Preemptive agent generation timed out; using confirmed path")
            return None
        finally:
            self._runtime_scope.discard(task)
        if result.error is not None:
            logger.debug(
                "Preemptive agent generation failed; using confirmed path: %s",
                result.error,
            )
            return None
        return result.response

    async def cancel(self) -> None:
        """Cancel the attempt in progress and wait until it has ended."""
        current_task = asyncio.current_task()
        if current_task is not None and current_task.cancelling():
            # Deliver a cancellation of our own now, so that the one below can only
            # be that of the attempt.
            await asyncio.sleep(0)
        task = self._task
        self._task = None
        self._transcript = ""
        if task is None:
            return
        if task is asyncio.current_task():
            # The agent called ``session.stop()`` itself, and cannot wait for itself.
            self._runtime_scope.discard(cast(asyncio.Task[Any], task))
            return
        cancellation_requests = current_task.cancelling() if current_task is not None else 0
        if not task.done():
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            # Either the attempt ended as asked, or this caller was cancelled too.
            if current_task is not None and current_task.cancelling() > cancellation_requests:
                raise
        finally:
            self._runtime_scope.discard(task)

    def _is_too_late_for(self, turn: TurnContext) -> bool:
        """Whether the reply for this turn, or a later one, was already asked for."""
        return turn.generation <= self._last_taken_generation
