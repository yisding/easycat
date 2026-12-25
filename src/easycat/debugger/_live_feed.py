"""The debugger's WebSocket push channel."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

from easycat._internal.json import decode_json_object
from easycat.debugger._dev_routes import _DevDebuggerState
from easycat.debugger._route_group import RouteGroup
from easycat.debugger._sources import DebuggerSource

logger = logging.getLogger(__name__)

# Per-tick cap on records pushed in a live ``{"type": "records"}`` WebSocket
# batch.  A burst can advance the sequence by thousands in one poll; capping
# the slice keeps each frame small and lets the cursor catch up over a few
# polls rather than serializing a megabyte at once.
_WS_RECORD_BATCH_CAP = 200


def _records_since(
    source: DebuggerSource, after_seq: int, cap: int
) -> tuple[list[dict[str, Any]], int]:
    """Return up to *cap* records with ``sequence > after_seq``.

    Used by the live WebSocket loop to push only the records that arrived
    since the last batch.  Delegates to :meth:`DebuggerSource.records_since`,
    which pushes the bound down to the journal for live sources (so an
    idle/caught-up tick never re-reads or re-serializes the whole journal) and
    slices the cached list for bundle/static sources.  Records arrive ascending
    by sequence, so no re-sort is needed; the second return value is the new
    high-water cursor (the last sequence actually pushed) so the caller advances
    correctly even when the batch is capped mid-burst.
    """
    batch = source.records_since(after_seq, cap)
    if not batch:
        return [], after_seq
    return batch, int(batch[-1]["sequence"])


def _should_reset_live_follow(prev_epoch: int | None, cur_epoch: int) -> bool:
    """Whether the WS live-follow cursor should reset (the selection changed).

    Pure so it is unit-testable in isolation: resets iff a prior epoch was seen
    and the current epoch differs (a dev-registry session switch). The first
    tick (``prev_epoch is None``) never resets — it is the initial snapshot.
    """
    return prev_epoch is not None and cur_epoch != prev_epoch


class _FeedCursor:
    """What one WebSocket client has already been sent."""

    def __init__(self, source: DebuggerSource, dev: _DevDebuggerState | None) -> None:
        self._source = source
        self._dev = dev
        self._last_seq = -1
        self._last_pushed_seq = 0
        self._last_epoch: int | None = None
        self._last_sessions_version: int | None = None

    def pending(self) -> list[dict[str, Any]]:
        """Return the messages for everything that changed since the last call."""
        messages: list[dict[str, Any]] = []
        # Dev-registry session switch: when the developer re-points the
        # selector, the active session's journal sequence can be LOWER
        # than the one we were following, which would otherwise stall the
        # follow-cursor forever.  Reset the cursor and tell the UI to
        # clear so the newly selected session re-snapshots from scratch.
        cur_epoch = self._source.selection_epoch()
        if _should_reset_live_follow(self._last_epoch, cur_epoch):
            self._last_seq = -1
            self._last_pushed_seq = 0
            messages.append({"type": "reset", "selection_epoch": cur_epoch})
        self._last_epoch = cur_epoch
        messages.extend(self._session_list(cur_epoch))
        # Cheap O(1) growth probe — never re-reads or re-serializes
        # the journal just to compare counts.  Only emit a snapshot
        # when the monotonic sequence advances; the actual records
        # are fetched separately via /api/records.
        latest_seq, record_count = self._source.progress()
        if latest_seq != self._last_seq:
            self._last_seq = latest_seq
            messages.append(
                {
                    "type": "snapshot",
                    "record_count": record_count,
                    "manifest": self._source.manifest(),
                }
            )
        # Drain new records independently of the snapshot guard: slice
        # only the records beyond the last pushed sequence, bounded by a
        # per-tick cap so a burst can't push a multi-megabyte frame.  A
        # burst larger than the cap is delivered in capped slices across
        # successive ticks — keep draining while last_pushed_seq lags
        # latest_seq, even when latest_seq itself stops advancing, so the
        # follow-now playhead never permanently loses the tail of a burst.
        if latest_seq > self._last_pushed_seq:
            messages.extend(self._new_records())
        return messages

    def _session_list(self, epoch: int) -> list[dict[str, Any]]:
        if self._dev is None:
            return []
        # Dev-registry live selector: push the session list only when it
        # actually changed (the registry's O(1) version counter bumps on
        # register/unregister/prune), so the UI selector updates as calls
        # come and go without polling /api/dev/sessions.
        version = self._dev.registry.version()
        if version == self._last_sessions_version:
            return []
        self._last_sessions_version = version
        return [
            {
                "type": "sessions",
                "sessions": [s.to_dict() for s in self._dev.registry.list()],
                "active_session": self._dev.active_id(),
                "selection_epoch": epoch,
            }
        ]

    def _new_records(self) -> list[dict[str, Any]]:
        records, self._last_pushed_seq = _records_since(
            self._source, self._last_pushed_seq, _WS_RECORD_BATCH_CAP
        )
        if not records:
            return []
        return [
            {
                "type": "records",
                "records": records,
                "from_seq": records[0].get("sequence"),
                "to_seq": self._last_pushed_seq,
            }
        ]


class LiveFeed(RouteGroup):
    """Health, refresh, and the live-update WebSocket."""

    def __init__(
        self,
        source: DebuggerSource,
        *,
        web: Any,
        ws_msg_type: Any,
        dev: _DevDebuggerState | None = None,
    ) -> None:
        super().__init__(source, web=web)
        self.ws_msg_type = ws_msg_type
        self.dev = dev
        self.websockets: set[Any] = set()

    def route_table(self) -> list[Any]:
        return [
            self.web.get("/api/refresh", self.refresh),
            self.web.get("/api/health", self.healthcheck),
            self.web.get("/ws", self.websocket),
        ]

    async def refresh(self, _request: Any) -> Any:
        return self.web.json_response({"snapshot_size": len(self.source.records())})

    async def healthcheck(self, _request: Any) -> Any:
        return self.web.json_response({"ok": True, "is_live": self.source.is_live})

    async def websocket(self, request: Any) -> Any:
        """Push live updates to the UI.

        Sends a snapshot every poll interval (live sources) or once
        (bundle sources).  On a sequence advance it also pushes a capped,
        only-new ``{"type": "records"}`` batch so the live-follow playhead
        can append records without re-fetching the whole journal.  Clients
        can send ``{"action": "ping"}`` to keep the connection alive; we
        respond with ``pong``.
        """
        ws = self.web.WebSocketResponse(heartbeat=15.0)
        await ws.prepare(request)
        self.websockets.add(ws)
        cursor = _FeedCursor(self.source, self.dev)
        try:
            while not ws.closed:
                for message in cursor.pending():
                    await ws.send_json(message)
                if not self.source.is_live or not await self._listen(ws):
                    break
        finally:
            self.websockets.discard(ws)
            await ws.close()
        return ws

    async def _listen(self, ws: Any) -> bool:
        """Wait one poll interval for a client message; ``False`` ends the feed."""
        # Poll every 500ms for new records.  WS clients also
        # listen for messages, so a manual refresh works too.
        with contextlib.suppress(asyncio.TimeoutError):
            msg = await asyncio.wait_for(ws.receive(), timeout=0.5)
            if msg.type == self.ws_msg_type.TEXT:
                req = decode_json_object(msg.data)
                if req is not None and req.get("action") == "ping":
                    await ws.send_json({"type": "pong"})
            elif msg.type in (
                self.ws_msg_type.CLOSE,
                self.ws_msg_type.CLOSED,
                self.ws_msg_type.ERROR,
            ):
                return False
        return True

    async def shutdown(self, _app: Any) -> None:
        """Close every live WebSocket before aiohttp cancels handlers."""
        sockets = list(self.websockets)
        if not sockets:
            return
        results = await asyncio.gather(
            *(ws.close(code=1001, message=b"server shutdown") for ws in sockets),
            return_exceptions=True,
        )
        failed: set[Any] = set()
        for websocket, result in zip(sockets, results, strict=True):
            if isinstance(result, BaseException):
                failed.add(websocket)
                logger.error("Debugger WebSocket close failed", exc_info=result)
        self.websockets.difference_update(
            websocket for websocket in sockets if websocket not in failed
        )
