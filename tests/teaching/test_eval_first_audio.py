"""Chapter 12 measures from the user's silence to the first sound, for every fixture."""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from easycat.debug.testing import load_bundle
from tests.teaching import _script_runner as script_runner

REPO_ROOT = Path(__file__).resolve().parents[2]
CHAPTER = REPO_ROOT / "docs" / "teaching" / "12-evals-and-latency"
WAITS = {
    "tools_01_weather": (501, 820, 340),
    "turn_01_fast": (201, 350, 230),
    "turn_02_slow_agent": (201, 2100, 250),
    "turn_03_ghost_interrupt": (201, 400, 240),
    "turn_04_real_interrupt": (501, 450, 250),
    "turn_05_medium": (501, 600, 310),
    "turn_06_missed_interrupt": (201, 520, 280),
    "turn_07_cut_off": (501, 420, 230),
}


@pytest.fixture(autouse=True)
def _chapter_siblings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.syspath_prepend(str(CHAPTER))
    yield
    sys.modules.pop("latency_budget", None)


def _load_chapter_module(filename: str) -> types.ModuleType:
    path = CHAPTER / filename
    spec = importlib.util.spec_from_file_location(f"teaching_ch12_{path.stem}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _records(name: str) -> list[dict[str, Any]]:
    return list(load_bundle(CHAPTER / "bundles" / f"{name}.bundle").records())


def test_every_fixture_splits_into_the_three_parts_of_the_wait() -> None:
    budget = _load_chapter_module("latency_budget.py")

    assert {path.stem for path in (CHAPTER / "bundles").glob("*.bundle")} == set(WAITS)
    for name, expected in WAITS.items():
        assert tuple(budget.split_the_wait(_records(name)).values()) == expected, name


def test_turn_total_latency_leaves_out_the_end_of_turn_wait() -> None:
    budget = _load_chapter_module("latency_budget.py")
    for name in WAITS:
        records = _records(name)
        recorded = [r["data"]["value"] for r in records if r["name"] == "turn_total_latency_ms"]
        _, *rest = budget.split_the_wait(records).values()
        if recorded:  # an interrupted turn never gets this metric
            assert recorded == [sum(rest) + 1], name  # 1 ms to hand the text to the agent


def test_split_the_wait_keeps_the_last_pause_and_refuses_silent_turns() -> None:
    split = _load_chapter_module("latency_budget.py").split_the_wait

    def record(ms: int, name: str) -> dict[str, Any]:
        return {"name": name, "timing": {"mono_ns": ms * 1_000_000}}

    turn = [
        record(0, "vad_stop_speaking"),
        record(900, "vad_stop_speaking"),
        record(1_400, "agent_request_started"),
        record(1_700, "agent_delta"),
        record(1_800, "agent_delta"),
        record(1_950, "tts_audio"),
        record(1_990, "tts_audio"),
        record(5_000, "vad_stop_speaking"),
    ]
    assert tuple(split(turn).values()) == (500, 300, 250)
    with pytest.raises(ValueError, match="this turn never reached tts_audio"):
        split(turn[:5])


def test_budget_names_the_slow_part_and_not_the_length_of_the_reply(capsys) -> None:
    budget = _load_chapter_module("latency_budget.py")

    budget.show(CHAPTER / "bundles" / "turn_02_slow_agent.bundle")
    output = capsys.readouterr().out
    assert "first word from the agent         2100 ms   budget   550 ms   OVER" in output
    assert "first sound from the voice         250 ms   budget   300 ms   ok" in output
    assert "the caller waited                 2551 ms   budget 1,400 ms   OVER" in output
    assert sum(budget.BUDGET_MS.values()) == 1_400


def test_tools_run_after_the_first_sound() -> None:
    names = [record["name"] for record in _records("tools_01_weather")]
    assert names.index("tts_audio") < names.index("tool_call_started")
    assert names.count("tool_call_started") == names.count("tool_call_result") == 2


def test_the_answer_comes_long_after_the_spoken_let_me_check() -> None:
    """The lesson quotes both waits: 1,661 ms to the first sound, 4,261 to the weather."""
    quiet = asked_tools = heard_until = answer = None
    for record in _records("tools_01_weather"):
        ms = record["timing"]["mono_ns"] / 1e6
        if record["name"] == "vad_stop_speaking":
            quiet = ms
        elif record["name"] == "tool_call_started":
            asked_tools = ms
        elif record["name"] == "tts_audio":
            if asked_tools is not None and answer is None:
                answer = max(heard_until, ms)
            heard_until = max(heard_until or 0.0, ms) + record["data"]["duration_ms"]
        elif record["name"] == "bot_stopped_speaking":
            assert ms == heard_until

    assert answer - quiet == 4_261
    readme = " ".join((CHAPTER / "README.md").read_text(encoding="utf-8").split())
    assert "after 1,661 ms. The weather comes after 4,261." in readme


def test_missed_interruption_leaves_no_trace_in_the_journal() -> None:
    names = [record["name"] for record in _records("turn_06_missed_interrupt")]
    assert "interruption" not in names
    assert names.count("vad_start_speaking") == 1


def test_where_is_the_wait_probe_shows_what_a_dashboard_cannot() -> None:
    completed = script_runner.run(
        [sys.executable, str(CHAPTER / "where_is_the_wait.py")],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    assert completed.stderr == ""
    assert json.loads(completed.stdout) == {
        "turn": "turn_04_real_interrupt.bundle",
        "the dashboard says": 700,
        "the caller waited": 1201,
        "parts of the wait": {
            "waiting for the user to finish": 501,
            "first word from the agent": 450,
            "first sound from the voice": 250,
        },
        "after making the agent 200 ms faster": {
            "the dashboard says": 500,
            "the caller waited": 1001,
        },
        "after making the end-of-turn wait 200 ms shorter": {
            "the dashboard says": 700,
            "the caller waited": 1001,
        },
    }
