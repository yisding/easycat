"""``easycat grep`` finds records, and hides what was said in them."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from easycat.cli._app import app
from easycat.journal.records import ErrorInfo
from tests.cli.recordings._bundles import event, write_bundle


@pytest.fixture
def call(tmp_path: Path) -> Path:
    return write_bundle(
        tmp_path / "call.zip",
        [
            event(1, "stt_final", data={"text": "please call 555-123-4567 now"}),
            event(2, "agent_final", turn_id="t2", data={"text": "fine"}),
            event(
                3,
                "tool_call_failed",
                turn_id="t2",
                data={"tool_name": "look_up"},
                error=ErrorInfo(type="ToolTimeoutError", message="timed out"),
            ),
        ],
    )


def _grep(cli: CliRunner, call: Path, *options: str) -> dict[str, Any]:
    result = cli.invoke(app, ["grep", str(call), *options, "--json"])
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def _sequences(found: dict[str, Any]) -> list[int]:
    return [match["sequence"] for match in found["matches"]]


def test_words_are_searched_and_not_printed(cli: CliRunner, call: Path) -> None:
    found = _grep(cli, call, "--query", "call")

    [match, _] = found["matches"]  # The other one is the record named tool_call_failed.
    assert (match["sequence"], match["match_fields"]) == (1, ["data"])
    assert match["data"] == {"text": "[REDACTED_TRANSCRIPT]"}
    assert (found["total"], found["scan_truncated"]) == (2, False)


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        (["--query", "timeout|fine", "--regex"], [2, 3]),
        (["--query", "timeout|fine"], []),
        (["--query", ".", "--regex", "--errors"], [3]),
        (["--query", ".", "--regex", "--turn", "t2"], [2, 3]),
        (["--query", ".", "--regex", "--limit", "1"], [1]),
    ],
    ids=["regex", "plain text", "errors", "turn", "limit"],
)
def test_options(options: list[str], expected: list[int], cli: CliRunner, call: Path) -> None:
    assert _sequences(_grep(cli, call, *options)) == expected


def test_the_table(cli: CliRunner, call: Path) -> None:
    result = cli.invoke(app, ["grep", str(call), "-q", ".", "--regex", "--limit", "2"])
    errors = cli.invoke(app, ["grep", str(call), "-q", "look_up"])

    assert "1 t1 stt_final" in " ".join(result.stdout.split())
    assert "2 of 3 matches. Raise --limit to see more." in result.stderr
    assert "tool_name=look_up; error_type=ToolTimeoutError" in errors.stdout


def test_an_invalid_regular_expression(cli: CliRunner, call: Path) -> None:
    result = cli.invoke(app, ["grep", str(call), "--query", "[", "--regex", "--json"])

    assert result.exit_code == 2
    assert "invalid regex" in json.loads(result.stdout)["message"]
