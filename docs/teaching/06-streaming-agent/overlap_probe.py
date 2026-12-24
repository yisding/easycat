"""Compare speaking a reply in one piece with speaking it sentence by sentence.

No keys, microphone or speaker needed. The model, the voice and the speaker are
fakes with fixed speeds (the constants below, chosen to be plausible). The sentence
splitter and the TTS drain are the real functions from this chapter's main.py. Time
is simulated, so the numbers are the same on every machine.

    uv run python docs/teaching/06-streaming-agent/overlap_probe.py
    uv run python docs/teaching/06-streaming-agent/overlap_probe.py --draw
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import re
import selectors
import sys
import types
from types import SimpleNamespace

from easycat.events import TTSEventType
from easycat.runtime import InMemoryRingBuffer

FIRST_TOKEN_MS = 400  # the model reads the prompt and thinks
TOKEN_MS = 20  # then writes 50 tokens per second
TTS_FIRST_AUDIO_MS = 250  # the voice needs this long to start, for every piece
SPEECH_CHARS_PER_S = 15  # a normal speaking rate
TTS_SPEEDUP = 3  # audio is made three times faster than it plays

REPLIES = {
    "one short sentence": "The capital of France is Paris.",
    "five sentences": (
        "A rainbow needs sun and rain at the same time. Sunlight bends as it enters each "
        "raindrop. It bounces off the back and bends again on the way out. Every colour "
        "bends by a slightly different amount. So the white light spreads into bands."
    ),
    "tiny opener": (
        "Sure! The capital of France is Paris, which sits on the river Seine and has "
        "about two million residents inside the city limits."
    ),
    "one long sentence": (
        "The capital of France is Paris, which sits on the river Seine and has "
        "about two million residents inside the city limits."
    ),
}

# main.py needs the OpenAI package only to build a real client, so a missing one is fine.
sys.modules.setdefault("openai", types.SimpleNamespace(AsyncOpenAI=object))
chapter = importlib.import_module("main")


class SimulatedClockLoop(asyncio.SelectorEventLoop):
    """An event loop that jumps to the next timer instead of waiting for it."""

    def __init__(self) -> None:
        self.now = 0.0
        loop = self

        class JumpingSelector(selectors.DefaultSelector):
            def select(self, timeout=None):
                loop.now += timeout or 0.0
                return super().select(0)

        super().__init__(JumpingSelector())

    def time(self) -> float:
        return self.now


def now_ms() -> float:
    return asyncio.get_running_loop().time() * 1000


async def sleep_ms(ms: float) -> None:
    await asyncio.sleep(ms / 1000)


def tokens(text: str) -> list[str]:
    """Roughly what a model's tokenizer does: words and punctuation marks."""
    return re.findall(r"\s*[\w']+|[^\w\s]", text)


class FakeModel:
    """Looks like the OpenAI client. Writes one token every TOKEN_MS."""

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.written: list[tuple[float, str]] = []
        self.chat = SimpleNamespace(completions=self)

    async def create(self, **_request):
        async def stream():
            await sleep_ms(FIRST_TOKEN_MS)
            for token in tokens(self.reply):
                await sleep_ms(TOKEN_MS)
                self.written.append((now_ms(), token))
                yield SimpleNamespace(
                    choices=[SimpleNamespace(delta=SimpleNamespace(content=token))]
                )

        return stream()


class FakeVoice:
    """Looks like a TTS provider. Emits 100 ms of speech at a time."""

    def __init__(self) -> None:
        self.pieces: list[dict[str, float]] = []

    async def synthesize(self, payload):
        piece = len(self.pieces) + 1
        self.pieces.append({"asked_ms": now_ms()})
        speech_ms = len(payload.text) / SPEECH_CHARS_PER_S * 1000
        await sleep_ms(TTS_FIRST_AUDIO_MS)
        self.pieces[-1]["first_audio_ms"] = now_ms()
        while speech_ms > 0:
            chunk_ms = min(100.0, speech_ms)
            speech_ms -= chunk_ms
            yield SimpleNamespace(
                type=TTSEventType.AUDIO, audio=SimpleNamespace(piece=piece, ms=chunk_ms)
            )
            await sleep_ms(chunk_ms / TTS_SPEEDUP)
        self.pieces[-1]["done_ms"] = now_ms()


