"""Telnyx for tests: its HTTP interface, and its end of the audio stream of a call.

Both are real connections on this machine, so the code under test sends real requests.
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from typing import Any, Self
from urllib.parse import urlsplit

import websockets
from aiohttp import web

from easycat.audio.format import PCM16_MONO_16K, AudioChunk
from tests._fakes import FakeTTS

CALL = "v3:call-1"
US, THEM = "+15550001111", "+15552223333"


class HalfASecond(FakeTTS):
    """Speaks half a second for each text."""

    async def synthesize(self, payload: Any) -> AsyncIterator[Any]:
        async for event in super().synthesize(payload):
            sound = AudioChunk(data=b"\x01\x02" * 8_000, format=PCM16_MONO_16K)
            yield replace(event, audio=sound)


class FakeTelnyx:
    """Connects one call. ``async with FakeTelnyx(media_port=...) as telnyx:``

    It places more than one, but nobody answers the others.
    """

    def __init__(self, *, media_port: Callable[[], int]) -> None:
        self._media_port = media_port
        self._stream: websockets.ClientConnection | None = None
        self._listening: asyncio.Task[None] | None = None
        self.api_url = ""
        #: The last request that placed a call, or that answered one.
        self.dialled: dict[str, Any] = {}
        self._calls_placed = 0
        #: What the app asked Telnyx to do with a call after that.
        self.commands: list[str] = []
        #: What it asked when the call was over, which Telnyx refuses.
        self.refused_commands: list[str] = []
        #: The sound that the other person has heard.
        self.heard = b""
        self.call_is_over = False
        self.answers_a_command_after_s = 0.0
        self.answers_a_dial_after_s = 0.0

    async def __aenter__(self) -> Self:
        app = web.Application()
        app.router.add_post("/v2/calls", self._dial)
        app.router.add_post("/v2/calls/{call}/actions/{command}", self._command)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.api_url = f"http://127.0.0.1:{self._runner.addresses[0][1]}/v2"
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.person_hangs_up()
        await self._runner.cleanup()

    async def _dial(self, request: web.Request) -> web.Response:
        self.dialled = await request.json()
        self._calls_placed += 1
        call = f"v3:call-{self._calls_placed}"
        await asyncio.sleep(self.answers_a_dial_after_s)
        return web.json_response({"data": {"call_control_id": call, "is_alive": False}})

    async def _command(self, request: web.Request) -> web.Response:
        if request.match_info["call"] == CALL and self.call_is_over:
            self.refused_commands.append(request.match_info["command"])
            error = {"code": "90018", "title": "Call has already ended"}
            return web.json_response({"errors": [error]}, status=422)
        self.commands.append(request.match_info["command"])
        if self.commands[-1] == "answer":
            self.dialled = {"from": THEM, "to": US, **await request.json()}
        elif self.commands[-1] == "hangup":
            await self._end_call()
        await asyncio.sleep(self.answers_a_command_after_s)
        return web.json_response({"data": {"result": "ok"}})

    # ── What the other person does ───────────────────────────────

    async def person_answers(self) -> None:
        """Open the audio stream, as Telnyx does when a call is answered on either end."""
        address = urlsplit(self.dialled["stream_url"])
        self._stream = await websockets.connect(
            f"ws://127.0.0.1:{self._media_port()}{address.path}?{address.query}"
        )
        await self._send(event="connected", version="1.0.0")
        await self._send(
            event="start",
            sequence_number="1",
            stream_id="stream-1",
            start={
                "call_control_id": CALL,
                "from": self.dialled["from"],
                "to": self.dialled["to"],
                "client_state": self.dialled.get("client_state"),
                "media_format": {
                    "encoding": self.dialled["stream_bidirectional_codec"],
                    "sample_rate": self.dialled["stream_bidirectional_sampling_rate"],
                    "channels": 1,
                },
            },
        )
        self._listening = asyncio.create_task(self._listen())

    async def person_hangs_up(self) -> None:
        await self._end_call()
        if self._listening is not None:
            await self._listening

    async def _end_call(self) -> None:
        if self.call_is_over:
            return
        self.call_is_over = True
        if self._stream is not None:
            try:
                await self._send(event="stop", stream_id="stream-1", stop={})
            except websockets.ConnectionClosed:
                pass
            await self._stream.close()

    async def _listen(self) -> None:
        assert self._stream is not None
        try:
            async for text in self._stream:
                message = json.loads(text)
                if message["event"] == "media":
                    self.heard += base64.b64decode(message["media"]["payload"])
                elif message["event"] == "mark":
                    await self._send(event="mark", stream_id="stream-1", mark=message["mark"])
        except websockets.ConnectionClosed:
            pass

    async def _send(self, **message: Any) -> None:
        assert self._stream is not None
        await self._stream.send(json.dumps(message))


def report(event_type: str, **payload: Any) -> dict[str, Any]:
    """Return a webhook of Telnyx about the call, which the app has placed."""
    return {
        "id": f"event-{event_type}",
        "event_type": event_type,
        "payload": {
            "call_control_id": CALL,
            "from": US,
            "to": THEM,
            "direction": "outgoing",
            **payload,
        },
    }
