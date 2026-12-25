"""A client may send a frame without audio. It is not a chunk."""

from __future__ import annotations

from collections.abc import AsyncIterator

from easycat.transports.websocket import WebSocketConnectionTransport


class _Socket:
    def __init__(self, *messages: bytes) -> None:
        self._messages = messages

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for message in self._messages:
            yield message

    async def send(self, _message: str | bytes) -> None: ...

    async def close(self) -> None: ...


async def test_a_frame_without_audio_is_dropped() -> None:
    transport = WebSocketConnectionTransport(_Socket(b"", b"\0\0", b""))  # type: ignore[arg-type]
    await transport.connect()

    assert [chunk.data async for chunk in transport.receive_audio()] == [b"\0\0"]
