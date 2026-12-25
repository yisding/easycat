"""The WebSocket that tells the page what a running session does."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

from easycat.debugger._dev_routes import PickedSession, session_list
from easycat.debugger._route_group import RouteGroup
from easycat.debugger._sources import DebuggerSource

logger = logging.getLogger(__name__)

_POLL_S = 0.5
# The most records in one message. The rest of a burst follows in the next ones.
_RECORDS_PER_MESSAGE = 200


class _Follower:
    """What one page knows already."""

    def __init__(self, source: DebuggerSource) -> None:
        self._source = source
        self._sessions = -1
        self._picked = source.picked_id() if isinstance(source, PickedSession) else None
        self._latest = -1
        self._sent = 0

    def news(self) -> list[dict[str, Any]]:
        """Return the messages for what changed since the last call."""
        messages: list[dict[str, Any]] = []
        if isinstance(self._source, PickedSession):
            messages += self._news_of_the_list(self._source)
        # The page loads its tables again after a snapshot. The records are for its live view,
        # which moves on without that.
        latest = self._source.latest_sequence()
        if latest != self._latest:
            self._latest = latest
            messages.append({"type": "snapshot"})
        if latest > self._sent:
            records = self._source.records_after(self._sent, _RECORDS_PER_MESSAGE)
            if records:
                self._sent = records[-1]["sequence"]
                messages.append({"type": "records", "records": records})
        return messages

    def _news_of_the_list(self, source: PickedSession) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        picked = source.picked_id()
        if picked != self._picked:
            # Another session counts its records from the start again.
            self._picked, self._latest, self._sent = picked, -1, 0
            messages.append({"type": "reset"})
        version = source.sessions.version()
        if version != self._sessions:
            self._sessions = version
            messages.append({"type": "sessions", **session_list(source)})
        return messages


class LiveFeed(RouteGroup):
    def __init__(self, source: DebuggerSource, *, web: Any) -> None:
        super().__init__(source, web=web)
        self.websockets: set[Any] = set()

    def route_table(self) -> list[Any]:
        return [self.web.get("/ws", self.websocket)]

    async def websocket(self, request: Any) -> Any:
        """Send the news twice a second, until the page leaves."""
        if not self.source.is_live:
            return self.web.Response(status=405, text="a recording has no news")
        ws = self.web.WebSocketResponse(heartbeat=15.0)
        await ws.prepare(request)
        self.websockets.add(ws)
        follower = _Follower(self.source)
        try:
            while not ws.closed:
                for message in follower.news():
                    await ws.send_json(message)
                await self._wait(ws)
        finally:
            self.websockets.discard(ws)
            await ws.close()
        return ws

    async def _wait(self, ws: Any) -> None:
        """Wait for the next look. Only a read notices that the page left, and closes *ws*."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(ws.receive(), timeout=_POLL_S)

    async def shutdown(self, _app: Any) -> None:
        """Close the sockets before aiohttp cancels their handlers."""
        sockets = list(self.websockets)
        results = await asyncio.gather(
            *(ws.close(code=1001, message=b"server shutdown") for ws in sockets),
            return_exceptions=True,
        )
        for ws, result in zip(sockets, results, strict=True):
            if isinstance(result, BaseException):
                logger.error("Could not close a WebSocket of the debugger", exc_info=result)
            self.websockets.discard(ws)
