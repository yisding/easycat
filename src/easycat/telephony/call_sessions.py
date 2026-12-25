"""Find the session that serves a phone call, and end the calls that have none."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from easycat._internal.task_scope import BackgroundTaskScope
from easycat.events import CallAnswered, CallEnded, CallFailed, Event
from easycat.telephony.telnyx_webhooks import call_left_behind, call_that_ended

__all__ = ["CallSessionIndex"]

logger = logging.getLogger(__name__)

# How long close() waits for the requests to hang up.
_CLOSE_TIMEOUT_S = 5.0


class CallSessionIndex:
    """The running sessions, by the call that each of them serves.

    A phone provider reports on a call in a request of its own. :meth:`emit` passes the
    report to the session that it is for.

    Telnyx keeps a call open until somebody hangs up, also when no session serves it: the
    server was full, or the session failed to start. Pass ``hang_up`` and call
    :meth:`expect` for each call that you answer or place, and such a call ends.
    """

    def __init__(self, hang_up: Callable[[str], Awaitable[Any]] | None = None) -> None:
        self._sessions: dict[str, Any] = {}
        self._hang_up = hang_up
        self._waiting: dict[str, asyncio.TimerHandle] = {}
        self._early: dict[str, list[Event]] = {}
        self._hang_ups = BackgroundTaskScope(name="hang up")
        self._emitting = BackgroundTaskScope(name="early reports on calls")

    def __len__(self) -> int:
        """How many calls are open, with a session or still without one."""
        return len(self._sessions.keys() | self._waiting.keys())

    def __contains__(self, call_sid: object) -> bool:
        return call_sid in self._sessions or call_sid in self._waiting

    def get(self, call_sid: str) -> Any | None:
        return self._sessions.get(call_sid)

    async def emit(self, call_sid: str, event: Event) -> None:
        """Emit an event in the session of a call.

        A report can be quicker than the start of the session. If you expect the call, the
        event waits for the session. Events about unknown calls are dropped.
        """
        if call_sid in self._sessions:
            await self._sessions[call_sid].event_bus.emit(event)
        elif call_sid in self._waiting:
            self._early.setdefault(call_sid, []).append(event)

    def track(self, session: Any) -> Callable[[], None]:
        call_sid: str | None = None

        def remember(event: CallAnswered) -> None:
            nonlocal call_sid
            if event.call_sid:
                if call_sid and call_sid != event.call_sid:
                    self._sessions.pop(call_sid, None)
                call_sid = event.call_sid
                self._sessions[event.call_sid] = session
                early = self._early.get(event.call_sid)
                self.forget(event.call_sid)
                if early:
                    self._emitting.create_task(call_sid, _emit_all(session, early))

        def drop(event: CallEnded | CallFailed) -> None:
            nonlocal call_sid
            if event.call_sid:
                self._sessions.pop(event.call_sid, None)
            if event.call_sid == call_sid:
                call_sid = None

        answered = session.event_bus.subscribe(CallAnswered, remember)
        over = session.event_bus.subscribe((CallEnded, CallFailed), drop)

        def cleanup() -> None:
            answered.unsubscribe()
            over.unsubscribe()
            if call_sid:
                self._sessions.pop(call_sid, None)

        return cleanup

    def expect(self, call_sid: str, *, within_s: float) -> None:
        """Hang up on this call unless a session serves it by then."""
        if call_sid in self._sessions:
            return
        timer = self._waiting.get(call_sid)
        if timer is not None:
            timer.cancel()
        self._waiting[call_sid] = asyncio.get_running_loop().call_later(
            within_s, self._give_up, call_sid
        )

    def forget(self, call_sid: str) -> None:
        """Stop waiting for a session: the call is over, or it was never answered."""
        self._early.pop(call_sid, None)
        timer = self._waiting.pop(call_sid, None)
        if timer is not None:
            timer.cancel()

    async def end(self, call_sid: str) -> None:
        """Hang up on a call now. A failure is logged."""
        self.forget(call_sid)
        if self._hang_up is None:
            return
        try:
            await self._hang_up(call_sid)
        except Exception:
            logger.exception("Could not end call %s, so it may still be open", call_sid)

    async def note_telnyx_webhook(self, envelope: dict[str, Any]) -> None:
        """Forget a call that is over, and end one that has nobody on our side anymore.

        Pass each webhook that arrives. The second case is an audio stream that failed,
        or a transfer to somebody who did not answer.
        """
        over = call_that_ended(envelope)
        if over is not None:
            self.forget(over)
        alone = call_left_behind(envelope)
        if alone is not None:
            logger.warning("Nobody serves call %s anymore, so it ends", alone)
            await self.end(alone)

    async def close(self) -> None:
        """End the calls that no session serves yet. Call this when the server stops."""
        for call_sid in tuple(self._waiting):
            self._start_to_end(call_sid)
        requests = self._hang_ups.tasks()
        if requests:
            await asyncio.wait(requests, timeout=_CLOSE_TIMEOUT_S)

    def _give_up(self, call_sid: str) -> None:
        logger.warning("No session took call %s, so it ends", call_sid)
        self._start_to_end(call_sid)

    def _start_to_end(self, call_sid: str) -> None:
        self.forget(call_sid)
        self._hang_ups.create_task(call_sid, self.end(call_sid), replace=True)


async def _emit_all(session: Any, events: list[Event]) -> None:
    for event in events:
        await session.event_bus.emit(event)
