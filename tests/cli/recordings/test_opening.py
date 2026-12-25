"""Every command that reads a recording opens it, or says why it cannot."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import zipfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from easycat.bundles.bundle import FORMAT_VERSION
from easycat.cli._app import app
from easycat.cli.recordings._recording import artifact_root
from tests.cli.recordings._bundles import event, write_bundle, write_journal, write_raw_bundle

_READERS = {
    "show": [],
    "latency": [],
    "diff": ["PATH"],
    "grep": ["--query", "x"],
    "replay": [],
    "export": [],
    "promote": ["t1", "--out", "turn.zip"],
    "debug": ["--no-open-browser"],
}


@pytest.mark.parametrize("command", _READERS)
def test_a_path_that_does_not_exist(command: str, cli: CliRunner, tmp_path: Path) -> None:
    missing = str(tmp_path / "gone.zip")
    more = [missing if arg == "PATH" else arg for arg in _READERS[command]]

    result = cli.invoke(app, [command, missing, *more])

    assert result.exit_code == 5
    assert f"No such recording: {missing}" in result.stderr
    assert "easycat list" in result.stderr


def _not_a_zip(path: Path) -> None:
    path.write_text("not a zip archive")


def _damaged_member(path: Path) -> None:
    write_raw_bundle(path, None)
    with zipfile.ZipFile(path, "a", zipfile.ZIP_STORED) as bundle:
        bundle.writestr("journal.ndjson", json.dumps(event(1, "turn_started")))
    path.write_bytes(path.read_bytes().replace(b"turn_started", b"Xurn_started", 1))


def _huge_number(path: Path) -> None:
    with zipfile.ZipFile(path, "w") as bundle:
        bundle.writestr("manifest.json", b'{"format_version": ' + b"9" * 5_000 + b"}")
        bundle.writestr("journal.ndjson", "")


_CORRUPT = {
    "not a zip": (_not_a_zip, "corrupt or unreadable"),
    "damaged member": (_damaged_member, "corrupt or unreadable"),
    "huge number": (_huge_number, "corrupt or unreadable"),
    "no journal": (lambda path: write_raw_bundle(path, None), "corrupt or unreadable"),
    "line that is not JSON": (
        lambda path: write_raw_bundle(path, '{"sequence": 1}\nnot-json\n'),
        "line 2 is not valid JSON",
    ),
    "sequence that is not a number": (
        lambda path: write_raw_bundle(path, '{"sequence": "1", "name": "bad"}\n'),
        "sequence must be a non-negative integer",
    ),
    "audio that is missing": (
        lambda path: write_raw_bundle(path, json.dumps({"sequence": 1, "output_ref": "a" * 64})),
        "references missing artifact",
    ),
}


@pytest.mark.parametrize("damage", _CORRUPT)
def test_a_damaged_bundle(damage: str, cli: CliRunner, tmp_path: Path) -> None:
    write, reason = _CORRUPT[damage]
    path = tmp_path / "call.zip"
    write(path)

    result = cli.invoke(app, ["show", str(path), "--json"])

    problem = json.loads(result.stdout)
    assert (result.exit_code, problem["status"], problem["exit_code"]) == (5, "error", 5)
    assert reason in problem["message"]


def test_a_journal_that_is_not_a_database(cli: CliRunner, tmp_path: Path) -> None:
    path = tmp_path / "call.sqlite"
    path.write_bytes(b"not a database")

    result = cli.invoke(app, ["show", str(path)])

    assert result.exit_code == 5
    assert "corrupt or unreadable" in result.stderr


def test_a_bundle_from_a_newer_easycat(cli: CliRunner, tmp_path: Path) -> None:
    path = write_raw_bundle(tmp_path / "future.zip", "", format_version=FORMAT_VERSION + 1)

    result = cli.invoke(app, ["show", str(path)])

    assert result.exit_code == 5
    assert "upgrade easycat" in result.stderr
    assert "corrupt" not in result.stderr


@pytest.mark.parametrize("command", ["show", "tail"])
def test_a_journal_from_another_version(command: str, cli: CliRunner, tmp_path: Path) -> None:
    path = write_journal(tmp_path / "old.sqlite", [event(1, "e")])
    connection = sqlite3.connect(path)
    connection.execute("UPDATE schema_version SET version = 1")
    connection.commit()
    connection.close()

    result = cli.invoke(app, [command, str(path)])

    assert result.exit_code == 5
    assert "has journal format version 1, and this easycat reads only version" in result.stderr


def test_a_journal_that_a_session_holds_locked(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "live.sqlite"
    path.touch()

    def locked(*_: object, **__: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr("easycat.bundles.bundle.sqlite3.connect", locked)

    result = cli.invoke(app, ["show", str(path)])

    assert result.exit_code == 5
    assert "currently in use" in result.stderr
    assert "session.export_debug_bundle(...)" in result.stderr
    assert "corrupt" not in result.stderr


def test_the_journal_of_a_crashed_call_can_be_read(cli: CliRunner, tmp_path: Path) -> None:
    records = [event(1, "turn_started"), event(2, "turn_ended", at_ms=100)]
    journal = write_journal(tmp_path / "crash-dumps" / "s1.sqlite", records)
    bundle = write_bundle(tmp_path / "s1.zip", records)

    crashed, saved = (
        json.loads(cli.invoke(app, ["show", str(path), "--json"]).stdout)
        for path in (journal, bundle)
    )

    assert crashed["session_id"] == "sess"
    assert [crashed[key] for key in ("records", "turns", "duration_ms")] == [
        saved[key] for key in ("records", "turns", "duration_ms")
    ]


class TestAudioOfAJournal:
    """A session id can be used again, so a crash dump must not get another call's audio."""

    @staticmethod
    def _shared(tmp_path: Path) -> Path:
        shared = tmp_path / "artifacts" / "s1"
        shared.mkdir(parents=True)
        return shared

    def test_a_crash_dump_uses_its_own_copy(self, tmp_path: Path) -> None:
        self._shared(tmp_path)
        own = tmp_path / "crash-dumps" / "s1.artifacts"
        ref = hashlib.sha256(b"audio").hexdigest()
        (own / ref[:2]).mkdir(parents=True)
        (own / ref[:2] / f"{ref}.bin").write_bytes(b"audio")

        assert artifact_root(tmp_path / "crash-dumps" / "s1.sqlite") == own

    def test_a_crash_dump_with_an_empty_copy_has_none(self, tmp_path: Path) -> None:
        self._shared(tmp_path)
        (tmp_path / "crash-dumps" / "s1.artifacts").mkdir(parents=True)

        assert artifact_root(tmp_path / "crash-dumps" / "s1.sqlite") is None

    def test_a_crash_dump_without_a_copy_has_none(self, tmp_path: Path) -> None:
        shared = self._shared(tmp_path)

        assert artifact_root(tmp_path / "crash-dumps" / "s1.sqlite") is None
        assert artifact_root(tmp_path / "journals" / "s1.sqlite") == shared
