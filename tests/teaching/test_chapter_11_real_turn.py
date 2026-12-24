"""Chapter 11 opens with one real turn. Keep its printed journal true to the text."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from easycat.debug.testing import load_bundle
from tests.teaching import _script_runner as script_runner

ROOT = Path(__file__).resolve().parents[2]
REAL_TURN = ROOT / "docs" / "teaching" / "11-journal" / "real_turn.py"
LINE = re.compile(r"\s*(?P<ms>-?\d+) ms\s+(?P<name>\w+)\s*(?P<detail>.*)")


def _parse(lines: list[str]) -> list[tuple[int, str, str]]:
    matches = [LINE.fullmatch(line) for line in lines]
    assert all(matches), lines
    return [(int(m["ms"]), m["name"], m["detail"]) for m in matches if m]


def test_real_turn_shows_the_wait_between_transcript_and_agent(tmp_path: Path) -> None:
    bundle_path = tmp_path / "saved" / "turn.bundle"
    completed = script_runner.run(
        [sys.executable, str(REAL_TURN), "--save", str(bundle_path)],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    assert completed.stderr == ""
    report = json.loads(completed.stdout)
    rows = _parse(report["records"])
    at = {name: ms for ms, name, _ in reversed(rows)}

    assert [name for _, name, _ in rows if name != "turn_state_changed"] == [
        "vad_start_speaking",
        "turn_started",
        "vad_stop_speaking",
        "stt_segment_commit_requested",
        "stt_final",
        "turn_ended",
        "agent_request_started",
        "agent_delta",
        "tts_payload_prepared",
        "bot_started_speaking",
        "agent_final",
        "tts_audio",
        "bot_stopped_speaking",
        "turn_total_latency_ms",
    ]
    moves = [detail for _, name, detail in rows if name == "turn_state_changed"]
    assert moves[2] == "user_paused -> processing (silence_timeout)"

    # The text is there well before EasyCat decides that the user has finished. Only
    # lower bounds: a busy machine makes every step later, never earlier.
    assert at["vad_stop_speaking"] == 0
    assert at["stt_final"] >= 195
    assert at["turn_ended"] >= 495
    assert at["tts_audio"] - at["turn_ended"] >= 460
    assert "59 tts_audio" in report["left_out"]
    # 60 pieces of 20 ms: the bot is speaking until all of them have been heard.
    assert at["bot_stopped_speaking"] - at["tts_audio"] >= 1_190

    # The listing that opens the chapter shows the same records in the same order.
    readme = (REAL_TURN.parent / "README.md").read_text(encoding="utf-8")
    printed = _parse(readme.split("```text\n", 1)[1].split("\n```", 1)[0].splitlines())
    assert [row[1:2] for row in printed] == [row[1:2] for row in rows]
    shown = {name: ms for ms, name, _ in reversed(printed)}
    assert shown["bot_stopped_speaking"] - shown["tts_audio"] >= 1_190

    names = [record["name"] for record in load_bundle(bundle_path).records()]
    assert names.count("stt_final") == 1
    assert names.count("tts_audio") == 60
