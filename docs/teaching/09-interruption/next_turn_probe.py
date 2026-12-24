"""What the model is told after an interruption: cancel.py against estimate.py.

    uv run python docs/teaching/09-interruption/next_turn_probe.py

No microphone and no keys. This runs the real coordinators of both scripts with
stand-ins around them: a scripted user, a pretend model, a voice that works five
times faster than real time, and a speaker that plays at normal speed. The user
asks for a recipe, talks over the answer after four seconds, and the probe prints
the messages that the model receives for the second question. Takes five seconds.
"""

import asyncio
import contextlib
import io
import sys
import time
import types

sys.modules.setdefault("openai", types.SimpleNamespace(AsyncOpenAI=object))

import cancel  # noqa: E402
import estimate  # noqa: E402
from heard_probe import REPLY, length_ms  # noqa: E402

from easycat.audio_format import PCM16_MONO_24K, AudioChunk  # noqa: E402
from easycat.events import STTEventType, TTSEventType  # noqa: E402
from easycat.runtime import InMemoryRingBuffer  # noqa: E402

USER_SAYS = ["How do I make tomato soup?", "Sorry, what came after the onion?"]
INTERRUPT_AFTER_MS = 4_000
VOICE_SPEED = 5
CHUNK_MS = 100


class Model:
    """Stands in for the OpenAI client and keeps the messages it is sent."""

    def __init__(self) -> None:
        self.requests: list[list[dict]] = []
        self.chat = types.SimpleNamespace(completions=self)

    async def create(self, *, messages, **_options):
        self.requests.append(messages)
        return self._stream()

    async def _stream(self):
        for sentence in REPLY:
            delta = types.SimpleNamespace(content=f"{sentence} ")
            yield types.SimpleNamespace(choices=[types.SimpleNamespace(delta=delta)])


class Voice:
    async def synthesize(self, tts_input):
        for _ in range(0, length_ms(tts_input.text), CHUNK_MS):
            await asyncio.sleep(CHUNK_MS / 1000 / VOICE_SPEED)
            audio = AudioChunk(data=bytes(48 * CHUNK_MS), format=PCM16_MONO_24K)
            yield types.SimpleNamespace(type=TTSEventType.AUDIO, audio=audio)

    async def cancel(self) -> None:
        pass


class Speaker:
    """Plays what it is given at normal speed."""

    def __init__(self) -> None:
        self.silent_at = time.monotonic()
        self.sent_ms = 0

    async def send_audio(self, chunk) -> bool:
        length = len(chunk.data) / 48
        self.silent_at = max(self.silent_at, time.monotonic()) + length / 1000
        self.sent_ms += length
        return True

    async def clear_audio(self) -> None:
        self.silent_at = time.monotonic()

    def pending_playout_ms(self) -> float:
        return max(0.0, self.silent_at - time.monotonic()) * 1000


class Recogniser:
    def __init__(self, text: str) -> None:
        self.text = text

    async def start_stream(self) -> None: ...
    async def send_audio(self, _chunk) -> None: ...
    async def end_stream(self) -> None: ...

    async def events(self):
        yield types.SimpleNamespace(type=STTEventType.FINAL, text=self.text)


async def second_request(chapter) -> list[dict] | None:
    """Ask, interrupt, and return the messages of the second model request, if one comes."""
    model, speaker, mic = Model(), Speaker(), asyncio.Queue()
    recognisers = iter([Recogniser(text) for text in USER_SAYS])
    running = asyncio.create_task(
        chapter.coordinator(
            mic, lambda: next(recognisers), model, Voice(), speaker, InMemoryRingBuffer()
        )
    )

    async def user_speaks() -> None:
        for event in ("speech_started", "frame", "speech_ended"):
            await mic.put((event, None))

    await user_speaks()
    while speaker.sent_ms - speaker.pending_playout_ms() < INTERRUPT_AFTER_MS:  # noqa: ASYNC110
        await asyncio.sleep(0.01)
    await user_speaks()
    give_up_at = time.monotonic() + 3
    while len(model.requests) < 2 and time.monotonic() < give_up_at:  # noqa: ASYNC110
        await asyncio.sleep(0.01)

    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    return model.requests[1] if len(model.requests) == 2 else None


async def main() -> None:
    with contextlib.redirect_stdout(io.StringIO()):  # hide the scripts' own prints
        told = await asyncio.gather(second_request(cancel), second_request(estimate))
    for name, messages in zip(("cancel.py", "estimate.py"), told, strict=True):
        if messages is None:
            print(f"{name}: the model never got the second question\n")
            continue
        print(f"{name}: the second request says")
        for message in messages[1:]:
            print(f"  {message['role']:<10} {message['content'].strip()}")
        print()


if __name__ == "__main__":
    asyncio.run(main())
