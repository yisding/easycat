"""Run twelve pauses through four ways of deciding that a turn is over.

No keys, microphone or model needed. The pauses in ``sample_pauses.json`` are made up,
and so are the probabilities, which stand in for the smart-turn model. The detector is
the real one from this chapter's main.py. Time is simulated.

    uv run python docs/teaching/08-smart-turn/endpoint_wait_probe.py
    uv run python docs/teaching/08-smart-turn/endpoint_wait_probe.py --table
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib
import io
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

from easycat.events import VADStartSpeaking, VADStopSpeaking
from easycat.journal import InMemoryRingBuffer

SAMPLES = Path(__file__).with_name("sample_pauses.json")
FRAME_MS = 20
SPEECH_MS = 1000  # every stretch of talking in the sample is this long
MIN_SPEECH_MS = 250  # EasyCat's default: how much speech convinces the VAD
INFERENCE_MS = 40  # how long the stand-in model takes

# main.py needs the OpenAI package only to build a real client, so a missing one is fine.
sys.modules.setdefault("openai", types.SimpleNamespace(AsyncOpenAI=object))
chapter = importlib.import_module("main")


class Clock:
    """Frames arrive every 20 ms. A slow step makes the next frames wait in a queue."""

    now_ms = 0.0

    def monotonic(self) -> float:
        return self.now_ms / 1000

    def frame_arrives(self, index: int) -> None:
        # The tiny extra keeps "at least 800 ms" from failing on float rounding.
        self.now_ms = max(self.now_ms, index * (FRAME_MS + 1e-6))


class ScriptedVAD:
    """Reports speech after 250 ms of it, and a pause after ``silence_ms`` of quiet."""

    def __init__(self, silence_ms: int) -> None:
        self.silence_ms = silence_ms
        self.speaking = False
        self.run_ms = 0  # how long the opposite of ``speaking`` has lasted

    async def process(self, is_speech: bool):
        self.run_ms = self.run_ms + FRAME_MS if is_speech != self.speaking else 0
        if is_speech and self.run_ms >= MIN_SPEECH_MS:
            self.speaking, self.run_ms = True, 0
            yield VADStartSpeaking()
        elif not is_speech and self.run_ms >= self.silence_ms:
            self.speaking, self.run_ms = False, 0
            yield VADStopSpeaking()


class ScriptedSmartTurn:
    """Stands in for the model: takes 40 ms and returns the sample's probability."""

    def __init__(self, clock: Clock, probability: float, inference_ms: int) -> None:
        self.clock, self.probability, self.inference_ms = clock, probability, inference_ms

    async def detect(self, _audio):
        self.clock.now_ms += self.inference_ms
        return SimpleNamespace(probability=self.probability, prediction="scripted")


async def run_case(
    sample: dict, *, silence_ms: int, smart: bool, inference_ms: int = INFERENCE_MS
) -> dict[str, object]:
    """Feed one sample to the detector and return how its first turn ended."""
    clock = Clock()
    chapter.time = clock
    journal = InMemoryRingBuffer(capacity=100)
    detector = chapter.MiniTurnDetector(
        ScriptedVAD(silence_ms),
        silence_wait_ms=silence_ms,
        smart_turn=ScriptedSmartTurn(clock, sample["probability"], inference_ms)
        if smart
        else None,
        journal=journal,
    )

    talk = [True] * (SPEECH_MS // FRAME_MS)
    rest = [False] * (2000 // FRAME_MS)
    pause = [False] * ((sample["pause_ms"] or 0) // FRAME_MS)
    speech = talk if sample["user_was_done"] else talk + pause + talk

    async def microphone():
        for index, is_speech in enumerate(speech + rest, start=1):
            clock.frame_arrives(index)
            yield is_speech

    with contextlib.redirect_stdout(io.StringIO()):
        async for _ in detector.frames(microphone()):
            pass
    end = next(row.data for row in journal.read() if row.name == "turn.endpoint_commit")
    return {
        "cut_off": end["committed_at_ms"] < len(speech) * FRAME_MS,
        "wait_ms": round(end["endpoint_wait_ms"]),
        "reason": end["reason"],
        "silence_ms": end["silence_wait_ms"],
        "model_ms": round(end["classification_inference_ms"] or 0),
        "pending_ms": round(end["pending_wait_ms"]),
    }


POLICIES = {
    "silence 200": {"silence_ms": 200, "smart": False},
    "silence 500": {"silence_ms": 500, "smart": False},
    "silence 800": {"silence_ms": chapter.VAD_BASELINE_SILENCE_MS, "smart": False},
    "smart-turn": {"silence_ms": chapter.SMART_EARLY_SILENCE_MS, "smart": True},
}


async def compare(samples: list[dict]) -> dict[str, dict[str, object]]:
    report: dict[str, dict[str, object]] = {}
    for policy, settings in POLICIES.items():
        results = [await run_case(sample, **settings) for sample in samples]
        waits = [
            result["wait_ms"]
            for sample, result in zip(samples, results, strict=True)
            if sample["user_was_done"]
        ]
        report[policy] = {
            "cut_off_mid_sentence": sum(bool(result["cut_off"]) for result in results),
            "average_wait_after_the_end_ms": round(sum(waits) / len(waits)),
            "results": results,
        }
    return report


def table(samples: list[dict], report: dict[str, dict[str, object]]) -> str:
    def cell(sample: dict, result: dict) -> str:
        if sample["user_was_done"]:
            return f"{result['wait_ms']} ms"
        return "CUT OFF" if result["cut_off"] else "ok"

    lines = [f"{'':<38}" + "".join(f"{policy:>13}" for policy in report)]
    for done, title in ((False, "Paused, then went on"), (True, "Finished")):
        lines.append(title)
        for number, sample in enumerate(samples):
            if sample["user_was_done"] is not done:
                continue
            pause = "" if done else f"{sample['pause_ms']} ms"
            cells = [cell(sample, row["results"][number]) for row in report.values()]
            lines.append(f"  {sample['said']:<28}{pause:>8}" + "".join(f"{c:>13}" for c in cells))
    for label, key in (
        ("People cut off mid-sentence", "cut_off_mid_sentence"),
        ("Average wait after the end, ms", "average_wait_after_the_end_ms"),
    ):
        lines.append(f"{label:<38}" + "".join(f"{row[key]:>13}" for row in report.values()))
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--table", action="store_true", help="Print a table, not JSON.")
    args = parser.parse_args()
    samples = json.loads(SAMPLES.read_text(encoding="utf-8"))
    report = asyncio.run(compare(samples))
    if args.table:
        print(table(samples, report))
        return
    paths = {
        name: {key: value for key, value in result.items() if key != "cut_off"}
        for name, result in (
            ("silence_only", report["silence 800"]["results"][6]),
            ("model_says_done", report["smart-turn"]["results"][6]),
            ("model_says_not_done", report["smart-turn"]["results"][11]),
        )
    }
    policies = {
        policy: {key: value for key, value in row.items() if key != "results"}
        for policy, row in report.items()
    }
    print(json.dumps({"three_ways_a_turn_ends": paths, "policies": policies}, indent=2))


if __name__ == "__main__":
    main()
