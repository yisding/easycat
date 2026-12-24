"""Is there a silence timeout that works? Try five of them on ten turns.

Every turn goes through the chapter's real parrot loop on a simulated clock. To give the
timer its best chance, STT here sends an update every 100 ms while someone is talking, so
the only gaps are real pauses. The pauses are invented but ordinary. Edit ``TURNS`` to
try your own.

    uv run python docs/teaching/03-parrot-naive/timeout_policy_probe.py
"""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout

import main as chapter
from parrot_failures_probe import PARTIAL, Message, replay

TIMEOUTS_MS = (200, 500, 700, 1000, 1500)

# What one person said in one turn. The numbers are pauses in milliseconds.
TURNS: list[list[str | int]] = [
    ["yes"],
    ["what time is it"],
    ["cancel my order please"],
    ["hello is that", 250, "the pharmacy"],
    ["apples", 350, "bananas", 350, "pears"],
    ["on Tuesday", 550, "no Wednesday"],
    ["my number is 415", 600, "555", 550, "0199"],
    ["can you move it to", 650, "the ninth"],
    ["the capital of France is", 900, "Paris"],
    ["I was thinking", 1300, "we should order pizza"],
]


def to_messages(turn: list[str | int]) -> tuple[list[Message], float]:
    """Turn words and pauses into STT messages. Also return when the talking ended."""
    now, text = 0.1, ""
    messages: list[Message] = []
    for part in turn:
        if isinstance(part, int):
            now += part / 1000
            continue
        text = f"{text} {part}".strip()
        for step in range(3 * len(part.split()) + 1):  # 300 ms a word, an update every 100 ms
            messages.append((now + step / 10, PARTIAL, text))
        now = messages[-1][0]
    return messages, now


def try_timeout(timeout_ms: int) -> dict[str, object]:
    real_timeout = chapter.SILENCE_TIMEOUT_S
    chapter.SILENCE_TIMEOUT_S = timeout_ms / 1000
    cut_short = 0
    waits = []
    try:
        for turn in TURNS:
            messages, stopped_talking = to_messages(turn)
            with redirect_stdout(io.StringIO()):
                journal = replay(messages)
            fires = [r.data["offset_ms"] for r in journal.read() if r.name == "parrot.fire"]
            cut_short += len(fires) > 1
            waits.append(round(fires[-1] - stopped_talking * 1000))
    finally:
        chapter.SILENCE_TIMEOUT_S = real_timeout
    return {
        "timeout_ms": timeout_ms,
        "turns_cut_short": f"{cut_short} of {len(TURNS)}",
        "wait_after_every_turn_ms": max(waits),
    }


if __name__ == "__main__":
    rows = [json.dumps(try_timeout(timeout_ms)) for timeout_ms in TIMEOUTS_MS]
    print("[\n  " + ",\n  ".join(rows) + "\n]")
