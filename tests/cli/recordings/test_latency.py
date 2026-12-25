"""``easycat latency`` prints how long the caller waited in each step."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from easycat.cli._app import app
from tests.cli.recordings._bundles import spoken_turn, write_bundle

_STEPS = {"vad->stt": 50, "stt->req": 50, "req->token": 100, "token->tts": 100, "vad->tts": 300}


def test_percentiles_of_every_step(cli: CliRunner, tmp_path: Path) -> None:
    records = spoken_turn("t1") + spoken_turn("t2", first=6, start_ms=1000)
    path = write_bundle(tmp_path / "call.zip", records)

    result = cli.invoke(app, ["latency", str(path), "--json"])

    assert result.exit_code == 0, result.output
    shown = json.loads(result.stdout)
    assert [turn["turn_id"] for turn in shown["turns"]] == ["t1", "t2"]
    assert shown["percentiles"] == {
        step: {"count": 2, "p50": ms, "p90": ms, "p95": ms, "p99": ms}
        for step, ms in _STEPS.items()
    }


def test_the_tables(cli: CliRunner, tmp_path: Path) -> None:
    path = write_bundle(tmp_path / "call.zip", spoken_turn())

    result = cli.invoke(app, ["latency", str(path)])

    assert result.exit_code == 0, result.output
    rows = [" ".join(line.split()) for line in result.stdout.splitlines()]
    assert "t1 50.0 50.0 100.0 100.0 300.0" in rows
    assert "vad->tts 1 300.0 300.0 300.0 300.0" in rows


def test_a_recording_without_turns(cli: CliRunner, tmp_path: Path) -> None:
    result = cli.invoke(app, ["latency", str(write_bundle(tmp_path / "call.zip", []))])

    assert result.exit_code == 0
    assert "This recording has no turns." in result.stderr
    assert result.stdout == ""
