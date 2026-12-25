"""Find the session that serves a phone call."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from easycat.events import CallAnswered, CallEnded, CallFailed

__all__ = ["CallSessionIndex"]


class CallSessionIndex:
    """The running sessions, by the call that each of them serves.

    A phone provider reports on a call in a request of its own. This finds the session
    that the report is for.
    """

    def __init__(self) -> None:
        self._sessions: dict[str, Any] = {}

    def track(self, session: Any) -> Callable[[], None]:
        call_sid: str | None = None

        def remember(event: CallAnswered) -> None:
            nonlocal call_sid
            if event.call_sid:
                if call_sid and call_sid != event.call_sid:
                    self._sessions.pop(call_sid, None)
                call_sid = event.call_sid
                self._sessions[event.call_sid] = session

        def forget(event: CallEnded | CallFailed) -> None:
            nonlocal call_sid
            if event.call_sid:
                self._sessions.pop(event.call_sid, None)
            if event.call_sid == call_sid:
                call_sid = None

        answered = session.event_bus.subscribe(CallAnswered, remember)
        over = session.event_bus.subscribe((CallEnded, CallFailed), forget)

        def cleanup() -> None:
            answered.unsubscribe()
            over.unsubscribe()
            if call_sid:
                self._sessions.pop(call_sid, None)

        return cleanup

    def get(self, call_sid: str) -> Any | None:
        return self._sessions.get(call_sid)
