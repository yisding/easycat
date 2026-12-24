"""Chapter 12: what a dashboard says about a turn, and what the caller went through.

    uv run python docs/teaching/12-evals-and-latency/where_is_the_wait.py

Reads one turn from its bundle. The two "improvements" are arithmetic on that turn: each
one takes 200 ms off a different part of the wait.
"""

from __future__ import annotations

import json
from pathlib import Path

from latency_budget import split_the_wait

from easycat.testing.turns import load_bundle

BUNDLE = Path(__file__).parent / "bundles" / "turn_04_real_interrupt.bundle"
WAITING, FIRST_WORD, FIRST_SOUND = (
    "waiting for the user to finish",
    "first word from the agent",
    "first sound from the voice",
)


def compare(parts: dict[str, float]) -> dict[str, float]:
    # turn_total_latency_ms starts when EasyCat decides that the turn has ended, so it
    # holds everything except the first part.
    return {
        "the dashboard says": round(sum(parts.values()) - parts[WAITING]),
        "the caller waited": round(sum(parts.values())),
    }


def probe() -> dict[str, object]:
    parts = split_the_wait(load_bundle(BUNDLE).records())
    return {
        "turn": BUNDLE.name,
        **compare(parts),
        "parts of the wait": {name: round(ms) for name, ms in parts.items()},
        "after making the agent 200 ms faster": compare(
            {**parts, FIRST_WORD: parts[FIRST_WORD] - 200}
        ),
        "after making the end-of-turn wait 200 ms shorter": compare(
            {**parts, WAITING: parts[WAITING] - 200}
        ),
    }


if __name__ == "__main__":
    print(json.dumps(probe(), indent=2))
