"""Opening the journal of a session that crashed: its records go to ``crash-dumps/``.

This is about the same session id. ``test_crash_sweep.py`` covers the journals that other
sessions left behind.
"""

from __future__ import annotations

import signal
import sqlite3
import subprocess
import sys
import textwrap
from collections.abc import Callable
from pathlib import Path
from unittest import mock

import pytest

from easycat.journal import SqliteJournal
from easycat.journal.artifacts import FilesystemArtifactStore
from easycat.journal.crash_sweep import crash_dump_artifact_root, is_journal_live
from easycat.journal.records import JournalRecord, JournalRecordKind, RecoveredSessionMarker

from ._helpers import add, add_unwritable, committed_names, crash, file_mode, state_of

OpenJournal = Callable[..., SqliteJournal]
OpenStore = Callable[..., FilesystemArtifactStore]


def _crash_after(open_journal: OpenJournal, *names: str) -> None:
    journal = open_journal()
    for name in names:
        add(journal, name)
    journal.flush()
    crash(journal)


def _recovery_markers(journal: SqliteJournal) -> list[JournalRecord]:
    return [r for r in journal.read(start=0) if r.kind == JournalRecordKind.RECOVERY]


def test_a_crash_is_reported_and_the_new_session_starts_at_one(
    open_journal: OpenJournal, tmp_path: Path
) -> None:
    _crash_after(open_journal, "ev1", "ev2")

    journal = open_journal()

    (marker,) = journal.read(start=0)
    assert isinstance(marker, RecoveredSessionMarker)
    assert (marker.sequence, marker.name) == (0, "recovered_session")
    assert marker.recovered_record_count == 2
    assert marker.original_session_id == "sess"
    assert add(journal, "fresh") == 1
    assert committed_names(tmp_path / "crash-dumps" / "sess.sqlite") == ["ev1", "ev2"]


def test_a_clean_close_needs_no_recovery(open_journal: OpenJournal, tmp_path: Path) -> None:
    first = open_journal()
    add(first)
    first.close()

    assert _recovery_markers(open_journal()) == []
    assert not (tmp_path / "crash-dumps").exists()


def test_only_the_owner_can_read_a_crash_dump(
    permissive_umask: None, open_journal: OpenJournal, tmp_path: Path
) -> None:
    _crash_after(open_journal, "ev")
    open_journal()

    dumps = tmp_path / "crash-dumps"
    assert file_mode(dumps) == 0o700
    for path in dumps.glob("sess.sqlite*"):
        assert file_mode(path) == 0o600


# --- The artifacts of a session id that is used again ---


def test_every_crash_dump_has_the_artifacts_of_its_own_session(
    open_journal: OpenJournal, open_store: OpenStore, tmp_path: Path
) -> None:
    store = open_store()
    refs = []
    for number in range(2):
        journal = open_journal()
        refs.append(store.put(f"audio of crash {number}".encode()))
        add(journal, input_ref=refs[number])
        journal.flush()
        crash(journal)
    open_journal()

    first, second = refs
    first_dump = crash_dump_artifact_root(tmp_path / "crash-dumps" / "sess.sqlite")
    second_dump = crash_dump_artifact_root(tmp_path / "crash-dumps" / "sess-1.sqlite")
    assert (first_dump / first[:2] / f"{first}.bin").read_bytes() == b"audio of crash 0"
    assert not (first_dump / second[:2] / f"{second}.bin").exists()
    assert (second_dump / second[:2] / f"{second}.bin").read_bytes() == b"audio of crash 1"


def test_the_artifacts_of_a_clean_session_go_when_its_id_is_used_again(
    open_journal: OpenJournal, open_store: OpenStore
) -> None:
    first, store = open_journal(), open_store(max_bytes=32)
    old_ref = store.put(b"prior-session-artifact")
    add(first, "turn_ended", input_ref=old_ref)
    first.close()
    store.close()
    assert open_store().has(old_ref)

    assert open_journal().read() == []

    reopened = open_store(max_bytes=32)
    assert reopened.has(old_ref) is False
    assert reopened.put(b"new-session-artifact")


# --- A dump that cannot be made ---


