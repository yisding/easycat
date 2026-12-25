"""Hear with a speech-to-text provider of your own.

A provider is a class with these five methods, and no base class. This one passes everything to
the OpenAI provider and prints what comes back. Yours could call a server in your own network.
``docs/extending/stt.md`` explains each method. A text-to-speech provider or a voice activity
detector works the same way: pass it as ``tts=`` or ``vad=``.

Setup:
  uv sync --extra quickstart --group dev
  export OPENAI_API_KEY="..."
Run:
  uv run python examples/custom_stt_provider.py
"""

from collections.abc import AsyncIterator

from agents import Agent  # type: ignore[import-untyped]

from easycat import AudioChunk, VoiceApp
from easycat.events import STTEvent
from easycat.stt import create_stt


class PrintingSTT:
    """Prints each transcript, also the unfinished ones."""

    def __init__(self) -> None:
        self._inner = create_stt("openai-realtime")

    async def start_stream(self) -> None:
        await self._inner.start_stream()

    async def send_audio(self, chunk: AudioChunk) -> None:
        await self._inner.send_audio(chunk)

    async def commit_segment(self) -> bool:
        return await self._inner.commit_segment()

    async def end_stream(self) -> None:
        await self._inner.end_stream()

    async def events(self) -> AsyncIterator[STTEvent]:
        async for event in self._inner.events():
            print(f"[{event.type.name.lower()}] {event.text}")
            yield event


agent = Agent(name="assistant", instructions="You are a helpful voice assistant.")
# Pass the class, so that each conversation gets a provider of its own.
app = VoiceApp(agent, stt=PrintingSTT)

if __name__ == "__main__":
    app.run()
