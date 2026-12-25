# A speech recognizer of your own

A speech recognizer takes sound and yields text. [Extending EasyCat](README.md) explains how to use, name and test it.

## The methods

| Method | What it does |
|---|---|
| `async start_stream()` | Begins a stream. |
| `async send_audio(chunk)` | Takes one `AudioChunk`. |
| `async commit_segment() -> bool` | Asks for the text of the sound so far, and keeps the stream open. `False` means that you cannot do that. |
| `async end_stream()` | No more sound will come. |
| `events() -> AsyncIterator[STTEvent]` | Yields text as it is recognized, and ends after `end_stream()`. Each call returns a new iterator. |

A provider makes several streams in its life, one after the other. The session turns your `STTEvent` objects into
`STTPartial` and `STTFinal`. Do not send those yourself.

## A complete example

This one hears the same words in everything:

```python
import asyncio
from collections.abc import AsyncIterator

from easycat import AudioChunk, VoiceApp
from easycat.events import STTEvent, STTEventType


class FixedSTT:
    def __init__(self, transcript: str = "hello world") -> None:
        self._transcript = transcript
        self._events: asyncio.Queue[STTEvent | None] = asyncio.Queue()

    async def start_stream(self) -> None:
        self._events = asyncio.Queue()

    async def send_audio(self, chunk: AudioChunk) -> None:
        pass  # send chunk.data to your service

    async def commit_segment(self) -> bool:
        await self._events.put(STTEvent(type=STTEventType.FINAL, text=self._transcript))
        return True

    async def end_stream(self) -> None:
        await self._events.put(None)

    async def events(self) -> AsyncIterator[STTEvent]:
        while (event := await self._events.get()) is not None:
            yield event


app = VoiceApp(agent, stt=FixedSTT)
```

Send `STTEventType.PARTIAL` for a guess that can still change. [`custom_stt_provider.py`](../../examples/custom_stt_provider.py)
wraps a recognizer of EasyCat instead of replacing it.

## How a segment ends

EasyCat decides when the caller has finished, and calls `commit_segment()`. Returning `True` means that you accepted the
request. Silence needs no text, so you may send no `FINAL` for it.

An optional `pending_commit_bytes() -> int | None` says how much sound waits for a commit. EasyCat records it, and you can
then see why a commit found nothing.

## Recognizers that decide when the turn ends

Some services listen for the end of the turn themselves. Say so when you register the name:

```python
register_stt_provider("acme", AcmeSTT, AcmeSTTConfig, capabilities={"native_endpointing"})
```

The turn then ends with a `FINAL` event whose `ends_turn` is true, which is the default. Send `ends_turn=False` for a
finished piece in the middle. EasyCat keeps its own voice detector for one thing: to notice that the caller interrupts.
Your stream then starts with the sound from just before that.

If only some models do this, pass a function instead:

```python
def capabilities(config: AcmeSTTConfig | None, model: str | None) -> frozenset[str]:
    selected = config.model if config else model
    return frozenset({"native_endpointing"}) if selected == "large" else frozenset()


register_stt_provider("acme", AcmeSTT, AcmeSTTConfig, capability_resolver=capabilities)
```

A recognizer that you pass as a class or an object has no name, so EasyCat ends its turns. Give it a name to change
that. `smart_turn=True` and `TurnMode.PUSH_TO_TALK` also give the decision back to EasyCat and to your app.
