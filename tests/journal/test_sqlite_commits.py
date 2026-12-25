"""When the SQLite journal writes its records to the disk, and on which thread."""

from __future__ import annotations

import asyncio
import shutil
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Callable
from pathlib import Path
from unittest import mock

import pytest

from easycat.journal import SqliteJournal
from easycat.journal import sqlite as journal_sqlite
from easycat.journal.artifacts import FilesystemArtifactStore
from easycat.journal.base import append_journal_record_async
from easycat.journal.records import JournalRecordKind

from ._helpers import add, committed_names, query

OpenJournal = Callable[..., SqliteJournal]
OpenStore = Callable[..., FilesystemArtifactStore]


@pytest.fixture
def journal(open_journal: OpenJournal) -> SqliteJournal:
    """A journal that commits only when a test makes it, and not after a while."""
    journal = open_journal("sess")
    journal._batch_commit_interval_s = 60.0
    return journal


def _failing_commit(journal: SqliteJournal) -> object:
    return mock.patch.object(
        journal,
        "_execute_commit_locked",
        side_effect=sqlite3.OperationalError("injected COMMIT failure"),
    )


def test_a_full_batch_is_committed(journal: SqliteJournal) -> None:
    journal._batch_commit_records = 3
    add(journal, "one")
    add(journal, "two")
    assert committed_names(journal.db_path) == []

    add(journal, "three")

    assert committed_names(journal.db_path) == ["one", "two", "three"]


def test_the_end_of_a_turn_is_committed_at_once(journal: SqliteJournal) -> None:
    add(journal, "stage_start")
    assert committed_names(journal.db_path) == []

    add(journal, "turn_ended")

    assert committed_names(journal.db_path) == ["stage_start", "turn_ended"]


def test_a_batch_is_committed_after_a_while(journal: SqliteJournal) -> None:
    journal._batch_commit_interval_s = 0.02
    add(journal, "timed")

    deadline = time.monotonic() + 1.0
    while committed_names(journal.db_path) != ["timed"] and time.monotonic() < deadline:
        time.sleep(0.01)

    assert committed_names(journal.db_path) == ["timed"]


def test_records_go_on_after_a_flush(journal: SqliteJournal) -> None:
    add(journal, "ev1")
    journal.flush()
    assert committed_names(journal.db_path) == ["ev1"]

    add(journal, "ev2")

    assert [record.name for record in journal.read()] == ["ev1", "ev2"]


@pytest.mark.parametrize(
    ("batch_records", "last_name"),
    [pytest.param(100, "turn_ended", id="turn end"), pytest.param(2, "stage_end", id="full")],
)
def test_a_failed_commit_loses_the_batch_and_says_so(
    journal: SqliteJournal, batch_records: int, last_name: str
) -> None:
    journal._batch_commit_records = batch_records
    assert add(journal, "stage_start") == 1

    with _failing_commit(journal):
        assert add(journal, last_name) == -1

    assert journal.degraded is True
    assert committed_names(journal.db_path) == ["journal_degraded"]
    assert journal.latest_sequence == 0


def test_the_artifact_of_a_lost_record_is_removed_when_the_journal_opens_again(
    journal: SqliteJournal, open_journal: OpenJournal, open_store: OpenStore
) -> None:
    store = open_store(max_bytes=32)
    ref = store.put(b"unreferenced-byte-leak")
    add(journal, "stage_start", input_ref=ref)
    with _failing_commit(journal):
        assert add(journal, "turn_ended") == -1
    assert store.has(ref)
    journal.close()
    store.close()

    open_journal()

    reopened = open_store(max_bytes=32)
    assert reopened.has(ref) is False
    assert reopened.put(b"0123456789ABC")


async def test_an_async_append_writes_on_another_thread(journal: SqliteJournal) -> None:
    append_threads: list[int] = []
    do_append = journal._do_append

    def recording(*args: object, **kwargs: object) -> object:
        append_threads.append(threading.get_ident())
        return do_append(*args, **kwargs)

    journal._do_append = recording

    sequence = await append_journal_record_async(
        journal, kind=JournalRecordKind.EVENT, name="stage_start", session_id="sess"
    )

    assert sequence == 1
    assert append_threads and append_threads[0] != threading.get_ident()


