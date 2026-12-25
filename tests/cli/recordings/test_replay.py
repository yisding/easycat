"""``easycat replay`` reads the records of a call back in order."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from easycat.cli._app import app
from tests.cli.recordings._bundles import event, write_bundle


@pytest.fixture
def call(tmp_path: Path) -> Path:
    """Two turns, one after the other."""
    stages = [("t1", "stt"), ("t1", "agent"), ("t2", "stt"), ("t2", "agent[red]")]
    return write_bundle(
        tmp_path / "call.zip",
        [
            event(sequence, "stage_start", turn_id=turn_id, data={"stage": stage})
            for sequence, (turn_id, stage) in enumerate(stages, start=1)
        ],
    )


def _replay(cli: CliRunner, call: Path, *options: str) -> dict[str, Any]:
    result = cli.invoke(app, ["replay", str(call), *options, "--json"])
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def test_the_whole_call(cli: CliRunner, call: Path) -> None:
    replayed = _replay(cli, call)
    table = cli.invoke(app, ["replay", str(call)]).stdout

    assert (replayed["frames"], replayed["stages"]) == (4, ["agent", "agent[red]", "stt"])
    assert "agent, agent[red], stt" in table


@pytest.mark.parametrize(
    ("options", "frames"),
    [(["--from-sequence", "2"], 3), (["--to-sequence", "3"], 3), (["--stage", "stt"], 2)],
)
def test_a_part_of_it(options: list[str], frames: int, cli: CliRunner, call: Path) -> None:
    assert _replay(cli, call, *options)["frames"] == frames


@pytest.mark.parametrize("more", [[], ["--from-sequence", "99"]])
def test_a_turn_sets_both_ends(more: list[str], cli: CliRunner, call: Path) -> None:
    replayed = _replay(cli, call, "--turn", "t2", *more)

    assert (replayed["from_sequence"], replayed["to_sequence"]) == (3, 4)


@pytest.mark.parametrize(("turn", "exit_code"), [("missing", 5), ("", 2)])
def test_a_turn_that_is_not_there(turn: str, exit_code: int, cli: CliRunner, call: Path) -> None:
    assert cli.invoke(app, ["replay", str(call), "--turn", turn]).exit_code == exit_code


def test_a_call_that_used_a_tool(cli: CliRunner, tmp_path: Path) -> None:
    data = {"phase": "tool_call", "tool_name": "get_weather", "call_id": "c1"}
    record = {**event(1, "tool_call_started", data=data), "kind": "framework_transition"}

    assert _replay(cli, write_bundle(tmp_path / "call.zip", [record]))["frames"] == 1
