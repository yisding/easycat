"""Connect the bot to its caller with a transport of your own.

A transport brings in the sound of the caller and plays the sound of the bot. It is a class with
these methods, and no base class. This one wraps your microphone and speakers, and counts the bytes
in both directions. Yours could use a radio, or the audio stream of another server.
``docs/extending/transport.md`` explains how to write one from scratch.

Setup:
  uv sync --extra quickstart --group dev
  export OPENAI_API_KEY="..."
Run:
  uv run python examples/custom_transport.py
"""

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from agents import Agent  # type: ignore[import-untyped]

from easycat import AudioChunk, AudioFormat, VoiceApp
from easycat.transports import LocalTransport


class CountingTransport:
    """Counts the audio bytes that go through a :class:`LocalTransport`."""

    default_echo_cancellation_enabled = True

    def __init__(self, inner: LocalTransport) -> None:
        self._inner = inner
        self.bytes_in = 0
        self.bytes_out = 0

    def __getattr__(self, name: str) -> Any:
        """Offer what else the local transport can do, such as reporting what was played."""
        return getattr(self._inner, name)

    async def connect(self) -> None:
        await self._inner.connect()

    async def disconnect(self) -> None:
        await self._inner.disconnect()
        print(f"Heard {self.bytes_in} bytes and played {self.bytes_out} bytes.")

    async def receive_audio(self) -> AsyncIterator[AudioChunk]:
        async for chunk in self._inner.receive_audio():
            self.bytes_in += len(chunk.data)
            yield chunk

    async def send_audio(self, chunk: AudioChunk) -> bool:
        self.bytes_out += len(chunk.data)
        return await self._inner.send_audio(chunk)

    async def clear_audio(self) -> None:
        await self._inner.clear_audio()

    @property
    def audio_format(self) -> AudioFormat:
        return self._inner.audio_format


app = VoiceApp(Agent(name="assistant", instructions="You are a helpful voice assistant."))

if __name__ == "__main__":
    session = app.session(CountingTransport(LocalTransport()))
    asyncio.run(session.run())
