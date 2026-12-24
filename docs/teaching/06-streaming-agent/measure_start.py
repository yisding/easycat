"""Read a Chapter 6 bundle and show where the wait before each reply went.

    uv run python docs/teaching/06-streaming-agent/measure_start.py PATH
    uv run python docs/teaching/06-streaming-agent/measure_start.py PATH --draw

``first_audio_before_model_done_ms`` is the overlap: how long before the model's last
token the reply was already audible. It is negative when the model finished first,
which is what happens with a one-sentence reply.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from easycat.testing.turns import load_bundle

# The record that marks each milestone, and where its time is kept during a turn.
MILESTONES = {
    "agent.first_token": "_first_token_ms",
    "tts.first_audio": "_first_audio_ms",
    "agent.done": "_model_done_ms",
}


DRAW_COLUMN_MS = 100


def _timestamp_ms(record: dict[str, Any]) -> float | None:
    value = (record.get("data") or {}).get("t_ms")
    return round(float(value), 1) if isinstance(value, (int, float)) else None


def _finish_turn(turn: dict[str, Any]) -> dict[str, Any]:
    stt_final_ms = turn.pop("_stt_final_ms")
    first_token_ms = turn.pop("_first_token_ms")
    first_audio_ms = turn.pop("_first_audio_ms")
    model_done_ms = turn.pop("_model_done_ms")
    turn["stt_final_to_first_token_ms"] = (
        round(first_token_ms - stt_final_ms, 1)
        if first_token_ms is not None and stt_final_ms is not None
        else None
    )
    turn["first_token_to_first_audio_ms"] = (
        round(first_audio_ms - first_token_ms, 1)
        if first_audio_ms is not None and first_token_ms is not None
        else None
    )
    turn["stt_final_to_first_audio_ms"] = (
        round(first_audio_ms - stt_final_ms, 1)
        if first_audio_ms is not None and stt_final_ms is not None
        else None
    )
    turn["first_audio_before_model_done_ms"] = (
        round(model_done_ms - first_audio_ms, 1)
        if model_done_ms is not None and first_audio_ms is not None
        else None
    )
    return turn


def measure_records(records: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Measure each turn delimited by a Chapter 6 ``stt.final`` record."""
    turns: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    for record in records:
        name = record.get("name")
        data = record.get("data") or {}
        if name == "stt.final":
            if current is not None:
                turns.append(_finish_turn(current))
            current = {
                "stt_final_sequence": record.get("sequence"),
                "text": data.get("text"),
                "sentence_tts_ms": [],
                "_stt_final_ms": _timestamp_ms(record),
                **dict.fromkeys(MILESTONES.values()),
            }
            continue

        if current is None:
            continue
        if name in MILESTONES:
            if current[MILESTONES[name]] is None:
                current[MILESTONES[name]] = _timestamp_ms(record)
        elif name == "stage.tts.execute":
            elapsed_ms = data.get("elapsed_ms")
            if isinstance(elapsed_ms, (int, float)):
                current["sentence_tts_ms"].append(round(float(elapsed_ms), 1))

    if current is not None:
        turns.append(_finish_turn(current))
    return turns


def draw_turns(records: Iterable[dict[str, Any]]) -> str:
    """One line for the model and one for the voice, side by side in time."""
    lines: list[str] = []
    zero = first_token = 0.0
    voice, sentences = "", 0
    for record in records:
        name, data = record.get("name"), record.get("data") or {}
        if name == "stt.final":
            zero, voice, sentences = data["t_ms"], "", 0
            lines.append(f"{data.get('text')!r}, one column is {DRAW_COLUMN_MS} ms")
        elif name == "agent.first_token":
            first_token = data["t_ms"]
        elif name == "agent.done":
            waited = round((first_token - zero) / DRAW_COLUMN_MS)
            wrote = round((data["t_ms"] - zero) / DRAW_COLUMN_MS) - waited
            lines.append(f"  model writes  {'.' * waited}{'w' * max(1, wrote)}")
        elif name == "stage.tts.execute" and "start_ms" in data:
            start = round((data["start_ms"] - zero) / DRAW_COLUMN_MS)
            end = round((data["end_ms"] - zero) / DRAW_COLUMN_MS)
            sentences += 1
            voice = voice.ljust(start) + str(sentences % 10) * max(1, end - start)
        elif name == "turn.gap":
            lines.append(f"  voice makes   {voice}\n")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("bundle", type=Path, help="Chapter 6 .bundle path")
    parser.add_argument("--draw", action="store_true", help="Print timelines, not JSON.")
    args = parser.parse_args(argv)

    bundle = load_bundle(args.bundle)
    if args.draw:
        print(draw_turns(bundle.records()))
        return 0
    turns = measure_records(bundle.records())
    print(json.dumps({"bundle": str(args.bundle), "turns": turns}, indent=2, sort_keys=True))
    return 0 if turns else 1


if __name__ == "__main__":
    raise SystemExit(main())
