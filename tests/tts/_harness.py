"""What the tests of several text-to-speech providers share."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterable
from typing import Any
from unittest.mock import AsyncMock

from easycat.audio.format import AudioChunk
from easycat.events import TTSEvent, TTSEventType


def extract_audio_chunks(events: list[TTSEvent]) -> list[AudioChunk]:
    return [event.audio for event in events if event.type == TTSEventType.AUDIO and event.audio]


def verify_pcm16_audio(chunks: list[AudioChunk]) -> bool:
    """Whether there is audio, and all of it is mono PCM16 in whole samples."""
    return bool(chunks) and all(
        (chunk.format.encoding, chunk.format.sample_width, chunk.format.channels) == ("pcm", 2, 1)
        and len(chunk.data) % 2 == 0
        for chunk in chunks
    )


class ScriptedContextSocket:
    """Fake shared socket for the multi-context TTS providers.

    Every complete synthesis request is answered with *messages*, addressed to
    the context that asked. The socket then stays open until ``close()``, like
    the real one. ``drop=True`` ends the connection after the script instead,
    and ``reconnect_after=n`` drops the rest of the script after *n* messages
    and runs the manager's reconnect hook.
    """

    last_drop = None

    def __init__(
        self,
        messages: Iterable[str | bytes] = (),
        *,
        context_key: str = "context_id",
        drop: bool = False,
        reconnect_after: int | None = None,
    ) -> None:
        self._messages = list(messages)
        self._context_key = context_key
        self._drop = drop
        self._reconnect_after = reconnect_after
        self._on_reconnect: Any = None
        self._frames: asyncio.Queue[str | bytes | None] = asyncio.Queue()
        self._sent: list[str] = []
        self._closed = False
        self.connect = AsyncMock()

    def attach(self, on_reconnect: Any) -> ScriptedContextSocket:
        """Stand in for the provider's ``_build_multi_ws``."""
        self._on_reconnect = on_reconnect
        return self

    async def send(self, message: str) -> None:
        self._sent.append(message)
        request = json.loads(message)
        # Cartesia sends one request frame; ElevenLabs ends its request with "".
        if "transcript" in request or request.get("text") == "":
            for scripted in self._messages:
                self._frames.put_nowait(self._addressed(scripted, request["context_id"]))
            if self._drop:
                self._frames.put_nowait(None)

    def _addressed(self, message: str | bytes, context_id: str) -> str | bytes:
        try:
            parsed = json.loads(message)
        except ValueError:
            return message
        if not isinstance(parsed, dict):
            return message
        return json.dumps(parsed | {self._context_key: context_id})

    async def recv_iter(self) -> AsyncIterator[str | bytes]:
        delivered = 0
        while (frame := await self._frames.get()) is not None:
            yield frame
            delivered += 1
            if delivered == self._reconnect_after:
                while not self._frames.empty():
                    self._frames.get_nowait()
                await self._on_reconnect()

    async def close(self) -> None:
        self._closed = True
        self._frames.put_nowait(None)
