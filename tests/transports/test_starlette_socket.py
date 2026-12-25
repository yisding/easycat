"""``WebSocketTransport.from_starlette`` in a real FastAPI app, behind a real server."""

from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
import websockets

from easycat import Session, VoiceApp
from easycat.events import AgentFinal, AudioIn
from easycat.testing import ScriptedAgent, ScriptedSTT, ScriptedTTS, ScriptedVAD
from easycat.transports import WebSocketTransport
from tests.server._running_server import wait_until

fastapi = pytest.importorskip("fastapi")
uvicorn = pytest.importorskip("uvicorn")

FRAME = bytes(640)  # 20 ms of silence at 16 kHz
Route = Callable[[Any], Awaitable[None]]

app = VoiceApp(
    ScriptedAgent("Hello!"),
    stt=lambda: ScriptedSTT("hi"),
    tts=lambda: ScriptedTTS(3),
    vad=ScriptedVAD,
    smart_turn=False,
)


@asynccontextmanager
async def serving(route: Route) -> AsyncIterator[str]:
    """Serve ``route`` at a free port, and yield its address."""
    web = fastapi.FastAPI()

    @web.websocket("/talk")
    async def talk(websocket: fastapi.WebSocket) -> None:
        await route(websocket)

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(web, log_config=None, lifespan="off"))
        running = asyncio.create_task(server.serve([listener]))
        await wait_until(lambda: server.started)
        try:
            yield f"ws://127.0.0.1:{listener.getsockname()[1]}/talk"
        finally:
            server.should_exit = True
            await running


def dial(url: str, **headers: str) -> websockets.connect:
    return websockets.connect(url, additional_headers=headers, proxy=None)


async def receive_until(client: Any, wanted: str) -> tuple[list[str], bytes]:
    """Return the message types and the audio that arrive before ``wanted`` has."""
    types: list[str] = []
    audio = b""
    async with asyncio.timeout(5):
        while wanted not in types:
            message = await client.recv()
            if isinstance(message, bytes):
                audio += message
            else:
                types.append(json.loads(message)["type"])
    return types, audio


class Line:
    """A route that answers each caller with ``app``, and remembers what happened."""

    def __init__(self, *, accept: bool = True) -> None:
        self.accept = accept
        self.sessions: list[Session] = []
        self.answers: list[str] = []
        self.frames_heard = 0
        self.over = asyncio.Event()

    async def __call__(self, websocket: Any) -> None:
        if self.accept:
            await websocket.accept()
        session = app.session(WebSocketTransport.from_starlette(websocket))
        session.on(AgentFinal, lambda event: self.answers.append(event.text))
        session.on(AudioIn, self._count)
        self.sessions.append(session)
        await session.run()
        self.over.set()

    def _count(self, _event: AudioIn) -> None:
        self.frames_heard += 1


@pytest.mark.parametrize("accept", [True, False])
async def test_a_caller_talks_and_hears_the_answer(accept: bool) -> None:
    line = Line(accept=accept)

    async with serving(line) as url, dial(url) as client:
        for _ in range(3):
            await client.send(FRAME)
        types, audio = await receive_until(client, "agent_final")
        async with asyncio.timeout(5):
            while len(audio) < 3 * len(FRAME):
                audio += await client.recv()

        assert types[0] == "ready"
        assert line.answers == ["Hello!"]
        assert line.frames_heard == 3


@pytest.mark.parametrize("code", [1000, 1001, 3000])
async def test_the_session_ends_when_the_caller_leaves(code: int) -> None:
    line = Line()

    async with serving(line) as url:
        async with dial(url) as client:
            await receive_until(client, "ready")
            await client.close(code)
        await asyncio.wait_for(line.over.wait(), 5)

    assert line.sessions[0].is_running is False


async def test_the_session_ends_when_the_line_breaks() -> None:
    line = Line()

    async with serving(line) as url:
        client = await dial(url)
        await receive_until(client, "ready")
        client.transport.abort()
        await asyncio.wait_for(line.over.wait(), 5)


async def test_the_bot_can_hang_up() -> None:
    line = Line()

    async with serving(line) as url, dial(url) as client:
        await receive_until(client, "ready")
        await line.sessions[0].stop()

        with pytest.raises(websockets.ConnectionClosedOK):
            async with asyncio.timeout(5):
                while True:
                    await client.recv()


async def test_the_client_learns_that_the_session_did_not_start() -> None:
    class NoSTT(ScriptedSTT):
        async def warmup(self) -> None:
            raise ConnectionError("no speech to text today")

    async def route(websocket: Any) -> None:
        await websocket.accept()
        session = app.replace(stt=NoSTT).session(WebSocketTransport.from_starlette(websocket))
        with pytest.raises(ConnectionError, match="no speech to text today"):
            await session.run()

    async with serving(route) as url, dial(url) as client:
        await asyncio.wait_for(client.wait_closed(), 5)

    assert client.close_code == 1011


async def test_the_client_can_choose_its_sample_rate() -> None:
    line = Line()
    rates: list[int] = []

    async with serving(line) as url, dial(url) as client:
        await receive_until(client, "ready")
        line.sessions[0].on(AudioIn, lambda event: rates.append(event.chunk.format.sample_rate))
        await client.send(json.dumps({"type": "config", "sample_rate": 48_000}))
        for _ in range(5):
            await client.send(bytes(1920))
        await wait_until(lambda: bool(rates))

    assert set(rates) == {16_000}  # Resampled for the pipeline.


async def test_the_route_decides_who_may_talk() -> None:
    line = Line()

    async def guarded(websocket: Any) -> None:
        if websocket.headers.get("authorization") != "Bearer secret":
            await websocket.close()
            return
        await line(websocket)

    async with serving(guarded) as url:
        with pytest.raises(websockets.InvalidStatus) as refusal:
            await dial(url)
        async with dial(url, authorization="Bearer secret") as client:
            await receive_until(client, "ready")

    assert refusal.value.response.status_code == 403
    assert len(line.sessions) == 1


async def test_the_transport_shows_the_request() -> None:
    names: list[str] = []

    async def greet(websocket: Any) -> None:
        transport = WebSocketTransport.from_starlette(websocket)
        names.append(transport.request.headers["x-name"])
        await transport.connect()
        await transport.disconnect()

    async with serving(greet) as url, dial(url, **{"X-Name": "Ada"}) as client:
        await receive_until(client, "ready")

    assert names == ["Ada"]
