"""SQL schema and record encode/decode helpers for the SQLite journal.

The schema and everything that writes or reads a row live together, so the writer
(:class:`~easycat.journal.sqlite.SqliteJournal`) and the read-only view
(:class:`~easycat.journal.views.ReadonlySqliteJournal`) cannot diverge.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

from easycat.journal.base import _validate_read_limit
from easycat.journal.records import (
    BufferOverflow,
    ErrorInfo,
    JournalDegraded,
    JournalRecord,
    JournalRecordKind,
    RecoveredSessionMarker,
    TimingInfo,
)

logger = logging.getLogger(__name__)


# Bump this when the tables below change. A file with another version is refused,
# not converted.
JOURNAL_SCHEMA_VERSION = 4

# One transaction, so a file has all of the schema or none of it.
_SQLITE_SCHEMA = f"""\
BEGIN;
CREATE TABLE journal (
    sequence     INTEGER PRIMARY KEY,
    session_id   TEXT    NOT NULL,
    kind         TEXT    NOT NULL,
    name         TEXT    NOT NULL DEFAULT '',
    wall_ns      INTEGER NOT NULL DEFAULT 0,
    mono_ns      INTEGER NOT NULL DEFAULT 0,
    cpu_ns       INTEGER NOT NULL DEFAULT 0,
    turn_id      TEXT,
    data         TEXT    NOT NULL DEFAULT '{{}}',
    error_type   TEXT,
    error_msg    TEXT,
    error_tb     TEXT,
    error_notes  TEXT,
    error_children TEXT,
    input_ref    TEXT,
    output_ref   TEXT
);
CREATE INDEX idx_journal_turn_id ON journal(turn_id);
CREATE TABLE session_state (
    key   TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE schema_version (
    version INTEGER PRIMARY KEY
);
INSERT INTO schema_version (version) VALUES ({JOURNAL_SCHEMA_VERSION});
COMMIT;
"""


class JournalVersionError(sqlite3.DatabaseError):
    """The file is a journal, but in a format this EasyCat does not read."""


def has_current_journal(conn: sqlite3.Connection, path: str | Path) -> bool:
    """Return whether the file holds a journal; raise if its version is not ours.

    ``False`` means the file has no ``journal`` table: it is new, or it is some
    other SQLite database.
    """
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "journal" not in tables:
        return False
    version = None
    if "schema_version" in tables:
        version = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
    if version != JOURNAL_SCHEMA_VERSION:
        found = (
            "no journal format version" if version is None else f"journal format version {version}"
        )
        raise JournalVersionError(
            f"{path} has {found}, and this easycat reads only "
            f"version {JOURNAL_SCHEMA_VERSION}. Open it with the easycat that wrote it."
        )
    return True


# The fields of a record, in the order in which rows are written and read.
_RECORD_COLUMNS = (
    "sequence, session_id, kind, name, wall_ns, mono_ns, cpu_ns, "
    "turn_id, data, error_type, error_msg, error_tb, error_notes, "
    "error_children, input_ref, output_ref"
)


def insert_record(
    conn: sqlite3.Connection, record: JournalRecord, *, replace: bool = False
) -> None:
    """Write one row. *replace* is for the markers, which have a fixed number."""
    error = record.error
    children = [_error_info_to_dict(child) for child in error.children] if error else []
    conn.execute(
        f"INSERT {'OR REPLACE ' if replace else ''}INTO journal ({_RECORD_COLUMNS}) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            record.sequence,
            record.session_id,
            record.kind.value,
            record.name,
            record.timing.wall_ns,
            record.timing.mono_ns,
            record.timing.cpu_ns,
            record.turn_id,
            json.dumps(record.data, default=str),
            error.type if error else None,
            error.message if error else None,
            error.traceback if error else None,
            error.notes if error else None,
            json.dumps(children, default=str) if children else None,
            record.input_ref,
            record.output_ref,
        ),
    )


def _error_info_to_dict(error: ErrorInfo) -> dict[str, Any]:
    return {
        "type": error.type,
        "message": error.message,
        "traceback": error.traceback,
        "notes": error.notes,
        "children": [_error_info_to_dict(child) for child in error.children],
    }


def _error_info_from_dict(value: Any) -> ErrorInfo | None:
    if not isinstance(value, dict):
        return None
    children: list[ErrorInfo] = []
    raw_children = value.get("children")
    if isinstance(raw_children, list):
        for child_value in raw_children:
            child = _error_info_from_dict(child_value)
            if child is not None:
                children.append(child)
    return ErrorInfo(
        type=str(value.get("type") or ""),
        message=str(value.get("message") or ""),
        traceback=value.get("traceback") if isinstance(value.get("traceback"), str) else None,
        notes=value.get("notes") if isinstance(value.get("notes"), str) else None,
        children=tuple(children),
    )


def persist_degraded_marker(conn: sqlite3.Connection, session_id: str, exc: Exception) -> None:
    """Leave a note in the file that records are missing from here on, if that still works.

    It is written twice, because each write can fail for the same reason as the record did: as
    ``degraded`` in ``session_state``, which a reader finds without a search, and as a
    :class:`JournalDegraded` record with number -1, as the in-memory journal has it.
    """
    marker = JournalDegraded.from_exception(session_id, exc)
    try:
        conn.execute("INSERT OR REPLACE INTO session_state (key, value) VALUES ('degraded', '1')")
    except Exception:
        logger.debug("Failed to persist degraded session_state marker", exc_info=True)
    try:
        insert_record(conn, marker, replace=True)
    except Exception:
        logger.debug("Failed to persist degraded journal marker", exc_info=True)
    # Nothing else will commit from now on, neither these markers nor the records before them.
    try:
        conn.commit()
    except Exception:
        logger.debug("Failed to commit degraded markers", exc_info=True)


def _row_to_record(row: tuple[Any, ...]) -> JournalRecord:
    (
        sequence,
        session_id,
        kind_str,
        name,
        wall_ns,
        mono_ns,
        cpu_ns,
        turn_id,
        data_str,
        error_type,
        error_msg,
        error_tb,
        error_notes,
        error_children_str,
        input_ref,
        output_ref,
    ) = row
    data = json.loads(data_str) if data_str else {}
    error_children: list[ErrorInfo] = []
    raw_error_children = json.loads(error_children_str) if error_children_str else None
    if isinstance(raw_error_children, list):
        for child_value in raw_error_children:
            child = _error_info_from_dict(child_value)
            if child is not None:
                error_children.append(child)
    error = None
    if error_type:
        error = ErrorInfo(
            type=error_type,
            message=error_msg or "",
            traceback=error_tb,
            notes=error_notes,
            children=tuple(error_children),
        )
    kind = JournalRecordKind(kind_str)
    common = {
        "sequence": sequence,
        "session_id": session_id,
        "kind": kind,
        "name": name,
        "timing": TimingInfo(wall_ns=wall_ns, mono_ns=mono_ns, cpu_ns=cpu_ns),
        "turn_id": turn_id,
        "data": data,
        "error": error,
        "input_ref": input_ref,
        "output_ref": output_ref,
    }
    # Reconstruct typed subclasses so their schema-declared fields are
    # populated on SQLite round-trip rather than collapsing to the base
    # JournalRecord.  Subclass-only fields are sourced from ``data``.
    if kind is JournalRecordKind.RECOVERY and name == "recovered_session":
        return RecoveredSessionMarker(
            recovered_record_count=int(data.get("recovered_record_count", 0)),
            original_session_id=str(data.get("original_session_id", "")),
            **common,
        )
    if kind is JournalRecordKind.CONTROL and name == "buffer_overflow":
        return BufferOverflow(**common)
    if kind is JournalRecordKind.DEGRADED and name == "journal_degraded":
        return JournalDegraded(**common)
    return JournalRecord(**common)


class SqlJournalQueries:
    """``read`` and ``slice`` on the journal table. A subclass runs the query."""

    def _rows(self, sql: str, params: list[Any]) -> list[tuple[Any, ...]]:
        raise NotImplementedError

    def read(self, start: int = 0, limit: int | None = None) -> list[JournalRecord]:
        _validate_read_limit(limit)
        # SQLite reads a negative limit as none at all.
        return self._select("sequence >= ?", [start], limit=-1 if limit is None else limit)

    def slice(
        self, *, kind: JournalRecordKind | None = None, turn_id: str | None = None
    ) -> list[JournalRecord]:
        wanted = {"kind": kind.value if kind else None, "turn_id": turn_id}
        wanted = {column: value for column, value in wanted.items() if value is not None}
        where = " AND ".join(f"{column} = ?" for column in wanted)
        return self._select(where or "TRUE", list(wanted.values()))

    def _select(self, where: str, params: list[Any], *, limit: int = -1) -> list[JournalRecord]:
        sql = f"SELECT {_RECORD_COLUMNS} FROM journal WHERE {where} ORDER BY sequence LIMIT ?"
        return [_row_to_record(row) for row in self._rows(sql, [*params, limit])]
