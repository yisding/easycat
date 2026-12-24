"""Four ways the parrot goes wrong, replayed without a microphone or an API key.

Each case feeds the chapter's real parrot loop a scripted list of STT messages, the
kind Deepgram sends. Speech is stubbed out, and the clock is simulated: it jumps to the
next event, so the run is instant and the times are exact.

    uv run python docs/teaching/03-parrot-naive/parrot_failures_probe.py
    uv run python docs/teaching/03-parrot-naive/parrot_failures_probe.py --save

``--save`` also writes each case's journal to ``runs/``, for ``inspect_timeout.py``.
"""

from __future__ import annotations

import argparse
import asyncio
import selectors
from types import SimpleNamespace

import main as chapter

from easycat.events import STTEvent, STTEventType
from easycat.journal import InMemoryRingBuffer

PARTIAL, FINAL = STTEventType.PARTIAL, STTEventType.FINAL
Message = tuple[float, STTEventType, str]  # (seconds since the start, kind, text)

CASES: dict[str, list[Message]] = {
    "A pause in the middle. You say: The capital of France is... uh... Paris.": [
        (0.6, PARTIAL, "the capital of"),
        (1.0, PARTIAL, "the capital of France is"),
        (1.3, FINAL, "the capital of France is"),
        # "uh" is sound, but this STT leaves it out, so nothing arrives here
        (2.6, PARTIAL, "Paris"),
        (2.8, FINAL, "Paris"),
    ],
    "No pause at all, with STT updates one second apart.": [
        (1.0, PARTIAL, "I would like"),
        (2.0, PARTIAL, "I would like to order a"),
        (3.0, PARTIAL, "I would like to order a large pizza with"),
        (4.0, FINAL, "I would like to order a large pizza with mushrooms"),
    ],
    "One short question, and its final arrives late.": [
        (0.4, PARTIAL, "what time is it"),
        (1.2, FINAL, "what time is it"),
    ],
    "One sentence that STT delivers as two finished segments.": [
        (0.4, PARTIAL, "the capital of"),
        (0.7, FINAL, "the capital of France is"),
        (1.0, PARTIAL, "Paris"),
        (1.2, FINAL, "Paris"),
    ],
}


class SkipAhead(selectors.DefaultSelector):
    """Lets an event loop run on a simulated clock: jump to the next timer, never wait."""

    def __init__(self) -> None:
        super().__init__()
        self.now = 0.0

    def select(self, timeout: float | None = None):
        if timeout:
            self.now += timeout
        return super().select(0)


class ScriptedSTT:
    def __init__(self, messages: list[Message]) -> None:
        self.messages = messages

    async def events(self):
        loop = asyncio.get_running_loop()
        for at, kind, text in self.messages:
            await asyncio.sleep(at - loop.time())
            yield STTEvent(type=kind, text=text)
        await asyncio.sleep(chapter.SILENCE_TIMEOUT_S + 1)  # let the last timer run out


async def _listen_and_parrot(messages: list[Message], journal: InMemoryRingBuffer) -> None:
    queue: asyncio.Queue = asyncio.Queue()
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(chapter.listen_stt(ScriptedSTT(messages), queue, journal, 0.0))
        tasks.create_task(chapter.parrot_events(None, queue, journal, 0.0))


def replay(messages: list[Message]) -> InMemoryRingBuffer:
    """Run the real parrot loop over scripted messages and return its journal."""

    async def silent_speak(_transport, _text: str) -> tuple[int, int]:
        return 1, 0

    journal = InMemoryRingBuffer(capacity=1_000)
    clock = SkipAhead()
    loop = asyncio.SelectorEventLoop(clock)
    loop.time = lambda: clock.now
    real = chapter.speak, chapter.time
    chapter.speak, chapter.time = silent_speak, SimpleNamespace(monotonic=lambda: clock.now)
    try:
        loop.run_until_complete(_listen_and_parrot(messages, journal))
    finally:
        chapter.speak, chapter.time = real
        loop.close()
    return journal


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Replay four ways the parrot goes wrong.")
    parser.add_argument("--save", action="store_true", help="write each journal to runs/")
    save = parser.parse_args().save
    for number, (title, messages) in enumerate(CASES.items(), start=1):
        print(f"{number}. {title}")
        journal = replay(messages)
        if save:
            chapter.write_bundle(journal, f"ch03-case-{number}")
        print()
