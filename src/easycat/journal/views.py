"""Read-only journal views: persisted-SQLite wrapper and frozen in-memory snapshot."""

from __future__ import annotations

import copy
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from easycat._internal.private_files import sqlite_readonly_uri
from easycat.journal.base import ReadOnlyJournal, _read_records, _slice_records
from easycat.journal.codec import SqlJournalQueries, has_current_journal
from easycat.journal.records import JournalRecord, JournalRecordKind


class ReadonlySqliteJournal(SqlJournalQueries, ReadOnlyJournal):
    """Read-only wrapper over a persisted SQLite journal file.

    Used after session teardown so callers can still inspect or export
    the final journal after the live backend connection has been closed.
    """

    def __init__(self, db_path: str | Path, *, degraded: bool = False) -> None:
        self._db_path = Path(db_path)
        self._degraded = degraded

    @property
    def latest_sequence(self) -> int:
        # Exclude the out-of-band degraded marker (sequence -1) so the
        # postmortem view matches the live journal's "0 when empty".
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT MAX(sequence) FROM journal WHERE sequence >= 0").fetchone()
        return row[0] if row and row[0] is not None else 0

    @property
    def degraded(self) -> bool:
        # Honor an explicit flag from the live backend, but also surface the
        # persisted ``degraded`` session_state marker so a bundle loaded fresh
        # from the .sqlite file (no live signal) still reports degradation.
        if self._degraded:
            return True
        try:
            with closing(self._connect()) as conn:
                row = conn.execute(
                    "SELECT value FROM session_state WHERE key = 'degraded'"
                ).fetchone()
        except sqlite3.Error:
            return False
        return bool(row and row[0] == "1")

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(sqlite_readonly_uri(self._db_path), uri=True)
        try:
            has_current_journal(conn, self._db_path)
        except BaseException:
            conn.close()
            raise
        return conn

    def _rows(self, sql: str, params: list[Any]) -> list[tuple[Any, ...]]:
        with closing(self._connect()) as conn:
            return conn.execute(sql, params).fetchall()


# ── Frozen snapshot (read-only in-memory journal) ────────────────


class FrozenJournalSnapshot(ReadOnlyJournal):
    """Immutable point-in-time copy of an in-memory journal."""

    def __init__(
        self,
        records: list[JournalRecord],
        *,
        degraded: bool = False,
        latest_sequence: int | None = None,
        dropped_records: int = 0,
    ) -> None:
        self._records = tuple(copy.deepcopy(records))
        self._degraded = degraded
        self._dropped_records = dropped_records
        self._latest_sequence = (
            latest_sequence
            if latest_sequence is not None
            else max((record.sequence for record in records if record.sequence >= 0), default=0)
        )

    def read(self, start: int = 0, limit: int | None = None) -> list[JournalRecord]:
        return copy.deepcopy(_read_records(self._records, start=start, limit=limit))

    def slice(
        self, *, kind: JournalRecordKind | None = None, turn_id: str | None = None
    ) -> list[JournalRecord]:
        return copy.deepcopy(_slice_records(self._records, kind=kind, turn_id=turn_id))

    @property
    def latest_sequence(self) -> int:
        return self._latest_sequence

    @property
    def degraded(self) -> bool:
        return self._degraded

    @property
    def dropped_records(self) -> int:
        return self._dropped_records
