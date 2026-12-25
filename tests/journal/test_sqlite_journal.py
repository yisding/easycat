"""A journal in a SQLite file: what goes in, what comes out, and who may write."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from unittest import mock

import pytest

from easycat.journal import JournalView, ReadonlySqliteJournal, SqliteJournal
from easycat.journal import sqlite as journal_sqlite
from easycat.journal.codec import (
    _SQLITE_SCHEMA,
    JOURNAL_SCHEMA_VERSION,
    JournalVersionError,
    has_current_journal,
)
from easycat.journal.records import ErrorInfo, JournalRecordKind
from easycat.redaction import REDACTED_PHONE, REDACTED_SECRET

from ._helpers import add, add_unwritable, committed_names, file_mode, query, state_of

OpenJournal = Callable[..., SqliteJournal]


@pytest.fixture
def journal(open_journal: OpenJournal) -> SqliteJournal:
    return open_journal("sess")


# --- Records ---


def test_a_record_reads_back_as_it_was_written(journal: SqliteJournal) -> None:
    assert add(journal, "saved", data={"label": "value"}) == 1

    (record,) = journal.read()
    assert (record.sequence, record.name, record.data) == (1, "saved", {"label": "value"})
    assert record.timing.wall_ns > 0
    assert record.timing.mono_ns > 0


def test_an_error_reads_back_with_its_children(journal: SqliteJournal) -> None:
    error = ErrorInfo(
        type="ExceptionGroup",
        message="pipeline failed",
        traceback="line 1",
        children=(
            ErrorInfo(type="ValueError", message="bad input", notes="stage=stt"),
            ErrorInfo(type="RuntimeError", message="provider failed", notes="stage=tts"),
        ),
    )
    add(journal, "fail", data={"stage": "pipeline"}, error=error)

    (record,) = journal.read()
    assert record.error == error
    assert record.data == {"stage": "pipeline"}


def test_read_takes_a_start_and_a_limit(journal: SqliteJournal) -> None:
    assert [add(journal) for _ in range(5)] == [1, 2, 3, 4, 5]

    assert [record.sequence for record in journal.read(start=3)] == [3, 4, 5]
    assert [record.sequence for record in journal.read(limit=2)] == [1, 2]
    for reader in (journal, ReadonlySqliteJournal(journal.db_path)):
        with pytest.raises(ValueError, match="limit"):
            reader.read(limit=-1)


def test_secrets_are_hidden_before_a_record_is_written(journal: SqliteJournal) -> None:
    add(
        journal,
        data={"text": "phone +1 415 555 1212", "api_key": "short"},
        error=ErrorInfo(type="RuntimeError", message="Authorization: Bearer sk-testsecret123456"),
    )

    (record,) = journal.read()
    assert record.data == {"api_key": REDACTED_SECRET, "text": "phone +1 415 555 1212"}
    assert record.error is not None
    assert record.error.message == f"Authorization: {REDACTED_SECRET}"


def test_the_pii_policy_hides_phone_numbers_too(open_journal: OpenJournal) -> None:
    journal = open_journal(redaction="pii")
    add(journal, data={"text": "phone +1 415 555 1212"})

    assert journal.read()[0].data["text"] == f"phone {REDACTED_PHONE}"


async def test_following_from_the_start_reports_no_gap(journal: SqliteJournal) -> None:
    add(journal, "e1")
    add(journal, "e2")

    follower = JournalView(journal).follow(from_sequence=0, poll_interval=0.01)
    first = await asyncio.wait_for(anext(follower), timeout=2.0)
    await follower.aclose()

    assert (first.sequence, first.name) == (1, "e1")
    assert "dropped_from" not in first.data


def test_the_records_of_a_turn_are_found_with_an_index(journal: SqliteJournal) -> None:
    plan = journal._conn.execute(
        "EXPLAIN QUERY PLAN SELECT * FROM journal WHERE turn_id = 't1' ORDER BY sequence"
    ).fetchall()

    assert "idx_journal_turn_id" in str(plan)


# --- The file, and who may write it ---


@pytest.mark.parametrize(
    "session_id", [".", "..", "../escape", r"..\escape", "/absolute", "nested/session"]
)
def test_a_session_id_cannot_name_a_file_elsewhere(tmp_path: Path, session_id: str) -> None:
    with pytest.raises(ValueError, match="session_id must"):
        SqliteJournal(session_id, data_dir=tmp_path)

    assert not (tmp_path.parent / "escape.sqlite").exists()


def test_a_linked_journal_folder_is_refused(tmp_path: Path, open_journal: OpenJournal) -> None:
    target = tmp_path / "outside-journals"
    target.mkdir()
    os.chmod(target, 0o755)
    (tmp_path / "journals").symlink_to(target, target_is_directory=True)

    with pytest.raises(OSError, match="symlink"):
        open_journal("linked")

    assert file_mode(target) == 0o755
    assert list(target.iterdir()) == []


def test_a_linked_journal_file_is_refused(tmp_path: Path, open_journal: OpenJournal) -> None:
    target = tmp_path / "outside.sqlite"
    conn = sqlite3.connect(target)
    conn.execute("CREATE TABLE preserved (value TEXT)")
    conn.commit()
    conn.close()
    os.chmod(target, 0o640)
    journals = tmp_path / "journals"
    journals.mkdir()
    (journals / "linked.sqlite").symlink_to(target)

    with pytest.raises(OSError, match="symlink"):
        open_journal("linked")

    assert file_mode(target) == 0o640
    assert query(target, "SELECT name FROM sqlite_master") == [("preserved",)]


def test_only_the_owner_can_read_the_files(
    permissive_umask: None, open_journal: OpenJournal, tmp_path: Path
) -> None:
    add(open_journal())

    assert file_mode(tmp_path / "journals") == 0o700
    for path in (tmp_path / "journals").iterdir():
        assert file_mode(path) == 0o600


def test_a_session_id_has_one_writer_at_a_time(open_journal: OpenJournal) -> None:
    open_journal("same-session")

    with pytest.raises(RuntimeError, match="already active"):
        open_journal("same-session")


def test_a_closing_journal_still_owns_its_file(open_journal: OpenJournal) -> None:
    first = open_journal()
    first._lock.acquire()
    close_thread = threading.Thread(target=first.close)
    close_thread.start()
    try:
        deadline = time.monotonic() + 1
        while not first._closed and time.monotonic() < deadline:
            time.sleep(0.001)
        assert first._closed
        with pytest.raises(RuntimeError, match="Journal is already active"):
            open_journal()
    finally:
        first._lock.release()
        close_thread.join(timeout=1)

    assert not close_thread.is_alive()
    assert add(open_journal()) == 1


# --- Closing ---


def test_close_marks_the_file_as_closed_cleanly(journal: SqliteJournal) -> None:
    add(journal)
    assert state_of(journal.db_path, "live_pid")
    assert state_of(journal.db_path, "live_pid_start")

    journal.close()
    journal.close()

    assert state_of(journal.db_path, "clean_close") == "1"
    assert state_of(journal.db_path, "live_pid") is None
    assert state_of(journal.db_path, "live_pid_start") is None


def test_close_puts_everything_into_the_main_file(journal: SqliteJournal) -> None:
    for i in range(100):
        add(journal, f"event_{i}")
    journal.flush()
    wal_path = journal.db_path.with_name("sess.sqlite-wal")
    assert wal_path.stat().st_size > 0

    journal.close()

    assert not wal_path.exists() or wal_path.stat().st_size == 0
    assert len(committed_names(journal.db_path)) == 100


def test_close_lets_go_of_the_file_when_its_mode_cannot_be_set(open_journal: OpenJournal) -> None:
    journal = open_journal()

    with mock.patch.object(
        journal_sqlite, "harden_sqlite_files", side_effect=OSError("chmod failed")
    ):
        journal.close()

    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        journal._conn.execute("SELECT 1")
    open_journal()


def test_a_file_system_without_chmod_does_not_make_a_clean_stop_look_like_a_crash(
    open_journal: OpenJournal, tmp_path: Path
) -> None:
    journal = open_journal()
    add(journal)

    with mock.patch.object(
        journal_sqlite, "harden_sqlite_files", side_effect=PermissionError("chmod refused")
    ):
        journal.flush()
        journal.finalize()
        journal.close()

    assert open_journal().read() == []  # Without a recovery marker, and with nothing dumped.
    assert not (tmp_path / "crash-dumps").exists()


def test_an_append_that_meets_a_close_is_dropped_without_degrading(journal: SqliteJournal) -> None:
    """``append`` looks at the closed flag before it waits for the lock of the writer."""
    append_entered = threading.Event()
    allow_append = threading.Event()
    results: list[int] = []
    do_append = journal._do_append

    def paused(*args: object, **kwargs: object) -> object:
        append_entered.set()
        assert allow_append.wait(timeout=1)
        return do_append(*args, **kwargs)

    journal._do_append = paused
    worker = threading.Thread(target=lambda: results.append(add(journal, "late")))
    worker.start()
    try:
        assert append_entered.wait(timeout=1)
        journal.close()
    finally:
        allow_append.set()
        worker.join(timeout=1)

    assert results == [-1]
    assert journal.degraded is False


# --- A journal that could not write ---


def test_a_write_that_fails_degrades_the_journal(journal: SqliteJournal) -> None:
    journal._conn.close()

    assert add(journal) == -1
    assert journal.degraded


def test_a_degraded_journal_says_so_in_its_file(journal: SqliteJournal) -> None:
    add(journal, "a")
    add(journal, "b")
    journal.flush()
    add_unwritable(journal)
    assert state_of(journal.db_path, "degraded") == "1"
    latest = journal.latest_sequence
    journal.close()

    view = ReadonlySqliteJournal(journal.db_path)
    assert view.degraded is True
    assert view.latest_sequence == latest > 0
    (marker,) = view.slice(kind=JournalRecordKind.DEGRADED)
    assert (marker.sequence, marker.name) == (-1, "journal_degraded")


def test_the_marker_of_a_degraded_journal_does_not_count_as_its_latest_record(
    journal: SqliteJournal,
) -> None:
    add_unwritable(journal)
    assert journal.latest_sequence == 0
    journal.close()

    view = ReadonlySqliteJournal(journal.db_path)
    assert view.latest_sequence == 0
    assert JournalView(view).latest_sequence == 0
    assert [record.sequence for record in view.read(start=-1)] == [-1]


def test_the_readonly_view_can_be_told_of_a_failure_that_the_file_does_not_know(
    journal: SqliteJournal,
) -> None:
    journal.close()

    assert ReadonlySqliteJournal(journal.db_path).degraded is False
    assert ReadonlySqliteJournal(journal.db_path, degraded=True).degraded is True


def test_a_new_session_with_the_same_id_is_not_degraded(open_journal: OpenJournal) -> None:
    first = open_journal()
    add_unwritable(first)
    first.close()

    second = open_journal()
    assert second.degraded is False
    assert second.read(start=0) == []
    add(second, "fresh")
    second.close()

    view = ReadonlySqliteJournal(second.db_path)
    assert view.degraded is False
    assert [record.name for record in view.read(start=0)] == ["fresh"]


def test_numbers_start_at_one_although_an_old_marker_is_left(
    open_journal: OpenJournal, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = open_journal()
    add_unwritable(first)
    first.close()
    monkeypatch.setattr(SqliteJournal, "_reconcile_prior_session", lambda self, session_id: 0)

    second = open_journal()

    assert [record.sequence for record in second.read(start=-1)] == [-1]
    assert second.latest_sequence == 0
    assert add(second) == 1


# --- Reading the file of a session that has ended ---


@pytest.mark.parametrize("folder", ["runs?blue", "runs#blue", "runs%3Fblue"])
def test_a_folder_name_may_have_characters_that_mean_something_in_a_url(
    tmp_path: Path, folder: str
) -> None:
    journal = SqliteJournal("sess", data_dir=tmp_path / folder)
    add(journal, "saved")
    journal.close()

    assert [r.name for r in ReadonlySqliteJournal(journal.db_path).read()] == ["saved"]


def test_an_empty_journal_is_at_sequence_zero(journal: SqliteJournal) -> None:
    journal.close()

    assert ReadonlySqliteJournal(journal.db_path).latest_sequence == 0


def test_the_readonly_view_closes_every_connection(
    journal: SqliteJournal, monkeypatch: pytest.MonkeyPatch
) -> None:
    add(journal)
    journal.close()
    opened: list[sqlite3.Connection] = []
    connect = ReadonlySqliteJournal._connect

    def recording_connect(self: ReadonlySqliteJournal) -> sqlite3.Connection:
        opened.append(connect(self))
        return opened[-1]

    monkeypatch.setattr(ReadonlySqliteJournal, "_connect", recording_connect)
    view = ReadonlySqliteJournal(journal.db_path)
    assert len(view.read()) == 1
    assert len(view.slice()) == 1
    assert view.latest_sequence == 1
    assert view.degraded is False

    assert len(opened) == 4
    for conn in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")


# --- The version of the format ---

OTHER_VERSIONS = [JOURNAL_SCHEMA_VERSION - 1, JOURNAL_SCHEMA_VERSION + 1]


def test_new_file_records_the_current_version(journal: SqliteJournal) -> None:
    assert query(journal.db_path, "SELECT version FROM schema_version") == [
        (JOURNAL_SCHEMA_VERSION,)
    ]


def test_a_reader_never_sees_part_of_a_new_schema(tmp_path: Path) -> None:
    """A tail may open the file while a session is still creating its tables."""
    db_path = tmp_path / "new.sqlite"
    writer = sqlite3.connect(db_path)
    writer.execute("PRAGMA journal_mode=WAL")
    seen: list[object] = []

    def read_between_statements(_statement: str) -> None:
        reader = sqlite3.connect(db_path)
        try:
            seen.append(has_current_journal(reader, db_path))
        except sqlite3.Error as exc:
            seen.append(exc)
        finally:
            reader.close()

    writer.set_trace_callback(read_between_statements)
    writer.executescript(_SQLITE_SCHEMA)
    writer.set_trace_callback(None)

    assert len(seen) > 5
    assert set(seen) == {False}
    assert has_current_journal(writer, db_path)
    writer.close()


def _write_other_version(tmp_path: Path, version: int) -> Path:
    journal = SqliteJournal("sess", data_dir=tmp_path)
    add(journal, "kept")
    journal.close()
    db_path = tmp_path / "journals" / "sess.sqlite"
    conn = sqlite3.connect(db_path)
    conn.execute("DELETE FROM schema_version")
    conn.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))
    conn.commit()
    conn.close()
    return db_path


@pytest.mark.parametrize("version", OTHER_VERSIONS)
def test_writer_refuses_another_version_and_keeps_the_file(tmp_path: Path, version: int) -> None:
    db_path = _write_other_version(tmp_path, version)

    # Twice: the refused open must not leave the path claimed.
    for _attempt in range(2):
        with pytest.raises(JournalVersionError, match=f"journal format version {version}"):
            SqliteJournal("sess", data_dir=tmp_path)

    assert committed_names(db_path) == ["kept"]
    assert not (tmp_path / "crash-dumps").exists()


@pytest.mark.parametrize("version", OTHER_VERSIONS)
def test_readonly_view_refuses_another_version(tmp_path: Path, version: int) -> None:
    view = ReadonlySqliteJournal(_write_other_version(tmp_path, version))

    with pytest.raises(JournalVersionError, match=f"journal format version {version}"):
        view.read()
