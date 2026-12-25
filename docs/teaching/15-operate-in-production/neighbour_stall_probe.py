"""Chapter 15 — see how one caller's code can silence another caller.

Two calls run in one process, as they would on a server. Caller B asks a question whose
answer takes 1.2 seconds to look up. Caller A says nothing special. The probe measures how
long caller A's call went without processing any microphone audio.

It repeats this with three ways to write caller B's lookup. Both calls are real EasyCat
sessions held by a real ``SessionManager``; the audio, STT, and TTS are fakes. You need no
API key, microphone, or speaker.

    uv run python docs/teaching/15-operate-in-production/neighbour_stall_probe.py
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from itertools import pairwise

from easycat import SessionManager
from easycat.config import EasyConfig, create_session
from easycat.events import STTEvent, STTEventType
from easycat.testing.scripted import (
    ScriptedAgent,
    ScriptedSTT,
    ScriptedTransport,
    ScriptedTTS,
    ScriptedVAD,
)

LOOKUP_S = 1.2


class AwaitedLookup:
    """The lookup gives way while it waits, like an async HTTP client."""

    async def run(self, text: str) -> str:
        await asyncio.sleep(LOOKUP_S)
        return "Your order has shipped."


class BlockingLookup:
    """The lookup never gives way, like `requests.get` or a synchronous database driver."""

    async def run(self, text: str) -> str:
        time.sleep(LOOKUP_S)  # noqa: ASYNC251 - this is the mistake the probe demonstrates
        return "Your order has shipped."


class ThreadedLookup:
    """The same blocking call, moved to a worker thread."""

    async def run(self, text: str) -> str:
        await asyncio.to_thread(time.sleep, LOOKUP_S)
        return "Your order has shipped."


class PhoneLine(ScriptedTransport):
    """Deliver a 20 ms microphone frame every 20 ms and note when each one was handled."""

    def __init__(self) -> None:
        super().__init__(400)
        self.handled_at: list[float] = []

    async def receive_audio(self):
        for chunk in self._chunks:
            await asyncio.sleep(0.02)
            self.handled_at.append(time.monotonic())
            yield chunk


class QuickSTT(ScriptedSTT):
    async def commit_segment(self) -> bool:
        await self._events.put(STTEvent(type=STTEventType.FINAL, text="Where is my order?"))
        return True

    async def end_stream(self) -> None:
        await self._events.put(None)


def start_call(agent: object):
    line = PhoneLine()
    session = create_session(
        EasyConfig(
            agent=agent,
            transport=line,
            vad=ScriptedVAD(start_chunk=2, stop_chunk=12),
            stt=QuickSTT(),
            tts=ScriptedTTS(),
            smart_turn=False,
        )
    )
    return line, session


async def two_calls(callers_b_agent: object) -> dict[str, int]:
    manager: SessionManager[str] = SessionManager()
    line_a, session_a = start_call(ScriptedAgent("Hello."))
    _line_b, session_b = start_call(callers_b_agent)
    async with (
        manager.connection("caller-a", session_a),
        manager.connection("caller-b", session_b),
    ):
        await asyncio.sleep(2.0)

    gaps = [later - earlier for earlier, later in pairwise(line_a.handled_at)]
    lags = [
        record.data["loop_lag_ms"]
        for record in session_a.journal.read()
        if record.name == "pipeline_heartbeat"
    ]
    return {
        "caller_a_longest_gap_ms": round(max(gaps) * 1000),
        "loop_lag_in_caller_a_journal_ms": round(max(lags)),
    }


async def probe() -> dict[str, dict[str, int]]:
    await two_calls(AwaitedLookup())  # throw one run away: it also pays for first imports
    rows = {}
    for name, agent in (
        ("await", AwaitedLookup()),
        ("blocking call", BlockingLookup()),
        ("blocking call in a thread", ThreadedLookup()),
    ):
        rows[name] = await two_calls(agent)
    stalled = rows["blocking call"]["caller_a_longest_gap_ms"]
    if stalled < LOOKUP_S * 1000 or any(
        row["caller_a_longest_gap_ms"] > stalled / 2
        for name, row in rows.items()
        if name != "blocking call"
    ):
        raise SystemExit(f"Unexpected result; is this computer very busy? Run it again: {rows}")
    return rows


if __name__ == "__main__":
    os.environ.setdefault("EASYCAT_LOG_LEVEL", "error")  # keep the output to one JSON document
    print(json.dumps(asyncio.run(probe()), indent=2))
