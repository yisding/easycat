"""``easycat demo`` runs one scripted turn, and leaves a recording to look at."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

from easycat.cli._app import app


def test_a_whole_turn_without_a_key(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("EASYCAT_DATA_DIR", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    result = cli.invoke(app, ["demo"])

    assert result.exit_code == 0, result.output
    assert "you (scripted): Hello, EasyCat!" in result.stdout
    assert "bot: You said: Hello, EasyCat!" in result.stdout
    [command] = re.findall(r"easycat (show \S+\.zip)", result.stdout)
    recording = Path(command.removeprefix("show "))
    assert recording.parent == Path(".easycat/recordings")
    shown = json.loads(cli.invoke(app, ["show", str(recording), "--json"]).stdout)
    assert shown["conversation"][0]["user"] == "Hello, EasyCat!"
    assert shown["turns"][0]["milestones"]["vad_endpoint_to_tts_first_byte_ms"] is not None


def test_easycat_list_finds_the_recording(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EASYCAT_DATA_DIR", str(tmp_path / "data"))

    demo = cli.invoke(app, ["demo"])
    found = json.loads(cli.invoke(app, ["list", "--json"]).stdout)["recordings"]

    assert demo.exit_code == 0, demo.output
    assert [Path(recording["path"]).parent for recording in found] == [
        tmp_path / "data" / "recordings"
    ]
