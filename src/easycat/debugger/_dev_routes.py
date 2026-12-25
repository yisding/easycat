"""Dev mode: one page for all sessions of the process, of which a developer picks one."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from easycat.bundles.turn_timeline import summarise_turns
from easycat.debugger._route_group import RouteGroup
from easycat.debugger._sources import DebuggerSource, SessionSource
from easycat.debugger.session_registry import SessionIndex

logger = logging.getLogger(__name__)


class PickedSession(DebuggerSource):
    """The session that is picked at this moment. Without one it is empty."""

    label = "the sessions of this process"
    is_live = True

    def __init__(self, sessions: SessionIndex) -> None:
        self.sessions = sessions
        self._picked: str | None = None

    def pick(self, registry_id: str | None) -> bool:
        """Show another session, or none. Returns False for one that is not there."""
        if registry_id is not None and self.sessions.get(registry_id) is None:
            return False
        self._picked = registry_id
        return True

    def picked_id(self) -> str | None:
        """Return the id of the picked session. The only session there is needs no pick."""
        if self._picked is None or self.sessions.get(self._picked) is None:
            listed = self.sessions.list()
            self._picked = listed[0].registry_id if len(listed) == 1 else None
        return self._picked

    def _source(self) -> DebuggerSource:
        picked = self.picked_id()
        session = self.sessions.get(picked) if picked else None
        return SessionSource(session) if session else DebuggerSource()

    def manifest(self) -> dict[str, Any]:
        return {**self._source().manifest(), "is_live": True, "dev_mode": True}

    def records(self) -> list[dict[str, Any]]:
        return self._source().records()

    def latest_sequence(self) -> int:
        return self._source().latest_sequence()

    def records_after(self, sequence: int, limit: int) -> list[dict[str, Any]]:
        return self._source().records_after(sequence, limit)

    def artifact(self, ref: str) -> bytes | None:
        return self._source().artifact(ref)

    def artifact_for_analysis(self, ref: str) -> bytes | None:
        return self._source().artifact_for_analysis(ref)

    def export(self, path: Path, turn_id: str | None = None) -> None:
        self._source().export(path, turn_id)


class DevRoutes(RouteGroup):
    source: PickedSession

    def route_table(self) -> list[Any]:
        return [
            self.web.get("/api/dev/sessions", self.sessions),
            self.web.post("/api/dev/select", self.select),
            self.web.get("/api/dev/overview", self.overview),
        ]

    async def sessions(self, _request: Any) -> Any:
        return self.web.json_response(session_list(self.source))

    async def select(self, request: Any) -> Any:
        """Pick the session of ``registry_id``, or none for null."""
        registry_id = (await self._json_object(request)).get("registry_id")
        if registry_id is not None and not isinstance(registry_id, str):
            return self._bad_request("registry_id must be a string or null")
        if not self.source.pick(registry_id):
            return self._error("NOT_FOUND", f"unknown session {registry_id!r}", status=404)
        return self.web.json_response({"active_session": self.source.picked_id()})

    async def overview(self, _request: Any) -> Any:
        """Return the turns and errors of each session, so that the one in trouble stands out."""
        sessions = [
            {**summary.to_dict(), **self._counts(summary.registry_id)}
            for summary in self.source.sessions.list()
        ]
        return self.web.json_response(
            {
                "summary": {
                    "sessions_total": len(sessions),
                    "sessions_running": sum(s["is_running"] for s in sessions),
                    "active_turns": sum(s["activity"] == "active" for s in sessions),
                    "errors_total": sum(s["error_count"] for s in sessions),
                },
                "sessions": sessions,
                "active_session": self.source.picked_id(),
            }
        )

    def _counts(self, registry_id: str) -> dict[str, int]:
        session = self.source.sessions.get(registry_id)
        turns = []
        if session is not None:
            try:
                turns = summarise_turns(SessionSource(session).records())
            except Exception:
                # One session that just ended must not hide the others.
                logger.debug("Could not read session %s", registry_id, exc_info=True)
        return {
            "turn_count": len(turns),
            "error_count": sum(turn["error_count"] for turn in turns),
        }


def session_list(source: PickedSession) -> dict[str, Any]:
    """Return the sessions to pick from, and the picked one."""
    return {
        "sessions": [summary.to_dict() for summary in source.sessions.list()],
        "active_session": source.picked_id(),
    }
