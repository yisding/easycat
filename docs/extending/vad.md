# A voice detector of your own

A voice activity detector (VAD) says when speech begins and ends. EasyCat uses it to decide when a turn is over and when
the caller interrupts. [Extending EasyCat](README.md) explains how to use, name and test it.

## The methods

| Method | What it does |
|---|---|
| `process(chunk) -> AsyncIterator[Event]` | Yields `VADStartSpeaking` when speech begins and `VADStopSpeaking` when it ends, and nothing in between. |
| `configure(*, min_speech_duration_ms, min_silence_duration_ms, sensitivity)` | Sets how careful it is. |

`process` runs for every chunk of sound of every caller, so it must be fast.

## A complete example

This one takes any loud sound for speech:

```python
import math
from array import array
from collections.abc import AsyncIterator

from easycat import AudioChunk, VoiceApp
from easycat.events import Event, VADStartSpeaking, VADStopSpeaking


class EnergyVAD:
    def __init__(self, threshold: float = 500.0) -> None:
        self._threshold = threshold
        self._speaking = False

    async def process(self, chunk: AudioChunk) -> AsyncIterator[Event]:
        samples = array("h", chunk.data)
        loudness = math.sqrt(sum(s * s for s in samples) / len(samples)) if samples else 0.0
        loud = loudness >= self._threshold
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
        self._threshold = 1000.0 * (1.0 - sensitivity)


app = VoiceApp(agent, vad=EnergyVAD)
```

A real detector also waits: it reports speech after `min_speech_duration_ms` of it, and silence after
`min_silence_duration_ms`. Without that, a cough interrupts the bot and a short breath ends a sentence.
