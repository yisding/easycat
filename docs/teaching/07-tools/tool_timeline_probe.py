"""Show what the user hears while a tool runs, with and without a filler.

No keys, microphone or speaker needed. The model, the voice and the tool are fakes with
fixed speeds (the constants below, chosen to be plausible). The tool loop, the filler
timer and the drain are the real functions from this chapter's main.py. Time is
simulated, so the numbers are the same on every machine.

    uv run python docs/teaching/07-tools/tool_timeline_probe.py
    uv run python docs/teaching/07-tools/tool_timeline_probe.py --draw
    uv run python docs/teaching/07-tools/tool_timeline_probe.py --draw --filler "One moment."

``--bundle PATH`` draws the turns in a bundle that main.py saved.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib
import io
import itertools
import json
import re
import selectors
import sys
import types
from collections.abc import Iterable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from easycat.events import STTEvent, STTEventType, TTSEventType
from easycat.journal import InMemoryRingBuffer
from easycat.testing.turns import load_bundle

FIRST_TOKEN_MS = 400  # every model call pays this again
TOKEN_MS = 20
TTS_FIRST_AUDIO_MS = 250
SPEECH_CHARS_PER_S = 15
TTS_SPEEDUP = 3

TOOL_TIMES_MS = (50, 500, 1500, 4000)
TOOL_CALL = ('{"', "city", '":', ' "', "Tokyo", '"}')  # arguments arrive in pieces
ANSWER = "It is sunny and seventeen degrees in Tokyo."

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


async def sleep_ms(ms: float) -> None:
    await asyncio.sleep(ms / 1000)


def model_chunk(content: str | None = None, tool_call: SimpleNamespace | None = None):
    delta = SimpleNamespace(content=content, tool_calls=[tool_call] if tool_call else None)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta)])


class FakeModel:
    """First call: ask for the weather tool. Second call: answer the question."""

    def __init__(self) -> None:
        self.calls = 0
        self.chat = SimpleNamespace(completions=self)

    async def create(self, **_request):
        self.calls += 1
        return self.ask_for_tool() if self.calls == 1 else self.answer()

    async def ask_for_tool(self):
        await sleep_ms(FIRST_TOKEN_MS)
        for position, piece in enumerate(("", *TOOL_CALL)):
            await sleep_ms(TOKEN_MS)
            function = SimpleNamespace(name=None if position else "get_weather", arguments=piece)
            call_id = None if position else "call-1"
            yield model_chunk(tool_call=SimpleNamespace(index=0, id=call_id, function=function))

    async def answer(self):
        await sleep_ms(FIRST_TOKEN_MS)
        for token in re.findall(r"\s*[\w']+|[^\w\s]", ANSWER):
            await sleep_ms(TOKEN_MS)
            yield model_chunk(content=token)


class FakeVoice:
    """Looks like a TTS provider. Emits 100 ms of speech at a time."""

    async def synthesize(self, payload):
        speech_ms = len(payload.text) / SPEECH_CHARS_PER_S * 1000
        await sleep_ms(TTS_FIRST_AUDIO_MS)
        while speech_ms > 0:
            chunk_ms = min(100.0, speech_ms)
            speech_ms -= chunk_ms
            yield SimpleNamespace(
                type=TTSEventType.AUDIO, audio=SimpleNamespace(duration_ms=chunk_ms)
            )
            await sleep_ms(chunk_ms / TTS_SPEEDUP)


class FakeSpeaker:
    async def send_audio(self, _chunk) -> bool:
        return True


class FakeSTT:
    async def events(self):
        yield STTEvent(type=STTEventType.FINAL, text="What is the weather in Tokyo?")


async def one_turn(tool_ms: float, journal: InMemoryRingBuffer) -> None:
    async def get_weather(city: str) -> str:
        await sleep_ms(tool_ms)
        return f"{city}: sunny, 17 degrees Celsius."

    chapter.TOOL_IMPLS["get_weather"] = get_weather
    chapter.time = SimpleNamespace(monotonic=asyncio.get_running_loop().time)
    with contextlib.redirect_stdout(io.StringIO()):
        await chapter.run_turn(FakeSpeaker(), FakeSTT(), FakeModel(), FakeVoice(), journal)


def simulate(tool_ms: float, filler: str | None) -> dict[str, Any]:
    """Run one turn and return its timeline. ``filler=None`` waits in silence."""
    chapter.FILLER_AFTER_S = 0.3 if filler else None
    chapter.FILLER = filler or ""
    journal = InMemoryRingBuffer(capacity=1_000)
    with asyncio.Runner(loop_factory=SimulatedClockLoop) as runner:
        runner.run(one_turn(tool_ms, journal))
    return timelines({"name": row.name, "data": row.data} for row in journal.read())[0]


def timelines(records: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Turn chapter 7 journal records into (start, end) spans, in ms after STT final."""
    turns: list[dict[str, Any]] = []
    for record in records:
        name, data = record["name"], record.get("data") or {}
        if name == "stt.final":
            zero = data["t_ms"]
            turns.append({"text": data["text"], "model": [], "tool": [], "heard": []})
        elif name == "stage.agent.execute":
            turns[-1]["model"].append((data["start_ms"] - zero, data["end_ms"] - zero))
        elif name == "tool.call.result":
            end = data["t_ms"] - zero
            turns[-1]["tool"].append((end - data["elapsed_ms"], end))
        elif name == "stage.tts.execute" and data["first_audio_ms"] is not None:
            # Audio waits its turn: a piece starts when it exists and the last one is over.
            heard = turns[-1]["heard"]
            start = max(data["first_audio_ms"] - zero, heard[-1][1] if heard else 0)
            is_answer = data["kind"] == "reply" and data["llm_pass"] == len(turns[-1]["model"])
            heard.append((start, start + data["audio_ms"], is_answer))
    return turns


