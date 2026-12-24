"""Chapter 12: where did the time go in one turn?

    uv run python docs/teaching/12-evals-and-latency/latency_budget.py \\
        docs/teaching/12-evals-and-latency/bundles/turn_07_cut_off.bundle

Splits the wait between "the user went quiet" and "the first sound of the reply" into
three parts and compares each part with a budget. Every bundle must hold one turn.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterable, Mapping
from itertools import pairwise
from pathlib import Path
from typing import Any

from easycat.debug.testing import load_bundle

# Where this chapter starts, not limits that anyone enforces. They add up to 1,400 ms.
BUDGET_MS = {
    "waiting for the user to finish": 550,
    "first word from the agent": 550,
    "first sound from the voice": 300,
}
# The records that mark where one part ends and the next begins.
MARKS = ("vad_stop_speaking", "agent_request_started", "agent_delta", "tts_audio")


def split_the_wait(records: Iterable[Mapping[str, Any]]) -> dict[str, float]:
    """Milliseconds from the user's silence to the first sound, in three parts."""
    at: dict[str, float] = {}
    for record in records:
        name, ms = record["name"], record["timing"]["mono_ns"] / 1e6
        if name == "vad_stop_speaking" and "agent_request_started" not in at:
            at[name] = ms  # a user can pause more than once: keep the last pause
        elif name in MARKS:
            at.setdefault(name, ms)  # of everything else, keep the first

    missing = [name for name in MARKS if name not in at]
    if missing:
        raise ValueError(f"this turn never reached {missing[0]}")
    times = [at[name] for name in MARKS]
    lengths = [end - start for start, end in pairwise(times)]
    return dict(zip(BUDGET_MS, lengths, strict=True))


def show(path: Path) -> None:
    records = list(load_bundle(path).records())
    print(f"=== {path.name} ===")
    try:
        parts = split_the_wait(records)
    except ValueError as exc:
        print(f"  no first sound to measure: {exc}")
        return
    for name, budget in BUDGET_MS.items():
        _row(name, parts[name], budget)
    _row("the caller waited", sum(parts.values()), sum(BUDGET_MS.values()))
    for record in records:
        if record["name"] == "turn_total_latency_ms":
            print(f"  {'(turn_total_latency_ms says':32} {record['data']['value']:>5.0f} ms)")


def _row(label: str, ms: float, budget: int) -> None:
    verdict = "ok" if ms <= budget else "OVER"
    print(f"  {label:32} {ms:>5.0f} ms   budget {budget:>5,} ms   {verdict}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("bundles", type=Path, nargs="+")
    args = ap.parse_args()
    missing = [str(path) for path in args.bundles if not path.exists()]
    if missing:
        sys.exit(f"Not found: {', '.join(missing)}")
    for path in args.bundles:
        show(path)


if __name__ == "__main__":
    main()
