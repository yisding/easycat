"""``easycat explain json-schema`` tells the truth about what ``--json`` prints."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.main import get_command
from typer.testing import CliRunner

from easycat.cli._app import app
from easycat.cli.diagnose._topics import JSON_FIELDS, TOPICS
from tests.cli.recordings._bundles import spoken_turn, write_bundle

ENVELOPE = {"schema_version", "command", "status"}

# How to run each command of the topic. CALL stands for a recording.
_ARGUMENTS = {
    "init NAME": ["bot", "--template", "text-chat", "--no-git"],
    "init --list-templates": ["--list-templates"],
    "doctor": [],
    "explain": [],
    "explain CODE": ["E101"],
    "explain TOPIC": ["exit-codes"],
    "list": [],
    "show PATH": ["CALL"],
    "latency PATH": ["CALL"],
    "diff BEFORE AFTER": ["CALL", "CALL"],
    "grep PATH --query TEXT": ["CALL", "--query", "stt_final"],
    "replay PATH": ["CALL"],
    "export PATH": ["CALL"],
    "promote PATH TURN_ID --out FILE": ["CALL", "t1", "--out", "turn.zip"],
}


@pytest.fixture
def call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-0123456789")
    return str(write_bundle(tmp_path / "call.zip", spoken_turn()))


@pytest.mark.parametrize("usage", JSON_FIELDS)
def test_each_command_prints_the_documented_fields(usage: str, call: str, cli: CliRunner) -> None:
    command = usage.split()[0]
    arguments = [call if argument == "CALL" else argument for argument in _ARGUMENTS[usage]]

    result = cli.invoke(app, [command, *arguments, "--json"])

    printed = json.loads(result.stdout)
    assert (printed["schema_version"], printed["command"]) == (1, command)
    assert printed["status"] == ("ok" if result.exit_code == 0 else "error")
    assert set(printed) - ENVELOPE == set(JSON_FIELDS[usage])


def test_every_command_with_json_output_is_documented(cli: CliRunner) -> None:
    commands: dict[str, Any] = get_command(app).commands
    with_json = {
        name
        for name, command in commands.items()
        if any("--json" in option.opts for option in command.params)
    }

    assert with_json - {"tail"} == {usage.split()[0] for usage in JSON_FIELDS}
    body = TOPICS["json-schema"].body
    assert [name for name in set(commands) - with_json if f"`{name}`" not in body] == []
    assert "easycat tail --json" in body


@pytest.mark.parametrize(
    ("arguments", "exit_code", "expected"),
    [
        (["explain", "E999"], 2, {"code", "fix", "context"}),
        (["init"], 2, set()),
        (["init", "bot", "--config", "not json"], 4, {"code", "fix", "context"}),
        (["show", "gone.zip"], 5, {"path"}),
        (["replay", "CALL", "--turn", "t9"], 5, {"path"}),
        (["promote", "CALL", "t9", "--out", "turn.zip"], 5, {"path"}),
        (["doctor", "gone.py"], 2, set()),
    ],
    ids=lambda value: value[0] if isinstance(value, list) else "",
)
def test_an_error_is_json_too(
    arguments: list[str], exit_code: int, expected: set[str], call: str, cli: CliRunner
) -> None:
    arguments = [call if argument == "CALL" else argument for argument in arguments]

    result = cli.invoke(app, [*arguments, "--json"])

    printed = json.loads(result.stdout)
    assert result.exit_code == exit_code
    assert (printed["command"], printed["status"]) == (arguments[0], "error")
    assert printed["exit_code"] == exit_code
    assert set(printed) - ENVELOPE == {"message", "exit_code", *expected}
    assert result.stderr == ""
