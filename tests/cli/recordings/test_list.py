"""``easycat list`` finds every recording, and says how each call ended."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from easycat.cli._app import app
from easycat.cli.recordings.list import _format_size
from easycat.journal import SqliteJournal
from easycat.journal.records import JournalRecordKind
from tests.cli.recordings._bundles import event, write_bundle, write_journal


def _listed(cli: CliRunner, folder: Path) -> dict[str, str]:
    """Return the status of each recording by its file name."""
    result = cli.invoke(app, ["list", "--path", str(folder), "--json"])
    assert result.exit_code == 0, result.output
    recordings = json.loads(result.stdout)["recordings"]
    return {Path(recording["path"]).name: recording["status"] for recording in recordings}


def _open_journal(folder: Path, session_id: str) -> SqliteJournal:
    journal = SqliteJournal(session_id, data_dir=folder)
    journal.append(kind=JournalRecordKind.EVENT, name="event", session_id=session_id)
    return journal


def test_without_recordings_it_says_how_to_make_one(cli: CliRunner, tmp_path: Path) -> None:
    folder = tmp_path / "calls[red]"

    result = cli.invoke(app, ["list", "--path", str(folder)])

    assert result.exit_code == 0
    said = result.stderr.replace("\n", "")
    assert "calls[red]" in said
    assert 'debug="full"' in said
    assert "easycat demo" in said


def test_it_looks_where_a_bot_writes(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("EASYCAT_DATA_DIR", raising=False)
    _open_journal(tmp_path / ".easycat", "s1").close()

    result = cli.invoke(app, ["list", "--json"])

    [recording] = json.loads(result.stdout)["recordings"]
    assert recording["path"].endswith(".easycat/journals/s1.sqlite")


def test_the_table_prints_each_path_whole(cli: CliRunner, tmp_path: Path) -> None:
    folder = tmp_path / ("long-folder-name" * 10) / "recordings"
    folder.mkdir(parents=True)
    bundles = [write_bundle(folder / name, [event(1, "e")]) for name in ("a.zip", "b.bundle")]

    result = cli.invoke(app, ["list", "--path", str(folder.parent)])

    assert result.exit_code == 0
    assert [str(path) in result.stdout for path in bundles] == [True, True]


def test_the_status_tells_how_the_call_ended(cli: CliRunner, tmp_path: Path) -> None:
    (tmp_path / "recordings").mkdir()
    write_bundle(tmp_path / "recordings" / "saved.zip", [event(1, "e")])
    write_journal(tmp_path / "crash-dumps" / "swept.sqlite", [event(1, "e")])
    _open_journal(tmp_path, "ended").close()
    running = _open_journal(tmp_path, "running")
    (tmp_path / "journals" / "unreadable.sqlite").write_text("not a database")
    # A session that starts moves crashed journals to crash-dumps, so this one comes last.
    write_journal(tmp_path / "journals" / "crashed.sqlite", [event(1, "e")])
    try:
        listed = _listed(cli, tmp_path)
    finally:
        running.close()

    assert listed == {
        "saved.zip": "bundle",
        "ended.sqlite": "bundle",
        "running.sqlite": "live",
        "crashed.sqlite": "crashed (uncommitted)",
        "swept.sqlite": "crash-dump",
        "unreadable.sqlite": "live",
    }


def test_a_link_to_a_deleted_file_is_not_listed(cli: CliRunner, tmp_path: Path) -> None:
    folder = tmp_path / "recordings"
    folder.mkdir()
    write_bundle(folder / "real.zip", [event(1, "e")])
    (folder / "dangling.zip").symlink_to(tmp_path / "gone.zip")

    assert list(_listed(cli, tmp_path)) == ["real.zip"]


@pytest.mark.parametrize(
    ("size_bytes", "expected"),
    [
        (0, "0B"),
        (1023, "1023B"),
        (1024, "1.0KB"),
        (1024**2, "1.0MB"),
        (3 * 1024**3, "3.0GB"),
        (2048 * 1024**3, "2048.0GB"),
    ],
)
def test_sizes_are_easy_to_read(size_bytes: int, expected: str) -> None:
    assert _format_size(size_bytes) == expected
