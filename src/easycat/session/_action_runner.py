"""Carry out what an agent asked of the call: end it, transfer it, send an SMS."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING

from easycat.events import (
    SessionActionCompleted,
    SessionActionFailed,
    SessionActionRequested,
    SessionActionStarted,
)
from easycat.providers import close_if_supported
from easycat.session.actions import (
    CoreSessionActionExecutor,
    EndCallAction,
    SendDTMFAction,
    SessionAction,
    SessionActionExecutor,
    TransferCallAction,
)

if TYPE_CHECKING:
    from easycat.session._session import Session
    from easycat.session.actions import SessionActions

logger = logging.getLogger(__name__)

# Actions that can discard audio the caller has not heard yet.
_PLAYOUT_BOUND_ACTIONS = (EndCallAction, TransferCallAction, SendDTMFAction)


class SessionActionRunner:
    """Runs the actions that an agent's tools queued during a turn.

    The first executor that supports an action runs it, so an application's own
    executors come before the built-in one.
    """

    def __init__(
        self,
        session: Session,
        *,
        queue: SessionActions | None,
        executors: Sequence[SessionActionExecutor],
    ) -> None:
        self._session = session
        self._queue = queue
        self.executors: list[SessionActionExecutor] = [*executors, CoreSessionActionExecutor()]

    @property
    def blocks_barge_in(self) -> bool:
        """Whether a queued action asked for its announcement to be heard in full."""
        return self._queue is not None and self._queue.no_interrupt

    async def drain(self) -> bool:
        """Run the queued actions. Returns whether one of them stops the session.

        An action stays queued until its turn comes, so that a barge-in can fence the
        ones that are left.

        Ending or transferring a call, or sending DTMF through the phone provider's API,
        discards whatever the provider still has to play. Those actions wait until the
        caller has heard the reply, so a goodbye is not cut off by the hang-up it
        announces.
        """
        should_stop = False
        if self._queue is None or not self._queue.has_pending:
            return should_stop

        session = self._session
        turn = session._turn
        while True:
            if isinstance(self._queue.peek_next(), _PLAYOUT_BOUND_ACTIONS):
                await session._audio_output.await_playout(
                    turn, still_wanted=lambda: session._turn is turn, confirm=True
                )
            action = self._queue.pop_next()
            if action is None:
                break
            should_stop = await self.execute(action) or should_stop

        return should_stop

    async def execute(self, action: SessionAction) -> bool:
        """Carry out one action. Returns whether the session should stop after it."""
        emit = self._session._emit
        await emit(SessionActionRequested(action=action))
        executor = self.find_executor(action)
        if executor is None:
            error = f"No session action executor for {action.type}"
            logger.warning(error)
            await emit(SessionActionFailed(action=action, error=error))
            return False

        name = type(executor).__name__
        await emit(SessionActionStarted(action=action, executor=name))
        try:
            result = await executor.execute(self._session, action)
        except Exception as exc:
            logger.exception("Session action executor failed: %s", action.type)
            await emit(SessionActionFailed(action=action, executor=name, error=str(exc)))
            return False

        await emit(SessionActionCompleted(action=action, executor=name, result=result))
        return result.stop_session

    async def fence(self, reason: str) -> None:
        """Discard the cancelled turn's queued actions, with a record for each.

        They are dropped, not run: the turn that asked for them was cancelled, and a
        caller who just barged in should not have the call ended on them. This also
        clears the barge-in guard of a ``no_interrupt`` action.
        """
        if self._queue is None:
            return
        if not self._queue.has_pending:
            # An action that has already run can have left the guard set.
            self._queue.clear_no_interrupt()
            return
        for action in self._queue.drain():
            await self._session._emit(
                SessionActionFailed(action=action, error=f"session action dropped: {reason}")
            )

    def find_executor(self, action: SessionAction) -> SessionActionExecutor | None:
        for executor in self.executors:
            if executor.supports(action):
                return executor
        return None

    async def close_executors(self) -> None:
        """Close every executor, then raise the first error."""
        first_error: Exception | None = None
        for executor in self.executors:
            try:
                await close_if_supported(executor)
            except Exception as exc:
                if first_error is None:
                    first_error = exc
                logger.warning(
                    "Error closing session action executor %r",
                    executor,
                    exc_info=True,
                )
        if first_error is not None:
            raise first_error