async def test_a_cancelled_async_append_waits_until_the_record_is_written(
    journal: SqliteJournal,
) -> None:
    loop = asyncio.get_running_loop()
    append_started = asyncio.Event()
    release_append = threading.Event()
    do_append = journal._do_append

    def blocked(*args: object, **kwargs: object) -> object:
        loop.call_soon_threadsafe(append_started.set)
        release_append.wait(timeout=1)
        return do_append(*args, **kwargs)

    journal._do_append = blocked
    task = asyncio.create_task(
        append_journal_record_async(
            journal, kind=JournalRecordKind.EVENT, name="stage_start", session_id="sess"
        )
    )
    try:
        await asyncio.wait_for(append_started.wait(), timeout=1)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release_append.set()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=1)
    assert journal.latest_sequence == 1


def test_a_slow_commit_does_not_hold_up_another_journal(open_journal: OpenJournal) -> None:
    slow, other = open_journal("slow"), open_journal("other")
    slow_started = threading.Event()
    release_slow = threading.Event()
    other_committed = threading.Event()

    def slow_commit(_generation: int) -> None:
        slow_started.set()
        release_slow.wait(timeout=1)

    slow._commit_scheduled_batch = slow_commit
    other._commit_scheduled_batch = lambda _generation: other_committed.set()
    try:
        now = time.monotonic()
        journal_sqlite._SqliteBatchCommitCoordinator.schedule(slow, now, 1)
        journal_sqlite._SqliteBatchCommitCoordinator.schedule(other, now, 1)

        assert slow_started.wait(timeout=5)
        assert other_committed.wait(timeout=5)
    finally:
        release_slow.set()


def test_a_batch_is_committed_while_the_program_ends(tmp_path: Path) -> None:
    """An exit handler can take longer than a batch waits, and by then no pool takes work."""
    script = textwrap.dedent(f"""\
        import atexit, time
        from easycat.journal import SqliteJournal
        from easycat.journal.records import JournalRecordKind

        atexit.register(time.sleep, 0.5)
        journal = SqliteJournal("exiting", data_dir={str(tmp_path)!r})
        journal.append(kind=JournalRecordKind.EVENT, name="last", session_id="exiting")
        print(journal.db_path)
    """)
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True, timeout=60
    )

    assert result.stderr == ""
    assert committed_names(Path(result.stdout.strip())) == ["last"]


def test_the_write_ahead_log_is_used_and_bounded(journal: SqliteJournal) -> None:
    assert query(journal.db_path, "PRAGMA journal_mode") == [("wal",)]
    assert journal._conn.execute("PRAGMA wal_autocheckpoint").fetchone() == (1000,)


def _count_fsyncs(data_dir: Path, *, appends: int) -> tuple[int, str]:
    """Run a session under strace, and leave it without the checkpoint of a close."""
    script = textwrap.dedent(f"""\
        from easycat.journal import SqliteJournal
        from easycat.journal.records import JournalRecordKind

        journal = SqliteJournal("strace-sess", data_dir={str(data_dir)!r})
        for _ in range({appends}):
            journal.append(kind=JournalRecordKind.EVENT, name="ev", session_id="strace-sess")
        journal.flush()
    """)
    result = subprocess.run(
        ["strace", "-e", "trace=fsync,fdatasync", "-f", "-c", sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    # The columns of ``strace -c``: % time, seconds, usecs/call, calls, [errors], syscall.
    rows = [line.split() for line in result.stderr.splitlines()]
    calls = sum(int(row[3]) for row in rows if row and row[-1] in {"fsync", "fdatasync"})
    return calls, result.stderr


@pytest.mark.skipif(shutil.which("strace") is None, reason="needs strace, which is Linux only")
def test_a_commit_does_not_wait_for_the_disk(tmp_path: Path) -> None:
    """Creating the file syncs a few times, so compare with a session without records."""
    empty, empty_calls = _count_fsyncs(tmp_path / "empty", appends=0)
    full, full_calls = _count_fsyncs(tmp_path / "full", appends=100)

    assert full == empty, f"{empty_calls}\n{full_calls}"
