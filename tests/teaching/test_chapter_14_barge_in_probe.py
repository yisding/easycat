"""Chapter 14's central claim: the history hook, not the bridge mode, repairs memory."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from tests.teaching import _script_runner as script_runner

ROOT = Path(__file__).resolve().parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "14-bring-your-own-agent"


def _run(name: str) -> object:
    completed = script_runner.run(
        [sys.executable, str(CHAPTER / name)],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    assert completed.stderr == ""
    return json.loads(completed.stdout)


def test_barge_in_probe_repairs_only_agents_with_the_hook() -> None:
    rows = _run("barge_in_probe.py")
    whole_reply = rows["run()"]
    streaming = rows["on_user_turn"]

    assert whole_reply["words_written"] == 21
    assert streaming["first_audio_ms"] < whole_reply["first_audio_ms"]
    for name, row in rows.items():
        assert row["caller_heard"].startswith("Monday")
        assert row["agent_remembers"].startswith(row["caller_heard"])
        repaired = row["agent_remembers"] == row["caller_heard"]
        assert repaired is name.endswith("+ apply_interruption"), name


def test_goodbye_probe_hangs_up_after_the_goodbye_was_heard() -> None:
    payload = _run("goodbye_probe.py")
    timed_steps = [step.split(" ms  ", 1) for step in payload["steps"]]
    steps = [name for _at_ms, name in timed_steps]
    at_ms = {name: int(ms) for ms, name in timed_steps}

    assert payload["session_ended_itself"] is True
    assert steps.index("tts_payload_prepared: Goodbye.") < steps.index("session_action_requested")
    assert steps.index("agent_final: Sure, ending the call. Goodbye.") < steps.index(
        "session_action_started"
    )
    assert steps.index("session_action_started") < steps.index("session_action_completed")
    # Two pieces of text at one second each, made at once and played in real time.
    assert at_ms["session_action_started"] - at_ms["bot_started_speaking"] >= 1900


def test_spoken_text_probe_shows_what_processors_do_and_miss() -> None:
    spoken = {row["model_wrote"]: row["tts_receives"] for row in _run("spoken_text_probe.py")}

    assert spoken["Welcome to **EasyCat**."] == "Welcome to ee zee cat."
    assert spoken["Call me at 555-867-5309."].startswith("Call me at 5 ... 5 ... 5 ... 8")
    # The chapter points out that a URL survives, so the prompt has to forbid it.
    assert any("https://example.com/hours" in text for text in spoken.values())
