"""A speech synthesizer to start from: it answers any text with a short tone.

EasyCat asks for these methods, not for a base class. The LIVE TODO comments mark where
your service comes in.
"""

import math
from array import array
from collections.abc import AsyncIterator
from dataclasses import dataclass

from easycat import AudioChunk
from easycat.audio import PCM16_MONO_24K
from easycat.events import TTSEvent, TTSEventType
from easycat.tts import register_tts_provider
from easycat.tts.input import TTSInput


@dataclass(slots=True)
class ToneTTSConfig:
    """The settings of a :class:`ToneTTS`. ``tts="tone/NAME"`` sets ``model``."""

    model: str = "tone-v1"
    frequency_hz: float = 440.0
    duration_ms: int = 80
    # LIVE TODO: add `api_key: str | None = None`. EasyCat fills it in from env_var below.


class ToneTTS:
    """Says everything as one short tone."""

    def __init__(self, config: ToneTTSConfig | None = None) -> None:
        self.config = config or ToneTTSConfig()
        self._cancelled = False

    async def synthesize(self, payload: TTSInput | str) -> AsyncIterator[TTSEvent]:
        self._cancelled = False
        text = payload if isinstance(payload, str) else payload.text
        if not text:
            return
        # LIVE TODO: yield each chunk as your service sends it, and end once self._cancelled
        # is set. That is how the bot stops talking when the caller interrupts it.
        rate = PCM16_MONO_24K.sample_rate
        angles = (
            2 * math.pi * self.config.frequency_hz * index / rate
            for index in range(rate * self.config.duration_ms // 1000)
        )
        samples = array("h", (int(4000 * math.sin(angle)) for angle in angles))
        yield TTSEvent(
            type=TTSEventType.AUDIO,
            audio=AudioChunk(data=samples.tobytes(), format=PCM16_MONO_24K),
        )

    async def stop(self) -> None:
        self._cancelled = True

    async def cancel(self) -> None:
        self._cancelled = True


def register() -> None:
    """Make ``VoiceApp(agent, tts="tone")`` work."""
    register_tts_provider(
        "tone",
        ToneTTS,
        ToneTTSConfig,
        capabilities=frozenset({"offline"}),
        # LIVE TODO: add env_var, the name of the variable that holds your API key.
    )
