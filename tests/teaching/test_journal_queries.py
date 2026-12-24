from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

from typer.testing import CliRunner

from easycat.bundles.issues import IssueThresholds
from easycat.cli._app import _register_commands, app
from easycat.testing.turns import load_bundle

REPO_ROOT = Path(__file__).resolve().parents[2]
CHAPTER = REPO_ROOT / "docs" / "teaching" / "11-journal"


def _load_chapter_module(filename: str) -> types.ModuleType:
    path = CHAPTER / filename
    module_name = f"teaching_ch11_{path.stem}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_checked_in_bundle_supports_real_turn_queries() -> None:
    expected_turns = {
        "bug_01_empty_final.bundle": {"ch11-bug01-turn-1", "ch11-bug01-turn-2"},
        "bug_02_tts_stutter.bundle": {"ch11-bug02-turn-1"},
        "bug_03_ghost_interruption.bundle": {
            "ch11-bug03-turn-1",
            "ch11-bug03-turn-2",
            "ch11-bug03-turn-3",
        },
    }
    for filename, expected in expected_turns.items():
        fixture = load_bundle(CHAPTER / "bundles" / filename)
        actual = {
            record["turn_id"] for record in fixture.records() if record["turn_id"] is not None
        }
        assert actual == expected

    bundle = load_bundle(CHAPTER / "bundles" / "bug_03_ghost_interruption.bundle")

    first = bundle.filter_by_turn("ch11-bug03-turn-1")
    second = bundle.filter_by_turn("ch11-bug03-turn-2")

    assert {record["turn_id"] for record in first} == {"ch11-bug03-turn-1"}
    assert {record["turn_id"] for record in second} == {"ch11-bug03-turn-2"}
    # As in a real journal, the speech that interrupts carries the interrupted turn's id.
    assert [record["name"] for record in first][-3:] == [
        "vad_start_speaking",
        "interruption",
        "assistant_interruption_notified",
    ]


def test_investigate_queries_combine_public_bundle_filters() -> None:
    chapter = _load_chapter_module("investigate.py")
    bundle = load_bundle(CHAPTER / "bundles" / "bug_03_ghost_interruption.bundle")

    records = chapter.query_records(bundle, turn="ch11-bug03-turn-2", name="stt_final")
    exact = chapter.query_records(bundle, sequence=records[0]["sequence"])

    assert [record["data"]["text"] for record in records] == ["it is ten"]
    assert exact == records

    agent = chapter.query_records(bundle, turn="ch11-bug03-turn-1", stage="agent")
    assert [record["name"] for record in agent] == ["stage_start", "agent_delta"]


def test_investigate_name_filter_accepts_wildcards() -> None:
    chapter = _load_chapter_module("investigate.py")
    bundle = load_bundle(CHAPTER / "bundles" / "bug_02_tts_stutter.bundle")

    assert [r["name"] for r in chapter.query_records(bundle, name="ws_*")] == [
        "ws_reconnect_attempt",
        "ws_reconnect_attempt",
        "ws_reconnect_attempt",
        "ws_reconnect_success",
    ]


def test_generator_rebuilds_the_checked_in_recordings(tmp_path: Path) -> None:
    generator = _load_chapter_module("generate_bundles.py")

    generator.main(["--output-root", str(tmp_path)])

    for path in sorted((CHAPTER / "bundles").glob("*.bundle")):
        rebuilt = load_bundle(tmp_path / "bundles" / path.name)
        assert list(rebuilt.records()) == list(load_bundle(path).records()), path.name


def test_easycat_tools_read_the_recordings() -> None:
    """The lesson sends readers from investigate.py to the real CLI, on the same files."""
    _register_commands()
    found = {}
    for path in sorted((CHAPTER / "bundles").glob("*.bundle")):
        result = CliRunner().invoke(app, ["bundles", "show", str(path), "--json"])
        assert result.exit_code == 0, result.output
        summary = json.loads(result.stdout)
        assert summary["turns"][0]["milestones"]["vad_endpoint_to_stt_final_ms"] == 180.0
        found[path.stem] = [issue["code"] for issue in summary["issues"]["issues"]]

    assert found == {
        "bug_01_empty_final": ["empty_stt_final"],
        "bug_02_tts_stutter": [],
        "bug_03_ghost_interruption": [],
    }


def test_second_recording_goes_silent_for_less_than_the_dead_air_limit() -> None:
    """The solutions give this as the reason why ``easycat inspect`` stays quiet."""
    bundle = load_bundle(CHAPTER / "bundles" / "bug_02_tts_stutter.bundle")
    heard_until, silences = None, []
    for record in bundle.records():
        if record["name"] != "tts_audio":
            continue
        made_at = record["timing"]["mono_ns"] / 1e6
        if heard_until is not None:
            silences.append(max(0.0, made_at - heard_until))
        heard_until = max(heard_until or 0.0, made_at) + record["data"]["duration_ms"]

    assert max(silences) == 2_700
    assert IssueThresholds().dead_air_ms == 3_000
    (stopped,) = (r for r in bundle.records() if r["name"] == "bot_stopped_speaking")
    assert stopped["timing"]["mono_ns"] / 1e6 == heard_until


def test_recordings_hold_the_evidence_the_solutions_name() -> None:
    def data(filename: str, name: str) -> list[dict]:
        bundle = load_bundle(CHAPTER / "bundles" / filename)
        return [record["data"] for record in bundle.records() if record["name"] == name]

    committed = data("bug_01_empty_final.bundle", "stt_segment_commit_requested")
    assert [record["pending_commit_bytes"] for record in committed] == [0, (450 + 1100) * 32]

    said = data("bug_03_ghost_interruption.bundle", "tts_payload_prepared")
    heard = data("bug_03_ghost_interruption.bundle", "stt_final")
    assert said[0]["prepared_text"].lower().startswith(heard[1]["text"])
    assert said[1]["prepared_text"].lower().replace(",", "").startswith(heard[2]["text"])
    told = data("bug_03_ghost_interruption.bundle", "assistant_interruption_notified")
    assert [record["text_spoken"] for record in told] == ["It is ", "Yes, ten "]
    (providers,) = data("bug_03_ghost_interruption.bundle", "provider_versions")
    assert providers["echo_canceller"]["provider"] == "passthrough"


def test_query_lesson_uses_real_public_surfaces() -> None:
    readme = (CHAPTER / "README.md").read_text(encoding="utf-8")
    exercises = (CHAPTER / "EXERCISES.md").read_text(encoding="utf-8")

    assert "bundle.view" not in exercises
    assert "read-only and lazy" not in exercises
    assert "bytes_sent" not in exercises
    assert "a RunBundle; records are dictionaries" in readme
    assert "a JournalView; records are objects" in readme