@pytest.mark.parametrize(
    ("broken", "error"),
    [
        pytest.param("crash_sweep.copy_private_file", OSError("disk full"), id="full disk"),
        pytest.param(
            "sqlite._copy_journal_to_crash_dump",
            sqlite3.DatabaseError("database disk image is malformed"),
            id="malformed log",
        ),
    ],
)
def test_a_session_starts_fresh_although_the_dump_failed(
    open_journal: OpenJournal, broken: str, error: Exception
) -> None:
    _crash_after(open_journal, "ev1", "ev2")

    with mock.patch(f"easycat.journal.{broken}", side_effect=error):
        journal = open_journal()

    assert journal.read(start=0) == []  # And no marker, which would point to a dump.
    assert add(journal, "fresh") == 1
    assert journal.degraded is False


# --- Records after ``finalize``, before ``close`` ---


def test_a_record_after_finalize_makes_the_file_open_again(
    open_journal: OpenJournal, tmp_path: Path
) -> None:
    journal = open_journal()
    add(journal, "before_finalize")
    journal.finalize()
    assert state_of(journal.db_path, "clean_close") == "1"

    add(journal, "after_finalize")
    journal.flush()

    assert state_of(journal.db_path, "clean_close") is None
    assert is_journal_live(journal.db_path) is True
    crash(journal)
    assert len(_recovery_markers(open_journal())) == 1
    dump = tmp_path / "crash-dumps" / "sess.sqlite"
    assert committed_names(dump) == ["before_finalize", "after_finalize"]


@pytest.mark.parametrize("fails", [False, True], ids=["not committed", "failed"])
def test_a_record_after_finalize_that_is_lost_leaves_the_file_clean(
    open_journal: OpenJournal, tmp_path: Path, fails: bool
) -> None:
    journal = open_journal()
    add(journal, "before_finalize")
    journal.finalize()

    if fails:
        add_unwritable(journal)
        journal.flush()
    else:
        add(journal, "after_finalize")
    crash(journal)

    assert state_of(journal.db_path, "clean_close") == "1"
    assert committed_names(journal.db_path) == ["before_finalize"]
    assert _recovery_markers(open_journal()) == []
    assert not (tmp_path / "crash-dumps").exists()


# --- A process that is killed ---

needs_sigkill = pytest.mark.skipif(sys.platform == "win32", reason="Windows has no SIGKILL")


def _run_until_killed(script: str) -> str:
    """Run *script*, kill it when it has printed one line, and return that line."""
    code = textwrap.dedent(script) + "\nimport signal; signal.pause()\n"
    process = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        assert process.stdout is not None
        return process.stdout.readline().strip()
    finally:
        process.send_signal(signal.SIGKILL)
        process.communicate(timeout=5)


@needs_sigkill
def test_a_killed_session_loses_at_most_the_last_batch(
    open_journal: OpenJournal, tmp_path: Path
) -> None:
    said = _run_until_killed(f"""
        import time
        from easycat.journal import SqliteJournal
        from easycat.journal.records import JournalRecordKind

        journal = SqliteJournal("sess", data_dir={str(tmp_path)!r})
        for i in range(50):
            journal.append(kind=JournalRecordKind.EVENT, name=f"event_{{i}}", session_id="sess")
        time.sleep(0.2)  # A batch is committed after 100 ms at the latest.
        print("ready", flush=True)
    """)
    assert said == "ready"

    (marker,) = _recovery_markers(open_journal())

    assert marker.data["recovered_record_count"] == 50
    assert len(committed_names(tmp_path / "crash-dumps" / "sess.sqlite")) == 50


@needs_sigkill
def test_a_killed_session_leaves_no_artifact_without_a_record(
    open_journal: OpenJournal, open_store: OpenStore, tmp_path: Path
) -> None:
    ref = _run_until_killed(f"""
        from easycat.journal import SqliteJournal
        from easycat.journal.artifacts import FilesystemArtifactStore
        from easycat.journal.records import JournalRecordKind

        journal = SqliteJournal("sess", data_dir={str(tmp_path)!r})
        journal._batch_commit_interval_s = 60.0
        ref = FilesystemArtifactStore("sess", data_dir={str(tmp_path)!r}).put(b"never recorded")
        journal.append(
            kind=JournalRecordKind.EVENT, name="stage_start", session_id="sess", input_ref=ref
        )
        print(ref, flush=True)
    """)
    assert (tmp_path / "artifacts" / "sess" / ref[:2] / f"{ref}.bin").exists()

    assert open_journal().read(start=-1) == []

    assert open_store().has(ref) is False
