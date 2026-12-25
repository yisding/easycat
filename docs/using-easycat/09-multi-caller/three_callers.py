"""Chapter 9: Three callers dial a server that has room for two.

A real EasyCat WebSocket server and its callers run in this one process, on
127.0.0.1. The speech services are scripted, so you need no key or microphone.

Dependencies:
    uv sync --group dev

Run:
    uv run python docs/using-easycat/09-multi-caller/three_callers.py
"""

from __future__ import annotations

import asyncio
import itertools
import json
import socket
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import websockets

from easycat.config import EasyConfig
from easycat.server import serve_websocket_config_sessions
from easycat.session.turn_manager import TurnTakingConfig
from easycat.testing.scripted import ScriptedSTT, ScriptedTTS, ScriptedVAD
from easycat.transports import WebSocketSessionServerConfig

TOKEN = "chapter-9-demo-token"
FRAME = bytes(640)  # 20 ms of silence at 16 kHz, 16-bit mono
REPLY_FRAMES = 75  # the scripted voice speaks for 1.5 seconds


class Receptionist:
    """One agent per call. It knows which conversation it belongs to."""

    def __init__(self, conversation: int, lookup: Callable | None = None) -> None:
        self.conversation = conversation
        self.lookup = lookup

    async def on_user_turn(self, text: str) -> AsyncIterator[str]:
        yield f"This is conversation {self.conversation}. "
        if self.lookup is not None:
            await asyncio.sleep(0.5)  # by now everyone's reply is playing
            await self.lookup()


class SteadyVoice(ScriptedTTS):
    """A TTS that delivers sound at the speed it is played."""

    async def synthesize(self, payload):
        async for event in super().synthesize(payload):
            await asyncio.sleep(0.02)
            yield event


@dataclass
class Call:
    """What one caller experienced."""

    heard: str = ""
    refused: str = ""
    audio_at: list[float] = field(default_factory=list)

    @property
    def longest_gap_ms(self) -> float:
        gaps = [later - earlier for earlier, later in itertools.pairwise(self.audio_at)]
        return max(gaps) * 1000


@asynccontextmanager
async def running_server(*, max_sessions: int, lookup: Callable | None = None):
    """Serve on a free local port. Every connection gets its own config."""
    numbers = itertools.count(1)

    def config_for(transport) -> EasyConfig:  # EasyCat calls this once per accepted caller
        number = next(numbers)
        return EasyConfig(
            transport=transport,
            agent=Receptionist(number, lookup if number == 1 else None),
            stt=ScriptedSTT("hello"),
            tts=SteadyVoice(REPLY_FRAMES),
            vad=ScriptedVAD(start_chunk=1, stop_chunk=4),
            turn_taking=TurnTakingConfig(end_of_turn_silence_ms=1),
            debug="off",
        )

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    stop = asyncio.Event()
    server = asyncio.create_task(
        serve_websocket_config_sessions(
            config_for,
            WebSocketSessionServerConfig(port=port, max_sessions=max_sessions, auth_token=TOKEN),
            stop_event=stop,
            announce=False,
            runtime_feedback=False,
        )
    )
    await asyncio.sleep(0.3)  # let it start listening
    try:
        yield f"ws://127.0.0.1:{port}"
    finally:
        stop.set()
        await server


async def dial(url: str, *, token: str | None = TOKEN) -> Call:
    """Say something, listen to the whole reply, hang up."""
    call = Call()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        async with websockets.connect(url, additional_headers=headers, proxy=None) as line:
            for _ in range(5):
                await line.send(FRAME)
            async with asyncio.timeout(10):
                while len(call.audio_at) < REPLY_FRAMES:
                    message = await line.recv()
                    if isinstance(message, bytes):
                        call.audio_at.append(time.monotonic())
                    elif (event := json.loads(message))["type"] == "agent_delta":
                        call.heard += event["text"]
    except websockets.InvalidStatus as refusal:
        call.refused = f"HTTP {refusal.response.status_code}"
    except websockets.ConnectionClosed as closed:
        call.refused = f"{closed.rcvd.code} {closed.rcvd.reason}"
    return call


async def show_admission() -> None:
    print("Two slots")
    async with running_server(max_sessions=2) as url:
        stranger = await dial(url, token=None)
        together = await asyncio.gather(dial(url), dial(url), dial(url))
        await asyncio.sleep(0.2)  # the first two have hung up; let their slots come back
        later = await dial(url)
    for name, call in zip(
        ("no token", "caller A", "caller B", "caller C", "later"),
        (stranger, *together, later),
        strict=True,
    ):
        print(f"  {name:<10}{call.heard or 'refused: ' + call.refused}")


async def polite_lookup() -> None:
    await asyncio.sleep(1)


async def blocking_lookup() -> None:
    time.sleep(1)  # noqa: ASYNC251  the mistake this demo is about


async def show_shared_loop() -> None:
    print("Longest silence inside caller B's reply")
    for label, lookup in (
        ("A's agent does not wait", None),
        ("A's agent awaits for 1 s", polite_lookup),
        ("A's agent blocks for 1 s", blocking_lookup),
    ):
        async with running_server(max_sessions=2, lookup=lookup) as url:
            first = asyncio.create_task(dial(url))
            second = asyncio.create_task(dial(url))
            caller_a, caller_b = await asyncio.gather(first, second)
        if "conversation 1" in caller_b.heard:
            caller_b = caller_a
        print(f"  {label:<26}{caller_b.longest_gap_ms:5.0f} ms")


async def main() -> None:
    await show_admission()
    await show_shared_loop()


if __name__ == "__main__":
    asyncio.run(main())
