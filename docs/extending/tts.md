# A voice of your own

A voice takes text and yields sound. [Extending EasyCat](README.md) explains how to use, name and test it.

## The methods

| Method | What it does |
|---|---|
| `synthesize(payload) -> AsyncIterator[TTSEvent]` | Yields the sound for one piece of text, a `str` or a `TTSInput`. |
| `async stop()` | Ends the synthesis. What is already made may still come. |
| `async cancel()` | Ends it at once and throws the rest away, because the caller interrupted. |

EasyCat calls `synthesize` once for each sentence. The session turns your `TTSEvent` objects into `TTSAudio`. Do not send
that yourself.

## A complete example

This one says nothing, for 50 ms per character:

```python
from collections.abc import AsyncIterator

from easycat import AudioChunk, VoiceApp
from easycat.audio import PCM16_MONO_24K
from easycat.events import TTSEvent, TTSEventType
from easycat.tts.input import TTSInput

SILENCE = AudioChunk(data=bytes(2400), format=PCM16_MONO_24K)  # 50 ms


class SilenceTTS:
    def __init__(self) -> None:
        self._cancelled = False

    async def synthesize(self, payload: TTSInput | str) -> AsyncIterator[TTSEvent]:
        self._cancelled = False
        text = payload if isinstance(payload, str) else payload.text
        for _ in text:
            if self._cancelled:
                return
            yield TTSEvent(type=TTSEventType.AUDIO, audio=SILENCE)

    async def stop(self) -> None:
        self._cancelled = True

    async def cancel(self) -> None:
        self._cancelled = True


app = VoiceApp(agent, tts=SilenceTTS)
```

Yield sound as soon as you have some. The caller waits for the first chunk of the first sentence.

## The right sample rate

EasyCat's connections convert your sound to what they need. If your service can make that format itself, let the config
say so. EasyCat calls this method with 8 kHz for a phone call, for example:

```python
from dataclasses import dataclass, replace

from easycat import AudioFormat


@dataclass
class AcmeTTSConfig:
    sample_rate: int = 24000

    def with_output_format(self, target: AudioFormat) -> "AcmeTTSConfig":
        return replace(self, sample_rate=target.sample_rate)
```

A config with `with_output_format` must be [registered](README.md#give-it-a-name) with its provider.

## Pauses and word times

- A voice gets plain text. If yours understands SSML or can pause, add a property `input_policy` that returns a
  `TTSInputPolicy` from `easycat.tts.input`.
- If your service says when each word is spoken, yield `TTSEvent(type=TTSEventType.MARKERS, markers=[...])`. EasyCat
  passes your list on as it is, in `TTSMarkers`.
