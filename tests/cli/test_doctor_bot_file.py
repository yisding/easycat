"""``easycat doctor bot.py WHERE`` reports what ``easycat serve bot.py WHERE`` would stop at."""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from easycat.app import VoiceApp

_BOT = """
from easycat import VoiceApp
from easycat.testing import ScriptedAgent, ScriptedSTT, ScriptedTTS, ScriptedVAD

app = VoiceApp(ScriptedAgent, stt=ScriptedSTT, tts=ScriptedTTS, vad=ScriptedVAD)
hosted = app.replace(stt="deepgram", tts="cartesia")
"""


@pytest.fixture(autouse=True)
def bot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, empty_env: None) -> Iterator[list[str]]:
    """Put the bot in the working directory, and record the network probes."""
    probed: list[str] = []

    def head(url: str, **_settings: Any) -> Any:
        probed.append(url)
        return type("Response", (), {"status_code": 200})()

    (tmp_path / "checked_bot.py").write_text(_BOT, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr("httpx.head", head)
    for module in ("easycat.session._resolve", "easycat.telephony._voice_server"):
        monkeypatch.setattr(f"{module}.is_installed", lambda _name: True)
    yield probed
    sys.modules.pop("checked_bot", None)


def _doctor(cli: CliRunner, typer_app: Any, *args: str) -> tuple[int, dict[str, Any]]:
    result = cli.invoke(typer_app, ["doctor", *args, "--json"])
    return result.exit_code, json.loads(result.stdout)


def _rows(report: dict[str, Any], status: str) -> list[dict[str, Any]]:
    return [row for row in report["checks"] if row["status"] == status]


def test_doctor_approves_a_bot_that_can_run(cli: CliRunner, typer_app: Any) -> None:
    exit_code, report = _doctor(cli, typer_app, "checked_bot.py", "text")

    assert exit_code == 0
    assert report["selection"] == {"target": "checked_bot.py", "where": "text"}
    assert "agent" in {row["name"] for row in _rows(report, "ok")}


def test_doctor_reports_the_problems_of_run(cli: CliRunner, typer_app: Any) -> None:
    exit_code, report = _doctor(cli, typer_app, "checked_bot.py:hosted", "twilio")

    app: VoiceApp = sys.modules["checked_bot"].hosted
    assert exit_code == 1
    assert [row["detail"] for row in _rows(report, "fail")] == [
        str(problem) for problem in app.check("twilio").problems
    ]
    assert {row["name"] for row in _rows(report, "fail")} == {"twilio", "stt", "tts"}
    assert {row.get("field") for row in _rows(report, "fail")} >= {
        "DEEPGRAM_API_KEY",
        "CARTESIA_API_KEY",
    }


def test_doctor_probes_only_the_providers_of_the_bot(
    cli: CliRunner,
    typer_app: Any,
    monkeypatch: pytest.MonkeyPatch,
    bot: list[str],
) -> None:
    for name in ("OPENAI_API_KEY", "DEEPGRAM_API_KEY", "CARTESIA_API_KEY"):
        monkeypatch.setenv(name, "key-value")

    exit_code, report = _doctor(cli, typer_app, "checked_bot.py:hosted")

    assert exit_code == 0, report
    names = {row["name"] for row in report["checks"] if row["probe"] == "network"}
    assert names == {"reach_deepgram", "reach_cartesia"}
    assert len(bot) == 2


def test_doctor_reads_the_settings_of_a_phone_server_from_an_env_file(
    cli: CliRunner, typer_app: Any, tmp_path: Path
) -> None:
    (tmp_path / ".env").write_text(
        "TWILIO_STREAM_URL=wss://media.example.com\nTWILIO_AUTH_TOKEN=token-value\n",
        encoding="utf-8",
    )

    exit_code, report = _doctor(
        cli, typer_app, "checked_bot.py", "twilio", "--env-file", str(tmp_path / ".env")
    )

    assert exit_code == 0, report


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["missing_bot.py"], "easycat doctor bot.py"),
        (["checked_bot.py:nope"], "Try: easycat doctor checked_bot.py:app"),
        (["checked_bot.py", "--provider", "openai"], "not both"),
    ],
)
def test_doctor_says_how_to_name_a_bot(
    cli: CliRunner, typer_app: Any, args: list[str], message: str
) -> None:
    exit_code, report = _doctor(cli, typer_app, *args)

    assert exit_code == 2
    assert message in report["message"]
