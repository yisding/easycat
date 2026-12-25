"""A voice activity detector: it says when speech starts and stops.

EasyCat asks for these methods, not for a base class. This one listens to how loud the
sound is. Put your own detector in ``process`` and keep the methods.
"""

import math
from array import array
from collections.abc import AsyncIterator
from dataclasses import dataclass

from easycat import AudioChunk
from easycat.events import Event, VADStartSpeaking, VADStopSpeaking
from easycat.vad import register_vad_provider


@dataclass
class EnergyVADConfig:
    """The settings of an :class:`EnergyVAD`."""

    threshold: float = 500.0


class EnergyVAD:
    """Takes any sound above a threshold for speech."""

    def __init__(self, config: EnergyVADConfig | None = None) -> None:
        self._config = config or EnergyVADConfig()
        self._speaking = False

    async def process(self, chunk: AudioChunk) -> AsyncIterator[Event]:
        pcm16 = chunk.data[: len(chunk.data) - (len(chunk.data) % 2)]
        samples = array("h", pcm16)
        rms = math.sqrt(sum(s * s for s in samples) / len(samples)) if samples else 0.0
        loud = rms >= self._config.threshold
        if loud and not self._speaking:
            self._speaking = True
            yield VADStartSpeaking()
        elif not loud and self._speaking:
            self._speaking = False
            yield VADStopSpeaking()

    def configure(
        self,
        *,
        min_speech_duration_ms: int = 250,
        min_silence_duration_ms: int = 150,
        sensitivity: float = 0.5,
    ) -> None:
        self._config = EnergyVADConfig(threshold=1000.0 * (1.0 - sensitivity))


def register() -> None:
    """Make ``VoiceApp(agent, vad="energy")`` work."""
    register_vad_provider(
        "energy", EnergyVAD, EnergyVADConfig, capabilities=frozenset({"offline"})
    )
