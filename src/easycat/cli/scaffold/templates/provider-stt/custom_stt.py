"""A speech recognizer to start from: it answers any sound with the same text.

EasyCat asks for these methods, not for a base class. The LIVE TODO comments mark where
your service comes in.
"""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass

from easycat import AudioChunk
from easycat.events import STTEvent, STTEventType
from easycat.stt import register_stt_provider


@dataclass(slots=True)
class ScriptedSTTConfig:
    """The settings of a :class:`ScriptedSTT`. ``stt="scripted/NAME"`` sets ``model``."""

    model: str = "scripted-v1"
    transcript: str = "Hello."
    # LIVE TODO: add `api_key: str | None = None`. EasyCat fills it in from env_var below.


class ScriptedSTT:
    """Hears the same words in every turn."""

    def __init__(self, config: ScriptedSTTConfig | None = None) -> None:
        self.config = config or ScriptedSTTConfig()
        self._queue: asyncio.Queue[STTEvent | None] = asyncio.Queue()
        self._running = False
        self._has_audio = False

    async def start_stream(self) -> None:
        self._queue = asyncio.Queue()
        self._running = True
        self._has_audio = False

    async def send_audio(self, chunk: AudioChunk) -> None:
        if not self._running:
            raise RuntimeError("stream is not started")
        self._has_audio = self._has_audio or bool(chunk.data)
        # LIVE TODO: send the chunk to your service, without blocking the event loop.

    async def commit_segment(self) -> bool:
        if not self._running or not self._has_audio:
            return False
        await self._queue.put(STTEvent(type=STTEventType.FINAL, text=self.config.transcript))
        self._has_audio = False
        return True

    async def end_stream(self) -> None:
        if self._running:
            self._running = False
            await self._queue.put(None)

    def events(self) -> AsyncIterator[STTEvent]:
        return self._event_stream()

    async def _event_stream(self) -> AsyncIterator[STTEvent]:
        while (event := await self._queue.get()) is not None:
            yield event


def register() -> None:
    """Make ``VoiceApp(agent, stt="scripted")`` work."""
    register_stt_provider(
        "scripted",
        ScriptedSTT,
        ScriptedSTTConfig,
        capabilities=frozenset({"offline"}),
        # LIVE TODO: add env_var, the name of the variable that holds your API key.
    )
