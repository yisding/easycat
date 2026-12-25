"""``easycat show`` prints what was said, how long each step took, and what went wrong."""

from __future__ import annotations

import hashlib
import json
from array import array
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from easycat.bundles.annotations import Annotation, save_annotation
from easycat.cli._app import app
from easycat.journal.records import ErrorInfo
from tests.cli.recordings._bundles import event, spoken_turn, write_bundle


def _show(cli: CliRunner, path: Path, *options: str) -> str:
    result = cli.invoke(app, ["show", str(path), *options])
    assert result.exit_code == 0, result.output
    return result.stdout


def _show_json(cli: CliRunner, path: Path) -> dict[str, Any]:
    return json.loads(_show(cli, path, "--json"))


def test_the_conversation(cli: CliRunner, tmp_path: Path) -> None:
    path = write_bundle(
        tmp_path / "call.zip",
        [
            event(1, "stt_final", data={"text": "What is the weather [today]?"}),
            event(2, "agent_final", data={"text": "It is sunny."}),
        ],
    )

    shown = _show(cli, path)

    assert "What is the weather [today]?" in shown
    assert "It is sunny." in shown
    assert _show_json(cli, path)["conversation"] == [
        {"turn_id": "t1", "user": "What is the weather [today]?", "agent": "It is sunny."}
    ]


def test_the_facts(cli: CliRunner, tmp_path: Path) -> None:
    path = write_bundle(
        tmp_path / "call.zip",
        [
            event(1, "turn_started"),
            event(2, "tool_call_started", at_ms=200, data={"tool_name": "calc"}),
            event(3, "error", at_ms=300, error=ErrorInfo(type="BoomError", message="kaboom")),
            event(4, "turn_ended", at_ms=400),
        ],
        provider_versions={"stt": {"provider": "openai", "model": "whisper"}},
        journal_dropped_records=17,
    )

    facts = _show_json(cli, path)
    table = " ".join(_show(cli, path).split())

    assert (facts["session_id"], facts["turn_count"], facts["records"]) == ("sess", 1, 4)
    assert facts["duration_ms"] == pytest.approx(400)
    assert (facts["tool_calls"], facts["errors"]) == (1, 1)
    assert (facts["error_type"], facts["failing_turn_id"]) == ("BoomError", "t1")
    assert facts["journal_dropped_records"] == 17
    assert "session sess duration 0.4 s turns 1 tool calls 1 errors 1" in table
    assert "first error BoomError in turn t1 lost records 17" in table
    assert "providers stt: openai whisper" in table


def test_a_good_call_has_no_rows_about_problems(cli: CliRunner, tmp_path: Path) -> None:
    path = write_bundle(tmp_path / "call.zip", spoken_turn())

    facts = _show_json(cli, path)
    shown = _show(cli, path)

    assert (facts["error_type"], facts["failing_turn_id"]) == (None, None)
    assert "EasyCat found no problems in this call." in shown
    for row in ("first error", "in turn", "lost records", "reviewed", "Likely problems"):
        assert row not in shown


def test_problems_are_counted_and_listed_on_request(cli: CliRunner, tmp_path: Path) -> None:
    path = write_bundle(
        tmp_path / "call.zip",
        [
            event(1, "error", error=ErrorInfo(type="BoomError", message="kaboom")),
            event(2, "turn_ended", at_ms=100),
        ],
    )

    issues = _show_json(cli, path)["issues"]
    shown = _show(cli, path)
    listed = _show(cli, path, "--issues")

    assert issues["summary"]["error"] == 1
    assert "record_error" in {issue["code"] for issue in issues["issues"]}
    assert "Likely problems: 1 error" in shown
    assert f"easycat show {path} --issues" in shown
    assert "record_error" not in shown
    assert "record_error" in listed


def test_it_listens_to_the_audio(cli: CliRunner, tmp_path: Path) -> None:
    clipped = array("h", [32767] * 256).tobytes()
    ref = hashlib.sha256(clipped).hexdigest()
    frame = {"stage": "tts", "audio_bytes": len(clipped), "sample_width": 2}
    path = write_bundle(
        tmp_path / "call.zip",
        [event(1, "turn_started"), event(2, "tts_frame", at_ms=10, data=frame, output_ref=ref)],
        artifacts={ref: clipped},
    )

    assert "clipping_bot" in _show(cli, path, "--issues")


