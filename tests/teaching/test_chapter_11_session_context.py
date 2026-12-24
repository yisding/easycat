"""Keep Chapter 11's turn and session query scopes explicit."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

from tests.teaching import _script_runner as script_runner

ROOT = Path(__file__).resolve().parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "11-journal"
INVESTIGATE = CHAPTER / "investigate.py"
BUNDLE = CHAPTER / "bundles" / "bug_02_tts_stutter.bundle"


def load_investigator():
    spec = importlib.util.spec_from_file_location("teaching_ch11_session_context", INVESTIGATE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_session_context_probe_finds_the_cause_outside_the_turn() -> None:
    completed = script_runner.run(
        [sys.executable, str(CHAPTER / "session_context_probe.py")],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )

    assert json.loads(completed.stdout) == {
        "longest_wait_for_audio_ms": 3540,
        "records_with_the_turn_id": [
            "4330 ms agent_delta",
            "4331 ms tts_payload_prepared",
            "4335 ms stage_complete",
            "4335 ms agent_final",
        ],
        "records_without_a_turn_id": [
            "4310 ms ws_reconnect_attempt",
            "5420 ms ws_reconnect_attempt",
            "7480 ms ws_reconnect_attempt",
            "7640 ms ws_reconnect_success",
        ],
    }


def test_context_join_does_not_mix_unscoped_records_from_other_sessions() -> None:
    investigator = load_investigator()
    records = [
        {"sequence": 1, "session_id": "a", "turn_id": None, "name": "config", "data": {}},
        {"sequence": 2, "session_id": "a", "turn_id": "target", "name": "turn", "data": {}},
        {"sequence": 3, "session_id": "b", "turn_id": None, "name": "config", "data": {}},
        {"sequence": 4, "session_id": "b", "turn_id": "other", "name": "turn", "data": {}},
        {"sequence": 5, "session_id": None, "turn_id": None, "name": "config", "data": {}},
        {"sequence": 6, "session_id": None, "turn_id": "target", "name": "turn", "data": {}},
    ]

    class Bundle:
        def records(self):
            return iter(records)

        def filter_by_turn(self, turn):
            return [record for record in records if record["turn_id"] == turn]

        def filter_by_stage(self, _stage):
            return []

        def lookup_by_sequence(self, sequence):
            return next((record for record in records if record["sequence"] == sequence), None)

    matches = investigator.query_records(Bundle(), turn="target", include_session_context=True)
    assert [record["sequence"] for record in matches] == [1, 2, 6]


def test_cli_requires_turn_and_reports_context_coverage() -> None:
    invalid = script_runner.run(
        [sys.executable, str(INVESTIGATE), str(BUNDLE), "--include-session-context"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert invalid.returncode == 2
    assert "--include-session-context requires --turn" in invalid.stderr

    completed = script_runner.run(
        [
            sys.executable,
            str(INVESTIGATE),
            str(BUNDLE),
            "--turn",
            "ch11-bug02-turn-1",
            "--name",
            "ws_reconnect_success",
            "--include-session-context",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    assert "matched: 1 of 60 records" in completed.stdout
    assert "session context: 1 records without a turn id, same session" in completed.stdout
    assert "cartesia_tts" in completed.stdout
