# A connection of your own

A transport carries sound between the caller and the bot. [Extending EasyCat](README.md) explains how to test it. A
transport has no name. Pass it to `app.session(transport)`, which returns the [session](../reference/session.md).

## The methods

| Method | What it does |
|---|---|
| `async connect()` | Opens the connection. |
| `receive_audio() -> AsyncIterator[AudioChunk]` | Yields what the caller says, and ends when they have left. |
| `async send_audio(chunk) -> bool` | Sends the bot's voice. `False` means that the chunk was thrown away. |
| `async disconnect()` | Closes the connection, and ends `receive_audio()`. |

`async clear_audio()` is optional. If you keep sound that has not been played yet, throw it away there. EasyCat calls it
when the caller interrupts, and the bot sounds as if it listens.

A transport may also have these attributes: `audio_format`, the format that it works with, and
`preferred_tts_output_format`, the one that it plays best. EasyCat asks the voice for that one.

## A complete example

This one takes sound from a method and keeps the answer in a list. `AudioQueueMixin` has the queue, and
`receive_audio()`:

```python
from easycat import AudioChunk
from easycat.transports import AudioQueueMixin


class MemoryTransport(AudioQueueMixin):
    transport_kind = "memory"

    def __init__(self) -> None:
        self._init_audio_queue(max_pending_chunks=256, max_pending_bytes=4 * 1024 * 1024)
        self.sent: list[AudioChunk] = []

    async def connect(self) -> None:
        self._connected = True
        self._client_connected.set()

    async def disconnect(self) -> None:
        self._enqueue_sentinel()  # ends receive_audio()
        self._connected = False
        await self._drain_emit_tasks()

    def feed(self, chunk: AudioChunk) -> None:
        """Take one chunk from the caller. A full queue drops it and says so."""
        self._enqueue_chunk(chunk, context="memory")

    async def send_audio(self, chunk: AudioChunk) -> bool:
        self.sent.append(chunk)
        return self._connected

    async def clear_audio(self) -> None:
        self.sent.clear()
```

```python
import asyncio

from easycat import VoiceApp

asyncio.run(VoiceApp(agent).session(MemoryTransport()).run())
```

[`custom_transport.py`](../../examples/custom_transport.py) wraps a transport of EasyCat instead.

## What `easycat.transports` offers

- `AudioQueueMixin` is the queue of the example. It has a limit for chunks and one for bytes, because a few large chunks
  can fill the memory too.
- `ServerTransportBase` adds a WebSocket server, for one caller. Write `_handle_connection(ws)`.
- `TransportDegraded` is the event for lost sound and broken connections. Send it with
  `self._emit_degraded(reason, detail)`, and the recording shows why a call sounded bad.

Without the mixin, have `set_event_bus(event_bus)` to send events, and `set_session_id(session_id)` to mark them with the
session that they belong to. The session calls both before `connect()`.

## Knowing what the caller has heard

EasyCat has to know when the caller has heard the answer: only then has the bot stopped speaking. It works that out from
the length of the sound that it sent. If your connection knows better, tell it with `pending_playout_ms() -> float`: how
much of the sound that you accepted is still to be played, and could still be thrown away by `clear_audio()`. EasyCat
stops sending while that is above 5,000, so a queue that is limited needs room for a little more than five seconds.

## Pressing keys on a phone line

`session.play_dtmf_tones("1234#")` sends the tones as sound. If the caller interrupts in the middle, `clear_audio()` cuts
them short, and the other side hears `12`. A transport whose sound waits far away, as on a phone line, can protect them
with the four methods of `ProtectedPlayback` in `easycat.providers`, whose documentation is the contract.
`TwilioTransport` implements it.

The tones come in the format that `preferred_tts_output_format` or `audio_format` names, so have one of the two.
