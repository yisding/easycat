"""Fixtures for the tests of the ``easycat`` command."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from easycat._provider_registry import credential_env_vars
from easycat.cli._app import _register_commands
from easycat.cli.diagnose._results import CheckResult

_BOT = """
from easycat import VoiceApp
from easycat.testing import ScriptedAgent, ScriptedSTT, ScriptedTTS, ScriptedVAD

app = VoiceApp(ScriptedAgent, stt=ScriptedSTT, tts=ScriptedTTS, vad=ScriptedVAD)
hosted = app.replace(stt="deepgram", tts="cartesia")
"""


@pytest.fixture
def cli() -> CliRunner:
    """Runs a command in this process, and keeps what it prints."""
    _register_commands()
    return CliRunner()


@pytest.fixture
def no_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unset every key that this computer may have."""
    for name in {*credential_env_vars().values(), "TWILIO_AUTH_TOKEN", "TWILIO_STREAM_URL"}:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def good_computer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hide what the machine that runs the tests lacks. ``test_host_checks`` tests that."""
    for check in ("check_microphone", "check_disk_space"):
        monkeypatch.setattr(
            f"easycat.cli.diagnose.doctor.{check}", lambda: CheckResult("computer", "ok", "")
        )


@pytest.fixture
def probed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Answer the requests of ``easycat doctor``, and return where they went."""
    urls: list[str] = []

    def head(url: str, **_: Any) -> Any:
        urls.append(url)
        return type("Response", (), {"status_code": 401})()

    monkeypatch.setattr("httpx.head", head)
    return urls


@pytest.fixture
def bot_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A bot that needs nothing, in the current folder. Its ``hosted`` needs two keys."""
    path = tmp_path / "bot.py"
    path.write_text(_BOT, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", list(sys.path))
    before = set(sys.modules)
    yield path
    for name in set(sys.modules) - before:
        origin = getattr(sys.modules[name], "__file__", None)
        if origin is not None and Path(origin).is_relative_to(tmp_path):
            del sys.modules[name]
