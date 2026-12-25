"""Test harness utilities for TTS providers."""

from __future__ import annotations

import asyncio
import json
import struct
import wave
from collections.abc import AsyncIterator, Iterable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

from easycat.audio.format import AudioChunk
from easycat.events import TTSEvent, TTSEventType
from easycat.providers import TTSProvider


async def collect_tts_output(provider: TTSProvider, text: str) -> list[TTSEvent]:
    """Send text to a TTS provider and collect all emitted events."""
    events: list[TTSEvent] = []
    async for event in provider.synthesize(text):
        events.append(event)
    return events


def extract_audio_chunks(events: list[TTSEvent]) -> list[AudioChunk]:
    """Extract AudioChunk objects from a list of TTSEvents."""
    return [e.audio for e in events if e.type == TTSEventType.AUDIO and e.audio is not None]


def concatenate_audio(chunks: list[AudioChunk]) -> bytes:
    """Concatenate audio data from multiple AudioChunks."""
    return b"".join(c.data for c in chunks)


def write_wav(chunks: list[AudioChunk], path: str | Path) -> Path:
    """Write collected audio chunks to a WAV file for manual listening tests.

    All chunks must share the same AudioFormat. Returns the path written to.
    """
    path = Path(path)
    if not chunks:
        raise ValueError("No audio chunks to write")

    fmt = chunks[0].format
    raw = concatenate_audio(chunks)

    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(fmt.channels)
        wf.setsampwidth(fmt.sample_width)
        wf.setframerate(fmt.sample_rate)
        wf.writeframes(raw)

    return path


def verify_pcm16_audio(chunks: list[AudioChunk]) -> bool:
    """Verify that all chunks contain valid PCM16 mono audio."""
    for chunk in chunks:
        if chunk.format.sample_width != 2:
            return False
        if chunk.format.channels != 1:
            return False
        if chunk.format.encoding != "pcm":
            return False
        if len(chunk.data) % 2 != 0:
            return False
        # Verify samples are in int16 range
        n_samples = len(chunk.data) // 2
        samples = struct.unpack(f"<{n_samples}h", chunk.data)
        for s in samples:
            if s < -32768 or s > 32767:
                return False
    return True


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
