"""``easycat diff`` prints what got slower, and where words changed."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from easycat.cli._app import app
from tests.cli.recordings._bundles import event, spoken_turn, write_bundle


@pytest.fixture
def slower(tmp_path: Path) -> list[str]:
    """Two recordings of one turn. In the second one the agent takes 100 ms longer."""
    before = write_bundle(tmp_path / "before.zip", spoken_turn())
    after = write_bundle(tmp_path / "after.zip", spoken_turn(slow_agent_ms=100))
    return [str(before), str(after)]


def _diff_json(cli: CliRunner, *args: str) -> dict[str, Any]:
    result = cli.invoke(app, ["diff", *args, "--json"])
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def test_a_slower_step_has_regressed(cli: CliRunner, slower: list[str]) -> None:
    shown = _diff_json(cli, *slower)

    [turn] = shown["turns"]
    step = turn["milestones"]["agent_request_to_first_token_ms"]
    assert [shown["a"], shown["b"], turn["index"]] == [*slower, 0]
    assert (step["delta_ms"], step["regressed"]) == (pytest.approx(100), True)
    assert shown["summary"]["worst_regression"]["delta_ms"] >= 100


def test_the_table_ends_with_the_worst_regression(cli: CliRunner, slower: list[str]) -> None:
    result = cli.invoke(app, ["diff", *slower])

    assert result.exit_code == 0, result.output
    assert "req->token=+100.0" in result.stdout
    assert "Worst regression: turn 0" in result.stdout


def test_changed_words_are_noticed_and_not_printed(cli: CliRunner, tmp_path: Path) -> None:
    said = {"before": "My diagnosis is BLUE-ORCHID", "after": "Something else"}
    paths = [
        str(write_bundle(tmp_path / f"{name}.zip", [event(1, "stt_final", data={"text": text})]))
        for name, text in said.items()
    ]

    [turn] = _diff_json(cli, *paths)["turns"]
    table = cli.invoke(app, ["diff", *paths]).output

    assert turn["transcript"]["changed"] is True
    assert turn["transcript"]["user_a"] == turn["transcript"]["user_b"] == "[REDACTED_TRANSCRIPT]"
    assert "changed" in table
    assert "BLUE-ORCHID" not in table


def test_one_turn_only(cli: CliRunner, tmp_path: Path) -> None:
    records = spoken_turn("t1") + spoken_turn("t2", first=6, start_ms=1000)
    path = str(write_bundle(tmp_path / "call.zip", records))

    shown = _diff_json(cli, path, path, "--turn", "1")

    assert [turn["index"] for turn in shown["turns"]] == [1]


def test_a_turn_is_a_number(cli: CliRunner, slower: list[str]) -> None:
    result = cli.invoke(app, ["diff", *slower, "--turn", "t1"])

    assert result.exit_code == 2
    assert "--turn" in result.stderr
