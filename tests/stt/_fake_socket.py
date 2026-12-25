"""A WebSocket whose server side is played by the test."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterable
from typing import Any

import websockets

Message = dict[str, Any] | str | bytes

#: How a provider asks its server to finish: Cartesia and Deepgram Flux.
_GOODBYES = ("close", {"type": "CloseStream"})


async def until(condition: Callable[[], bool]) -> None:
    """Let the provider work until *condition* holds."""
    async with asyncio.timeout(2):
        while not condition():  # noqa: ASYNC110 - the condition can be anything
            await asyncio.sleep(0)


class FakeSocket:
    """One connection. It stays open until somebody closes it.

    ``answer`` is called with each message that the provider sends, and what it returns
    comes back as the server's reply. The server hangs up when the provider says goodbye.
    """

    _END = object()
    _DROP = object()

    def __init__(
        self,
        *messages: Message,
        answer: Callable[[Any], Iterable[Message]] | None = None,
    ) -> None:
        self.sent: list[Any] = []
        self.close_code: int | None = None
        self._answer = answer
        self._incoming: asyncio.Queue[Any] = asyncio.Queue()
        for message in messages:
            self.push(message)

    # ── The server ───────────────────────────────────────────────────

    def push(self, message: Message) -> None:
        self._incoming.put_nowait(json.dumps(message) if isinstance(message, dict) else message)

    def hang_up(self) -> None:
        """End the connection in the regular way."""
        self._incoming.put_nowait(self._END)

    def drop(self) -> None:
        """Lose the connection without a goodbye."""
        self._incoming.put_nowait(self._DROP)

    # ── The connection that the provider uses ────────────────────────

    async def send(self, data: str | bytes) -> None:
        message = data
        if isinstance(data, str) and data.startswith("{"):
            message = json.loads(data)
        self.sent.append(message)
        for reply in self._answer(message) if self._answer is not None else ():
            self.push(reply)
        if message in _GOODBYES:
            self.hang_up()

    async def close(self) -> None:
        if self.close_code is None:
            self.close_code = 1000
            self._incoming.put_nowait(self._END)

    def __aiter__(self) -> FakeSocket:
        return self

    async def __anext__(self) -> str | bytes:
        message = await self._incoming.get()
        if message is self._END:
            self.close_code = self.close_code or 1000
            raise StopAsyncIteration
        if message is self._DROP:
            self.close_code = 1006
            frame = websockets.frames.Close(1006, "abnormal")
            raise websockets.exceptions.ConnectionClosed(frame, None)
        return message


class FakeServer:
    """Hands out ``sockets`` one by one. Use it as ``ws_connect``."""

    def __init__(self, *sockets: FakeSocket) -> None:
        self.sockets = sockets
        self.urls: list[str] = []

    async def __call__(self, url: str, **_kwargs: Any) -> FakeSocket:
        if len(self.urls) == len(self.sockets):
            raise ConnectionError("the server is gone")
        self.urls.append(url)
        return self.sockets[len(self.urls) - 1]