def summary(turn: dict[str, Any]) -> dict[str, int]:
    heard = turn["heard"]
    silences = [heard[0][0]] + [
        after[0] - before[1] for before, after in itertools.pairwise(heard)
    ]
    return {
        "first_sound_ms": round(heard[0][0]),
        "answer_starts_ms": round(next(start for start, _, answer in heard if answer)),
        "longest_silence_ms": round(max(silences)),
    }


def draw(turn: dict[str, Any], column_ms: int = 100) -> str:
    """One text column is 100 ms."""

    def row(label: str, spans: list[tuple[float, float, str]]) -> str:
        line = ""
        for start, end, mark in spans:
            first, last = round(start / column_ms), round(end / column_ms)
            line = line.ljust(first) + mark * max(1, last - first)
        return f"    {label:<14s}" + (line[:63] + ">" if len(line) > 64 else line)

    waits = [(0.0, turn["heard"][0][0], "_")]
    for before, after in itertools.pairwise(turn["heard"]):
        waits.append((before[1], after[0], "_"))
    sounds = [(start, end, "A" if answer else "f") for start, end, answer in turn["heard"]]
    spoken = sorted([span for span in waits if span[1] - span[0] >= 1] + sounds)
    return "\n".join(
        [
            f"    {'seconds':<14s}" + "         ".join("0123456"),
            row("model works", [(*span, str(n % 10)) for n, span in enumerate(turn["model"], 1)]),
            row("tool runs", [(*span, "t") for span in turn["tool"]]),
            row("you hear", spoken),
        ]
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--draw", action="store_true", help="Print timelines, not JSON.")
    parser.add_argument("--filler", default=chapter.FILLER, help="What the bot says.")
    parser.add_argument("--bundle", type=Path, help="Draw a bundle saved by main.py.")
    args = parser.parse_args()

    legend = "1 2 model calls   t tool   _ silence   f filler   A answer   one column = 100 ms\n"
    if args.bundle:
        print(legend)
        for turn in timelines(load_bundle(args.bundle).records()):
            if turn["heard"]:
                print(f"{turn['text']!r}: {summary(turn)}\n{draw(turn)}\n")
        return

    rows = []
    for tool_ms in TOOL_TIMES_MS:
        plain, covered = simulate(tool_ms, None), simulate(tool_ms, args.filler)
        rows.append(
            {"tool_ms": tool_ms, "no_filler": summary(plain), "with_filler": summary(covered)}
        )
        if args.draw:
            print(legend if tool_ms == TOOL_TIMES_MS[0] else "", end="")
            print(f"tool takes {tool_ms} ms, no filler\n{draw(plain)}\n")
            print(f"tool takes {tool_ms} ms, filler after 300 ms\n{draw(covered)}\n")
    if not args.draw:
        print(json.dumps(rows, indent=2))


if __name__ == "__main__":
    main()
