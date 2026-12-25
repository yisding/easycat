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
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field

import websockets

from easycat import TurnTakingConfig, VoiceApp
from easycat.server import WebSocketServerConfig
from easycat.testing.scripted import ScriptedSTT, ScriptedTTS, ScriptedVAD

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
    """Serve on a free local port. Every caller gets an agent and a voice of their own."""
    numbers = itertools.count(1)

    def next_receptionist() -> Receptionist:  # EasyCat calls this once per accepted caller
        number = next(numbers)
        return Receptionist(number, lookup if number == 1 else None)

    app = VoiceApp(
        next_receptionist,
        stt=lambda: ScriptedSTT("hello"),
        tts=lambda: SteadyVoice(REPLY_FRAMES),
        vad=lambda: ScriptedVAD(start_chunk=1, stop_chunk=4),
        turn_taking=TurnTakingConfig(end_of_turn_silence_ms=1),
        debug="off",
    )
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    url = f"ws://127.0.0.1:{port}"
    config = WebSocketServerConfig(port=port, max_sessions=max_sessions, serve_token=TOKEN)
    stop = asyncio.Event()
    server = asyncio.create_task(app.serve(config, stop=stop, feedback="off"))
    try:
        await until_it_listens(url)
        yield url
    finally:
        stop.set()
        await server


async def until_it_listens(url: str) -> None:
    async with asyncio.timeout(10):
        while True:
            with suppress(ConnectionRefusedError):
                await dial(url, token=None)
                return
            await asyncio.sleep(0.05)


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
