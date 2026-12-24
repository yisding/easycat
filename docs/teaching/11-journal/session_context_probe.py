"""What happened in the gap? The same question with and without session records.

    uv run python docs/teaching/11-journal/session_context_probe.py

Finds the longest wait between two ``tts_audio`` records in the stutter bundle, then
lists the records inside it twice: only those that carry the turn's id, and those that
belong to the session but to no turn.
"""

import importlib.util
import itertools
import json
import sys
from pathlib import Path

from easycat.testing.turns import load_bundle

TURN = "ch11-bug02-turn-1"


def load_investigator():
    path = Path(__file__).with_name("investigate.py")
    spec = importlib.util.spec_from_file_location("teaching_ch11_context_probe", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def probe() -> dict[str, object]:
    investigator = load_investigator()
    bundle = load_bundle(Path(__file__).parent / "bundles" / "bug_02_tts_stutter.bundle")
    zero_ns = next(iter(bundle.records()))["timing"]["wall_ns"]

    def ms(record) -> int:
        return round((record["timing"]["wall_ns"] - zero_ns) / 1e6)

    audio = investigator.query_records(bundle, turn=TURN, name="tts_audio")
    before, after = max(itertools.pairwise(audio), key=lambda pair: ms(pair[1]) - ms(pair[0]))

    def inside_gap(**query) -> list[str]:
        records = investigator.query_records(bundle, turn=TURN, **query)
        return [
            f"{ms(record)} ms {record['name']}"
            for record in records
            if ms(before) < ms(record) < ms(after)
        ]

    with_turn_id = inside_gap()
    everything = inside_gap(include_session_context=True)
    return {
        "longest_wait_for_audio_ms": ms(after) - ms(before),
        "records_with_the_turn_id": with_turn_id,
        "records_without_a_turn_id": [line for line in everything if line not in with_turn_id],
    }


if __name__ == "__main__":
    print(json.dumps(probe(), indent=2))