class FakeSpeaker:
    """Plays chunks in order and notes every moment it had nothing to play."""

    def __init__(self) -> None:
        self.played: list[tuple[float, float, int]] = []
        self.holes: list[tuple[float, float]] = []

    async def send_audio(self, chunk) -> bool:
        start = now_ms()
        if self.played:
            end_of_last = self.played[-1][1]
            if start > end_of_last + 1:
                self.holes.append((end_of_last, start))
            start = max(start, end_of_last)
        self.played.append((start, start + chunk.ms, chunk.piece))
        return True


async def write_whole_reply(client, _user_text, queue, _journal) -> None:
    """Chapter 5's way: collect the complete reply, then hand it over in one piece."""
    stream = await client.chat.completions.create()
    await queue.put("".join([chunk.choices[0].delta.content async for chunk in stream]))
    await queue.put(None)


async def speak(reply: str, write_reply):
    chapter.time = SimpleNamespace(monotonic=asyncio.get_running_loop().time)
    model, voice, speaker = FakeModel(reply), FakeVoice(), FakeSpeaker()
    queue: asyncio.Queue[str | None] = asyncio.Queue()
    journal = InMemoryRingBuffer(capacity=1_000)
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(write_reply(model, "question", queue, journal))
        tasks.create_task(chapter.drain_sentences_to_speaker(voice, speaker, queue, journal))
    return model, voice, speaker


def simulate(reply: str, write_reply):
    with asyncio.Runner(loop_factory=SimulatedClockLoop) as runner:
        return runner.run(speak(reply, write_reply))


def compare(name: str, reply: str) -> dict[str, object]:
    _, _, whole = simulate(reply, write_whole_reply)
    _, _, split = simulate(reply, chapter.stream_sentences_to_tts)
    whole_ms, split_ms = whole.played[0][0], split.played[0][0]
    return {
        "reply": name,
        "tokens": len(tokens(reply)),
        "first_audio_whole_reply_ms": round(whole_ms),
        "first_audio_by_sentence_ms": round(split_ms),
        "saved_ms": round(whole_ms - split_ms),
        "silent_holes_ms": [round(end - start) for start, end in split.holes],
    }


def draw(name: str, reply: str) -> str:
    """Three rows of text per run. Digits number the pieces handed to the voice."""
    lines = [f"{name}: {reply[:55]}{'...' if len(reply) > 55 else ''}"]
    for title, write_reply in (
        ("whole reply at once", write_whole_reply),
        ("sentence by sentence", chapter.stream_sentences_to_tts),
    ):
        model, voice, speaker = simulate(reply, write_reply)
        rows = {row: [" "] * 200 for row in ("model writes", "voice makes", "you hear")}

        def fill(row: str, start: float, end: float, mark: str, rows=rows) -> None:
            first, last = round(start / 100), round(end / 100)
            rows[row][first : max(first + 1, last)] = mark * max(1, last - first)

        writing_from = model.written[0][0] - TOKEN_MS
        fill("model writes", 0, writing_from, ".")
        fill("model writes", writing_from, model.written[-1][0], "w")
        for number, piece in enumerate(voice.pieces, start=1):
            fill("voice makes", piece["asked_ms"], piece["first_audio_ms"], ".")
            fill("voice makes", piece["first_audio_ms"], piece["done_ms"], str(number))
        for start, end, number in speaker.played:
            fill("you hear", start, end, str(number))
        for start, end in speaker.holes:
            fill("you hear", start, end, "_")

        lines.append(f"\n  {title}: first audio after {speaker.played[0][0]:.0f} ms")
        lines.append(f"    {'seconds':<14s}" + "         ".join("012345"))
        for row, marks in rows.items():
            text = "".join(marks).rstrip()
            lines.append(f"    {row:<14s}" + (text[:59] + ">" if len(text) > 60 else text))
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--draw", action="store_true", help="Print timelines, not JSON.")
    if parser.parse_args().draw:
        print("One column is 100 ms.  . waiting   w writing   1 2 3 pieces   _ silence")
        print("Timelines stop after 6 seconds; > means the audio goes on.\n")
        print("\n".join(draw(name, reply) for name, reply in REPLIES.items()))
        return
    print(json.dumps([compare(name, reply) for name, reply in REPLIES.items()], indent=2))


if __name__ == "__main__":
    main()
