"""``easycat doctor`` checks this computer, or the key of one provider."""

from __future__ import annotations

import json
from io import StringIO
from pathlib import Path
from typing import Any

import httpx
import pytest
from rich.console import Console
from typer.testing import CliRunner

from easycat.cli._app import app
from easycat.cli.diagnose import doctor as doctor_module
from easycat.cli.diagnose._results import CheckResult


@pytest.fixture(autouse=True)
def empty_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_keys: None) -> None:
    monkeypatch.chdir(tmp_path)


def _doctor(cli: CliRunner, *arguments: str) -> tuple[int, dict[str, dict[str, Any]]]:
    """Return the exit code, and each check by its name."""
    result = cli.invoke(app, ["doctor", *arguments, "--json"])
    return result.exit_code, {row["name"]: row for row in json.loads(result.stdout)["checks"]}


@pytest.fixture(autouse=True)
def good_computer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hide what the machine that runs the tests lacks. ``test_host_checks`` tests that."""
    for check in ("check_microphone", "check_disk_space"):
        monkeypatch.setattr(doctor_module, check, lambda: CheckResult("computer", "ok", ""))


def test_no_key_is_not_a_failure(cli: CliRunner, probed: list[str]) -> None:
    exit_code, checks = _doctor(cli)

    assert exit_code == 0
    assert (checks["env_openai"]["status"], checks["env_any"]["status"]) == ("skip", "skip")
    assert probed == []


def test_every_provider_with_a_key_gets_one_short_request(
    cli: CliRunner, probed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-1")
    monkeypatch.setenv("CARTESIA_API_KEY", "ck-1")

    exit_code, checks = _doctor(cli)

    assert exit_code == 0
    assert "env_any" not in checks
    assert {name for name in checks if name.startswith("reach_")} == {
        "reach_openai",
        "reach_cartesia",
    }
    assert checks["reach_openai"]["probe"] == "network"
    # 401 is an answer. The request has no key in it, so it cannot tell if the key works.
    assert "(HTTP 401); credential validity not checked" in checks["reach_openai"]["detail"]
    assert len(probed) == 2


def test_no_network(cli: CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_route(*_: Any, timeout: float, **__: Any) -> None:
        assert timeout <= 2
        raise httpx.ConnectError("no route")

    monkeypatch.setattr("httpx.head", no_route)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-1")

    exit_code, checks = _doctor(cli)

    assert exit_code == 1
    assert checks["reach_openai"]["code"] == "EASYCAT_E204"


@pytest.mark.parametrize("value", [None, " \t", "sk-your-key-here", "..."])
def test_one_provider_without_a_usable_key(
    value: str | None, cli: CliRunner, probed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEEPGRAM_API_KEY", "dg-1")
    if value is not None:
        monkeypatch.setenv("OPENAI_API_KEY", value)

    exit_code, checks = _doctor(cli, "--provider", "openai")

    assert exit_code == 1
    key = checks["env_openai"]
    assert (key["status"], key["code"], key["field"]) == ("fail", "EASYCAT_E203", "OPENAI_API_KEY")
    assert ".env" in key["fix"]
    assert "env_deepgram" not in checks
    assert probed == []


def test_an_example_key_fails_also_when_no_key_is_needed(
    cli: CliRunner, probed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-your-key-here")

    exit_code, checks = _doctor(cli)

    assert exit_code == 1
    assert "still the value of the example" in checks["env_openai"]["detail"]


def test_a_provider_that_shares_its_key_with_another(
    cli: CliRunner, probed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-1")

    exit_code, checks = _doctor(cli, "--provider", "openai-realtime")

    assert exit_code == 0
    assert checks["env_openai-realtime"]["field"] == "OPENAI_API_KEY"
    assert checks["reach_openai"]["requirement"] == "required"


def test_a_provider_that_does_not_exist(cli: CliRunner) -> None:
    result = cli.invoke(app, ["doctor", "--provider", "OpenAI"])

    assert result.exit_code == 2
    assert "Unknown --provider 'OpenAI'" in result.stderr
    assert "openai-realtime" in result.stderr


def test_the_report_names_the_problem_and_the_fix_but_no_key(
    cli: CliRunner, probed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEEPGRAM_API_KEY", "dg-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-your-secret")

    result = cli.invoke(app, ["doctor"])

    report = " ".join(result.stderr.split())
    assert "EasyCat doctor: this computer" in report
    assert "env_openai OPENAI_API_KEY is still the value of the example" in report
    assert "Fix:" in report
    assert "More: easycat explain E203" in report
    assert "1 failed," in report
    assert "secret" not in result.output


def test_square_brackets_are_printed_as_they_are(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = StringIO()
    console = Console(file=stream, force_terminal=False, no_color=True, width=120)
    monkeypatch.setattr(doctor_module, "stderr_console", console)
    row = CheckResult("a[red]", "fail", "/tmp/b[red]", code="EASYCAT_E207", fix="mkdir c[red]")

    doctor_module._print_report("bot[red].py", [row])

    printed = stream.getvalue()
    assert [t for t in ("bot[red].py", "a[red]", "b[red]", "c[red]") if t not in printed] == []
