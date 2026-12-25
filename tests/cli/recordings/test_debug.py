"""``easycat debug`` opens a recording in the browser."""

from __future__ import annotations

import socket
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from easycat.cli._app import app
from tests.cli.recordings._bundles import event, write_bundle, write_journal


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def serve(recording: Any, **options: Any) -> None:
        calls.append({"names": [r["name"] for r in recording.records()], **options})

    monkeypatch.setattr("easycat.debugger.serve_run_bundle", serve)
    monkeypatch.setattr("easycat.cli.recordings.debug.is_installed", lambda _name: True)
    return calls


def test_a_bundle(cli: CliRunner, tmp_path: Path, served: list[dict[str, Any]]) -> None:
    path = write_bundle(tmp_path / "call.zip", [event(1, "turn_started")])

    result = cli.invoke(app, ["debug", str(path), "--no-open-browser", "--port", "0"])

    assert result.exit_code == 0, result.output
    assert served == [
        {
            "names": ["turn_started"],
            "label": "call.zip",
            "annotate_path": path,
            "host": "127.0.0.1",
            "port": 0,
            "open_browser": False,
            "allow_remote": False,
        }
    ]
    assert "can hear and read the call" in result.stderr.replace("\n", " ")


def test_a_journal_has_no_place_for_verdicts(
    cli: CliRunner, tmp_path: Path, served: list[dict[str, Any]]
) -> None:
    path = write_journal(tmp_path / "call.sqlite", [event(1, "turn_started")])

    cli.invoke(app, ["debug", str(path)])

    assert served[0]["annotate_path"] is None


def test_other_computers_only_on_request(cli: CliRunner, tmp_path: Path) -> None:
    pytest.importorskip("aiohttp")
    path = write_bundle(tmp_path / "call.zip", [event(1, "turn_started")])

    result = cli.invoke(app, ["debug", str(path), "--host", "0.0.0.0", "--no-open-browser"])

    assert result.exit_code == 2
    assert "Refusing to bind debugger to non-loopback host" in result.stderr


def test_without_the_extra(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("easycat.cli.recordings.debug.is_installed", lambda _name: False)
    path = write_bundle(tmp_path / "call.zip", [event(1, "turn_started")])

    result = cli.invoke(app, ["debug", str(path)])

    assert result.exit_code == 4
    assert "uv add 'easycat[debugger]'" in " ".join(result.stderr.replace("│", " ").split())


@pytest.mark.integration_socket
def test_a_port_that_is_in_use(cli: CliRunner, tmp_path: Path) -> None:
    pytest.importorskip("aiohttp")
    path = write_bundle(tmp_path / "call.zip", [event(1, "turn_started")])
    with socket.socket() as other_program:
        other_program.bind(("127.0.0.1", 0))
        other_program.listen()
        port = str(other_program.getsockname()[1])

        result = cli.invoke(app, ["debug", str(path), "--port", port])

    assert result.exit_code == 2, result.output
    assert port in result.stderr
    assert "--port" in result.stderr
