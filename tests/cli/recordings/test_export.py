"""``easycat export`` writes a folder that you can share: what happened, and no words."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from easycat.cli._app import app
from easycat.journal.records import ErrorInfo
from tests.cli.recordings._bundles import event, write_bundle


@pytest.fixture
def call(tmp_path: Path) -> Path:
    return write_bundle(tmp_path / "call.zip", [event(1, "turn_started")])


def test_words_secrets_and_error_messages_stay_behind(cli: CliRunner, tmp_path: Path) -> None:
    private = {
        "transcript": "the customer said tok-secretvalue123456",
        "text": "raw caller text",
        "api_key": "sk-secretvalue123456",
    }
    error = ErrorInfo(
        type="ProviderError",
        message="Authorization: Bearer tok-secretvalue123456 failed",
        traceback='File "/home/someone/app.py", line 7, in run',
        notes="prompt: my SSN is 123-45-6789",
    )
    call = write_bundle(
        tmp_path / "call.zip",
        [
            event(1, "stt_final", data={"stage": "stt", **private}),
            event(2, "error", data={"stage": "agent"}, error=error),
        ],
    )

    result = cli.invoke(app, ["export", str(call), "--json"])

    assert result.exit_code == 0, result.output
    pack = tmp_path / "call-pack"
    files = {path.name: path.read_text() for path in pack.iterdir()}
    assert set(files) == {"README.md", "summary.json", "timeline.md", "timeline.jsonl"}
    first, second = map(json.loads, files["timeline.jsonl"].splitlines())
    assert (first["data"], first["omitted_data_fields"]) == ({"stage": "stt"}, 3)
    assert second["error"] == {"type": "ProviderError", "omitted_error_fields": 3}
    summary = json.loads(files["summary.json"])
    assert (summary["summary"]["records"], summary["redaction"]["version"]) == (2, 1)
    told = "".join(files.values()) + result.output
    for secret in ("secretvalue", "customer", "raw caller", "Authorization", "SSN", "app.py"):
        assert secret not in told


def test_audio_only_on_request(cli: CliRunner, tmp_path: Path) -> None:
    ref = hashlib.sha256(b"audio").hexdigest()
    records = [event(1, "tts_frame", output_ref=ref)]
    call = write_bundle(tmp_path / "call.zip", records, artifacts={ref: b"audio"})

    without = cli.invoke(app, ["export", str(call), "-o", str(tmp_path / "a"), "--json"])
    with_audio = cli.invoke(
        app, ["export", str(call), "-o", str(tmp_path / "b"), "--include-audio"]
    )

    assert json.loads(without.stdout)["artifacts"][0]["included"] is False
    assert not (tmp_path / "a" / "artifacts").exists()
    assert (tmp_path / "b" / "artifacts" / f"{ref}.bin").read_bytes() == b"audio"
    assert "The pack contains audio." in with_audio.stderr


def test_stdout_is_the_folder(cli: CliRunner, call: Path, tmp_path: Path) -> None:
    folder = tmp_path / "pack[red]"

    result = cli.invoke(app, ["export", str(call), "--output", str(folder)])

    assert result.exit_code == 0, result.output
    assert result.stdout == f"{folder}\n"


def test_an_existing_folder_is_replaced_only_with_force(
    cli: CliRunner, call: Path, tmp_path: Path
) -> None:
    folder = tmp_path / "pack"
    folder.mkdir()
    (folder / "old.txt").write_text("old")
    command = ["export", str(call), "--output", str(folder)]

    refused = cli.invoke(app, command)
    kept = (folder / "old.txt").exists()
    forced = cli.invoke(app, [*command, "--force"])

    assert (refused.exit_code, kept) == (101, True)
    assert "already exists" in refused.stderr
    assert forced.exit_code == 0, forced.output
    assert not (folder / "old.txt").exists()
    assert (folder / "summary.json").exists()


def test_force_does_not_delete_the_folder_you_work_in(
    cli: CliRunner, call: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    here = tmp_path / "work"
    here.mkdir()
    monkeypatch.chdir(here)

    result = cli.invoke(app, ["export", str(call), "--output", "..", "--force"])

    assert result.exit_code == 1
    assert "Refusing to export" in result.stderr
    assert call.exists()
    assert here.is_dir()
