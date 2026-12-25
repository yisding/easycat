"""What several test files of the journal need."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from easycat.journal import SqliteJournal
from easycat.journal import _crash_sweep_schedule as schedule
from easycat.journal.records import JournalRecordKind


def add(journal: SqliteJournal, name: str = "ev", **fields: Any) -> int:
    """Append one event of the journal's own session, and return its sequence."""
    return journal.append(
        kind=JournalRecordKind.EVENT, name=name, session_id=journal._session_id, **fields
    )


def add_unwritable(journal: SqliteJournal) -> None:
    """Append an event that cannot become JSON, so that the journal is degraded."""
    circular: dict[str, object] = {}
    circular["self"] = circular
    assert add(journal, "fail", data=circular) == -1
    assert journal.degraded


def crash(journal: SqliteJournal) -> None:
    """Drop the connection as a dying process does. What is not flushed is lost."""
    journal._conn.close()
    journal._closed = True


def query(db_path: Path, sql: str) -> list[tuple[Any, ...]]:
    """Ask the file what it holds, with a connection of our own: only what is committed."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def committed_names(db_path: Path) -> list[str]:
    return [name for (name,) in query(db_path, "SELECT name FROM journal ORDER BY sequence")]


def state_of(db_path: Path, key: str) -> str | None:
    """A value of ``session_state``, or None where the file does not have the key."""
    rows = query(db_path, f"SELECT value FROM session_state WHERE key = '{key}'")
    return rows[0][0] if rows else None


def file_mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


def forget_sweeps() -> None:
    """Act like a new process, which has not looked for crashed journals yet."""
    for state in schedule._CRASH_SWEEP_STATES.values():
        if state.timer is not None:
            state.timer.cancel()
    schedule._CRASH_SWEEP_STATES.clear()
