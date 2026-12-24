"""Keeps a sender from overrunning a transport that plays audio in real time."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any, Final

from easycat.runtime.capabilities import pending_playout_ms

TRANSPORT_LEAD_MS: Final = 5000.0
"""How far ahead of playback to send.

Long enough to play on through a stalled event loop, short enough for a
transport's bounded playback queue. Anything beyond it waits with the sender.
"""

_POLL_S: Final = 0.02
_STALL_TIMEOUT_S: Final = 2.0


class StallWatch:
    """Notices that an amount which should keep shrinking has stopped doing so."""

    __slots__ = ("_lowest", "_stalled_at", "_timeout_s")

    def __init__(self, timeout_s: float) -> None:
        self._timeout_s = timeout_s
        self._lowest: Any = None
        self._stalled_at = 0.0

    def stalled(self, amount: Any) -> bool:
        """Record ``amount`` and say whether it has not shrunk for the timeout."""
        now = time.monotonic()
        if self._lowest is None or amount < self._lowest:
            self._lowest = amount
            self._stalled_at = now + self._timeout_s
        return now >= self._stalled_at


class TransportPacer:
    """Holds audio back while a transport already has plenty left to play.

    TTS services produce speech several times faster than it is spoken, and a
    transport that plays in real time rejects what its queue cannot hold. A
    transport without a ``pending_playout_ms`` hook needs no pacing: its far end
    does the buffering.

    Keep one pacer for as long as you keep sending. Once playback has stopped
    moving it lets everything through, so the transport's own overflow handling
    reports the problem, and it holds audio back again when playback resumes.
    """

    def __init__(self) -> None:
        self._stuck_at_ms: float | None = None

    async def wait_for_room(
        self,
        transport: Any,
        *,
        still_wanted: Callable[[], bool] = lambda: True,
    ) -> None:
        """Wait until ``transport`` can take another chunk."""
        watch = StallWatch(_STALL_TIMEOUT_S)
        while still_wanted():
            pending_ms = pending_playout_ms(transport)
            if pending_ms is None or pending_ms < TRANSPORT_LEAD_MS:
                self._stuck_at_ms = None
                return
            if self._stuck_at_ms is not None and pending_ms < self._stuck_at_ms:
                self._stuck_at_ms = None
            if self._stuck_at_ms is not None or watch.stalled(pending_ms):
                self._stuck_at_ms = pending_ms
                return
            await asyncio.sleep(_POLL_S)


__all__ = ["TRANSPORT_LEAD_MS", "StallWatch", "TransportPacer"]