def test_the_time_of_each_step(cli: CliRunner, tmp_path: Path) -> None:
    path = write_bundle(
        tmp_path / "call.zip",
        [
            event(1, "turn_started"),
            event(2, "vad_stop_speaking"),
            event(3, "stage_start", at_ms=50, data={"stage": "stt"}),
            event(4, "stt_final", at_ms=100, data={"text": "hi"}),
            event(5, "stage_complete", at_ms=100, data={"stage": "stt"}),
            event(6, "agent_request_started", at_ms=180),
            event(7, "agent_delta", at_ms=300, data={"text": "he"}),
            event(8, "agent_final", at_ms=400, data={"text": "hey"}),
            event(9, "tts_frame", at_ms=500, data={"stage": "tts", "audio_bytes": 320}),
            event(10, "turn_ended", at_ms=600),
        ],
    )

    [turn] = _show_json(cli, path)["turns"]
    rows = [" ".join(line.split()) for line in _show(cli, path).splitlines()]

    assert (turn["turn_id"], turn["wall_ms"], turn["interruption_count"]) == ("t1", 600, 0)
    assert turn["milestones"] == {
        "vad_endpoint_to_stt_final_ms": 100,
        "stt_final_to_agent_request_ms": 80,
        "agent_request_to_first_token_ms": 120,
        "agent_first_token_to_tts_first_byte_ms": 200,
        "vad_endpoint_to_tts_first_byte_ms": 500,
        "user_speech_start_to_bot_stopped_ms": None,
    }
    spans = {span["stage"]: (span["offset_ms"], span["duration_ms"]) for span in turn["spans"]}
    assert spans["stt"] == (50, 50)
    assert "tts" in spans
    assert "t1 600.0 100.0 80.0 120.0 200.0 500.0 - 0" in rows


def test_a_caller_who_interrupts(cli: CliRunner, tmp_path: Path) -> None:
    path = write_bundle(
        tmp_path / "call.zip",
        [
            event(1, "turn_started"),
            event(2, "bot_started_speaking"),
            event(3, "vad_start_speaking", at_ms=100),
            event(4, "interruption", at_ms=150),
            event(5, "bot_stopped_speaking", at_ms=400),
            event(6, "turn_ended", at_ms=500),
        ],
    )

    [turn] = _show_json(cli, path)["turns"]

    assert turn["milestones"]["user_speech_start_to_bot_stopped_ms"] == 300
    assert turn["interruption_count"] == 1


def test_a_turn_id_that_is_not_text_is_left_out(cli: CliRunner, tmp_path: Path) -> None:
    odd = [
        {**event(1, "stage_start", data={"stage": "stt"}), "turn_id": ["x"]},
        {**event(2, "stt_final", at_ms=100, data={"text": "ignored"}), "turn_id": {"id": "x"}},
    ]
    good = [
        event(3, "stage_start", at_ms=200, data={"stage": "agent"}),
        event(4, "stage_complete", at_ms=300, data={"stage": "agent"}),
    ]
    path = write_bundle(tmp_path / "call.zip", odd + good)

    shown = _show_json(cli, path)

    assert shown["turn_count"] == 1
    assert [turn["turn_id"] for turn in shown["turns"]] == ["t1"]


def test_what_a_reviewer_decided(cli: CliRunner, tmp_path: Path) -> None:
    path = write_bundle(
        tmp_path / "call.zip", [event(1, "turn_started"), event(2, "turn_started", turn_id="t2")]
    )
    nothing_yet = _show_json(cli, path)["annotations"]
    save_annotation(path, Annotation(turn_id="t1", passed=True, score=5))
    save_annotation(path, Annotation(turn_id="t2", passed=False, failure_type="tts_cutoff"))

    assert nothing_yet == {"annotated": 0, "passed": 0, "failed": 0, "failure_types": {}}
    assert _show_json(cli, path)["annotations"] == {
        "annotated": 2,
        "passed": 1,
        "failed": 1,
        "failure_types": {"tts_cutoff": 1},
    }
    assert "1 pass / 1 fail of 2 annotated (tts_cutoff=1)" in _show(cli, path)


def test_square_brackets_are_printed_as_they_are(cli: CliRunner, tmp_path: Path) -> None:
    path = write_bundle(
        tmp_path / "call[red].zip",
        [{**event(1, "turn_started"), "session_id": "sess[red]"}],
        provider_versions={"stt[red]": "provider[red]"},
    )

    result = cli.invoke(app, ["show", str(path)])

    assert "call[red].zip" in result.stderr.replace("\n", "")
    assert "sess[red]" in result.stdout
    assert "stt[red]: provider[red]" in result.stdout
