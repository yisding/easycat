"""The sessions of this process that dev mode shows.

One debugger page serves the whole process, and a server has one session for each caller. So
each session is put in :data:`live_sessions`, and the page lets a developer pick one.
"""

from __future__ import annotations

import threading
import weakref
from dataclasses import asdict, dataclass
from itertools import count
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from easycat.session import Session

_WAITING = frozenset({"idle", "listening"})


@dataclass(frozen=True)
class LiveSessionSummary:
    """What the list of sessions shows about one of them."""

    registry_id: str
    session_id: str
    is_running: bool
    turn_state: str
    #: ``active`` in the middle of a turn, else ``idle``.
    activity: str
    last_sequence: int

    @classmethod
    def of(cls, registry_id: str, session: Session) -> LiveSessionSummary:
        turn_state = str(session.turn_state)
        journal = session.journal
        return cls(
            registry_id=registry_id,
            session_id=session.session_id,
            is_running=session.is_running,
            turn_state=turn_state,
            activity="idle" if turn_state.lower() in _WAITING else "active",
            last_sequence=journal.latest_sequence if journal else 0,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class SessionIndex:
    """The live sessions by id. The ids count up, so the highest one is the newest session.

    It keeps no session alive: one that nobody else holds is no longer in the list.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, weakref.ref[Session]] = {}
        self._ids = count(1)
        self._version = 0

    def register(self, session: Session) -> str:
        with self._lock:
            registry_id = f"s{next(self._ids)}"
            self._sessions[registry_id] = weakref.ref(session)
            self._version += 1
            return registry_id

    def unregister(self, registry_id: str) -> None:
        with self._lock:
            if self._sessions.pop(registry_id, None) is not None:
                self._version += 1

    def get(self, registry_id: str) -> Session | None:
        with self._lock:
            return self._alive().get(registry_id)

    def list(self) -> list[LiveSessionSummary]:
        with self._lock:
            alive = self._alive()
        return [LiveSessionSummary.of(*item) for item in alive.items()]

    def version(self) -> int:
        """Return a number that changes with the list."""
        with self._lock:
            self._alive()
            return self._version

    def _alive(self) -> dict[str, Session]:
        """Return the sessions that still exist, and forget the others."""
        alive = {
            registry_id: session
            for registry_id, ref in self._sessions.items()
            if (session := ref()) is not None
        }
        if len(alive) != len(self._sessions):
            self._sessions = {registry_id: self._sessions[registry_id] for registry_id in alive}
            self._version += 1
        return alive


live_sessions = SessionIndex()
