"""``easycat doctor bot.py WHERE`` reports what ``easycat serve bot.py WHERE`` would stop at."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from easycat.app import VoiceApp
from easycat.cli._app import app

pytestmark = pytest.mark.usefixtures("bot_file", "no_keys")

_PHONE = {"TWILIO_STREAM_URL": "wss://media.example.com", "TWILIO_AUTH_TOKEN": "0123456789abcdef"}


@pytest.fixture(autouse=True)
def installed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make it look as if the packages of every place were installed."""
    for module in ("easycat.session._resolve", "easycat.telephony._voice_server"):
        monkeypatch.setattr(f"{module}.is_installed", lambda _name: True)


def _doctor(cli: CliRunner, *arguments: str) -> tuple[int, dict[str, Any]]:
    result = cli.invoke(app, ["doctor", *arguments, "--json"])
    return result.exit_code, json.loads(result.stdout)


def _rows(report: dict[str, Any], status: str) -> dict[str, dict[str, Any]]:
    return {row["name"]: row for row in report["checks"] if row["status"] == status}


def test_a_bot_that_can_run(cli: CliRunner) -> None:
    exit_code, report = _doctor(cli, "bot.py", "text")

    assert exit_code == 0
    assert (report["target"], report["where"]) == ("bot.py", "text")
    assert "agent" in _rows(report, "ok")


def test_the_problems_of_run_and_one_row_for_each_missing_key(cli: CliRunner) -> None:
    exit_code, report = _doctor(cli, "bot.py:hosted", "twilio")

    hosted: VoiceApp = sys.modules["bot"].hosted
    failed = [row for row in report["checks"] if row["status"] == "fail"]
    keys = {row["field"] for row in failed if row["code"] == "EASYCAT_E203"}
    assert exit_code == 1
    assert keys == {"DEEPGRAM_API_KEY", "CARTESIA_API_KEY"}
    others = [
        str(problem)
        for problem in hosted.check("twilio").problems
        if problem.error.context.get("var") not in keys
    ]
    assert others
    assert [row["detail"] for row in failed if row["name"] not in keys] == others


def test_only_the_providers_of_the_bot_are_asked(
    cli: CliRunner, probed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("OPENAI_API_KEY", "DEEPGRAM_API_KEY", "CARTESIA_API_KEY"):
        monkeypatch.setenv(name, "key-value")

    exit_code, report = _doctor(cli, "bot.py:hosted")

    assert exit_code == 0, report
    asked = {row["name"] for row in report["checks"] if row.get("probe") == "network"}
    assert asked == {"reach_deepgram", "reach_cartesia"}
    assert len(probed) == 2


def test_a_wrong_setting_of_the_phone_server(
    cli: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in _PHONE.items():
        monkeypatch.setenv(name, value)
    good, _ = _doctor(cli, "bot.py", "twilio")
    monkeypatch.setenv("TWILIO_DRAIN_TIMEOUT_S", "soon")
    exit_code, report = _doctor(cli, "bot.py", "twilio")

    assert (good, exit_code) == (0, 1)
    assert "TWILIO_DRAIN_TIMEOUT_S must be a number" in _rows(report, "fail")["bot"]["detail"]


def test_a_bot_that_cannot_be_imported(cli: CliRunner, bot_file: Path) -> None:
    bot_file.write_text("import a_package_that_nobody_has\n")

    exit_code, report = _doctor(cli, "bot.py")

    assert exit_code == 1
    assert "No module named 'a_package_that_nobody_has'" in _rows(report, "fail")["bot"]["detail"]


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["gone.py"], "easycat doctor bot.py"),
        (["bot.py:nope"], "Try: easycat doctor bot.py:app"),
        (["bot.py", "--provider", "openai"], "not both"),
    ],
)
def test_how_to_name_a_bot(cli: CliRunner, arguments: list[str], message: str) -> None:
    exit_code, report = _doctor(cli, *arguments)

    assert exit_code == 2
    assert message in report["message"]


class TestInAProject:
    """``easycat init`` writes ``[tool.easycat]``, so there is nothing to name."""

    @pytest.fixture(autouse=True)
    def project(self, bot_file: Path) -> None:
        bot_file.with_name("pyproject.toml").write_text(
            "[tool.easycat]\n"
            'app = "bot.py"\n'
            'where = "text"\n'
            'required_env = ["OPENAI_API_KEY", "SUPPORT_DESK_URL"]\n'
        )

    def test_the_variables_that_it_needs(
        self, cli: CliRunner, probed: list[str], bot_file: Path
    ) -> None:
        without, missing = _doctor(cli)
        bot_file.with_name(".env").write_text(
            "OPENAI_API_KEY=sk-1\nSUPPORT_DESK_URL=https://desk.example.com\n"
        )
        with_file, complete = _doctor(cli)

        assert (missing["target"], missing["where"]) == ("bot.py", "text")
        assert without == 1
        rows = _rows(missing, "fail")
        assert {name: row["code"] for name, row in rows.items()} == {
            "OPENAI_API_KEY": "EASYCAT_E203",
            "SUPPORT_DESK_URL": "EASYCAT_E210",
        }
        assert with_file == 0, complete

    def test_they_are_checked_also_when_the_bot_cannot_start(
        self, cli: CliRunner, bot_file: Path
    ) -> None:
        bot_file.write_text("import a_package_that_nobody_has\n")

        _, report = _doctor(cli)

        assert set(_rows(report, "fail")) == {"bot", "OPENAI_API_KEY", "SUPPORT_DESK_URL"}

    def test_a_provider_is_checked_alone(self, cli: CliRunner, good_computer: None) -> None:
        _, report = _doctor(cli, "--provider", "deepgram")

        assert report["target"] is None
        assert set(_rows(report, "fail")) == {"env_deepgram"}
