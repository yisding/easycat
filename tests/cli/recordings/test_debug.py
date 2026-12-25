"""``easycat debug`` opens a recording in the browser."""

from __future__ import annotations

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
