"""WebSockets whose server side is played by the test."""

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


class ReplaySocket:
    """Gives its messages and ends. It does not wait for the provider to say anything."""

    def __init__(self, messages: Iterable[str | bytes] = ()) -> None:
        self.sent: list[str | bytes] = []
        self.closed = False
        self._messages = list(messages)

    async def send(self, data: str | bytes) -> None:
        self.sent.append(data)

    async def close(self) -> None:
        self.closed = True

    def __aiter__(self) -> ReplaySocket:
        return self

    async def __anext__(self) -> str | bytes:
        if not self._messages:
            raise StopAsyncIteration
        return self._messages.pop(0)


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
        # The provider can read the answer before this call has returned.
        await asyncio.sleep(0)

    async def close(self) -> None:
        if self.close_code is None:
            self.close_code = 1000
            self.hang_up()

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


class NovaSocket(FakeSocket):
    """Deepgram Nova answers "Finalize" with the final transcript."""

    error = '{"type": "Error", "description": "late error"}'

    def __init__(self, *, answers: bool = True) -> None:
        super().__init__(answer=self._reply)
        self.commits = 0
        self._answers = answers

    def result(self, text: str, **fields: bool) -> Message:
        return {"type": "Results", "channel": {"alternatives": [{"transcript": text}]}, **fields}

    def final(self, text: str) -> Message:
        return self.result(text, is_final=True, from_finalize=True)

    def _reply(self, message: Any) -> Iterable[Message]:
        if message == {"type": "Finalize"}:
            self.commits += 1
            if self._answers:
                yield self.final(f"turn {self.commits}")


class RealtimeSocket(FakeSocket):
    """OpenAI Realtime answers a commit with the final transcript."""

    error = '{"type": "error", "error": {"message": "late error"}}'

    def __init__(self, *, answers: bool = True) -> None:
        super().__init__(answer=self._reply)
        self.commits = 0
        self._answers = answers

    def partial(self, text: str) -> Message:
        return {"type": "conversation.item.input_audio_transcription.delta", "delta": text}

    def final(self, text: str) -> Message:
        kind = "conversation.item.input_audio_transcription.completed"
        return {"type": kind, "transcript": text}

    def _reply(self, message: Any) -> Iterable[Message]:
        if message["type"] == "session.update":
            yield {"type": "session.updated"}
        if message["type"] == "input_audio_buffer.commit":
            self.commits += 1
            if self._answers:
                yield self.final(f"turn {self.commits}")


class FakeServer:
    """Hands out ``sockets`` one by one. Use it as ``ws_connect``."""

    def __init__(self, *sockets: FakeSocket) -> None:
        self.sockets = sockets
        self.urls: list[str] = []
        self.headers: dict[str, str] = {}

    async def __call__(
        self, url: str, *, additional_headers: dict[str, str], **_settings: Any
    ) -> FakeSocket:
        self.urls.append(url)
        self.headers = additional_headers
        if len(self.urls) > len(self.sockets):
            raise ConnectionError("the server is gone")
        return self.sockets[len(self.urls) - 1]
