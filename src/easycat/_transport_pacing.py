"""Keeps a sender from overrunning a transport that plays audio in real time."""

from __future__ import annotations

import asyncio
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


async def wait_for_transport_room(
    transport: Any,
    *,
    still_wanted: Callable[[], bool] = lambda: True,
) -> None:
    """Wait while ``transport`` already holds plenty of unplayed audio.

    TTS services produce speech several times faster than it is spoken, and a
    transport that plays in real time rejects what its queue cannot hold. A
    transport without a ``pending_playout_ms`` hook needs no pacing: its far end
    does the buffering. Gives up when playback has stopped moving, so the
    transport's own overflow handling reports the problem.
    """
    loop = asyncio.get_running_loop()
    lowest_ms = float("inf")
    stalled_at = 0.0
    while still_wanted():
        pending_ms = pending_playout_ms(transport)
        if pending_ms is None or pending_ms < TRANSPORT_LEAD_MS:
            return
        if pending_ms < lowest_ms:
            lowest_ms = pending_ms
            stalled_at = loop.time() + _STALL_TIMEOUT_S
        elif loop.time() >= stalled_at:
            return
        await asyncio.sleep(_POLL_S)


__all__ = ["TRANSPORT_LEAD_MS", "wait_for_transport_room"]
