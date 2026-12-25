"""An error of a command is a message, or JSON, and an exit code. Never a traceback."""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest
import typer

from easycat.cli._errors import CommandError, exit_code_for, report_errors
from easycat.errors import EASYCAT_E203, EASYCAT_E404


def _command(error: BaseException) -> Callable[..., None]:
    def run(*, json_output: bool = False) -> None:
        raise error

    return report_errors("show", run)


def _exit_code(command: Callable[..., None], **options: bool) -> int:
    with pytest.raises(typer.Exit) as stopped:
        command(**options)
    return stopped.value.exit_code


def test_a_message_for_people(capsys: pytest.CaptureFixture[str]) -> None:
    problem = EASYCAT_E404(path="call.zip", detail="no such table")

    assert _exit_code(_command(problem)) == 5

    printed = capsys.readouterr()
    assert printed.out == ""
    assert problem.message in printed.err
    assert "Fix:" in printed.err
    assert "easycat explain E404" in printed.err
    assert "Traceback" not in printed.err


def test_json_for_programs(capsys: pytest.CaptureFixture[str]) -> None:
    problem = EASYCAT_E404(path="call.zip", detail="no such table")

    assert _exit_code(_command(problem), json_output=True) == 5

    assert json.loads(capsys.readouterr().out) == {
        "schema_version": 1,
        "command": "show",
        "status": "error",
        "exit_code": 5,
        "code": "EASYCAT_E404",
        "message": problem.message,
        "fix": problem.rendered_fix(),
        "context": {"path": "call.zip", "detail": "no such table"},
    }


def test_an_error_without_a_code_brings_its_own_exit_code_and_fields(
    capsys: pytest.CaptureFixture[str],
) -> None:
    problem = CommandError("No such recording: gone.zip", exit_code=5, path="gone.zip")

    assert _exit_code(_command(problem), json_output=True) == 5

    assert json.loads(capsys.readouterr().out) == {
        "schema_version": 1,
        "command": "show",
        "status": "error",
        "exit_code": 5,
        "message": "No such recording: gone.zip",
        "path": "gone.zip",
    }


@pytest.mark.parametrize(("value", "shown"), [("1", True), ("true", True), ("0", False)])
def test_easycat_debug_adds_the_traceback(
    value: str,
    shown: bool,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("EASYCAT_DEBUG", value)

    _exit_code(_command(CommandError("no")))

    assert ("Traceback" in capsys.readouterr().err) is shown


def test_ctrl_c_is_not_an_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert _exit_code(_command(KeyboardInterrupt())) == 130
    assert capsys.readouterr().err == ""


def test_exit_codes() -> None:
    assert exit_code_for(EASYCAT_E203(var="X").code) == 3
    assert exit_code_for("EASYCAT_E999") == 1
