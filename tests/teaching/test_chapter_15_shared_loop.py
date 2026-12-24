"""Chapter 15's central claim: one caller's blocking code silences the others."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

from typer.testing import CliRunner

from easycat.cli._app import _register_commands, app
from tests.teaching import _script_runner as script_runner

ROOT = Path(__file__).resolve().parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "15-operate-in-production"


def test_neighbour_stall_probe_blames_only_the_blocking_call() -> None:
    completed = script_runner.run(
        [sys.executable, str(CHAPTER / "neighbour_stall_probe.py")],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    rows = json.loads(completed.stdout)

    assert completed.stderr == ""
    assert set(rows) == {"await", "blocking call", "blocking call in a thread"}
    blocked = rows.pop("blocking call")
    assert blocked["caller_a_longest_gap_ms"] >= 1200
    assert blocked["loop_lag_in_caller_a_journal_ms"] >= 100
    assert all(row["caller_a_longest_gap_ms"] < 600 for row in rows.values())


def _cli_json(*args: str) -> dict:
    result = CliRunner().invoke(app, [*args, "--json"])
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def test_incident_bundles_support_the_walkthrough(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("EASYCAT_LOG_LEVEL", "error")
    path = CHAPTER / "incident.py"
    spec = importlib.util.spec_from_file_location("teaching_ch15_incident", path)
    assert spec is not None and spec.loader is not None
    incident = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, incident)
    spec.loader.exec_module(incident)
    _register_commands()

    caller_a, caller_b = (str(bundle) for bundle in incident.record(tmp_path))

    # Caller A's second turn is slow, and its own numbers point at the agent.
    turns = _cli_json("latency", caller_a)["turns"]
    waits = [turn["milestones"]["agent_request_to_first_token_ms"] for turn in turns]
    assert len(waits) == 3
    assert waits[1] >= 1400
    assert max(waits[0], waits[2]) < waits[1] / 2

    # The heartbeat says the whole process was frozen.
    lag = ("--regex", "--query", r"loop_lag_ms\D+\d{3}")
    assert _cli_json("journal", "grep", caller_a, *lag)["total"] >= 1

    # Only the other call ran a tool.
    tools = ("--query", "look_up_order")
    assert _cli_json("journal", "grep", caller_a, *tools)["total"] == 0
    phases = [
        match["data"]["phase"]
        for match in _cli_json("journal", "grep", caller_b, *tools)["matches"]
    ]
    assert phases == ["start", "result"]
