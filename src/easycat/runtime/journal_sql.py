"""Shared base for the SQL-backed journals.

The backends live in sibling modules: :mod:`easycat.runtime.journal_sqlite`,
:mod:`easycat.runtime.journal_litestream`, and
:mod:`easycat.runtime.journal_libsql`.
"""

from __future__ import annotations

import logging
import os
import threading
import time
import weakref
from pathlib import Path
from typing import Any

from easycat._observability import record_histogram
from easycat.runtime._journal_codec import (
    _JOURNAL_INSERT_SQL,
    _build_slice_where,
    _encode_journal_row,
    _insert_tag_index_rows,
    _journal_record_for_append,
    _row_to_record,
)
from easycat.runtime.artifacts import FilesystemArtifactStore
from easycat.runtime.crash_sweep import (
    _has_live_pid,
    self_birth_identity,
)
from easycat.runtime.journal import _validate_read_limit
from easycat.runtime.records import (
    ErrorInfo,
    JournalRecord,
    JournalRecordKind,
    TimingInfo,
)
from easycat.validation.redaction import RedactionPolicy

logger = logging.getLogger(__name__)

# SqliteJournal and LibsqlJournal both write a local SQLite-format replica.
# Keep one process-local claim registry so backend choice cannot bypass the
# sequence-writer exclusivity invariant for a shared path.
_LIVE_JOURNALS_LOCK = threading.Lock()
_LIVE_JOURNALS: weakref.WeakValueDictionary[tuple[int, Path], Any] = weakref.WeakValueDictionary()
# A libSQL SDK close can fail or outlive the bounded public close call. Keep
# those connections strongly owned at process scope until the SDK confirms
# physical closure; the ordinary live-writer registry intentionally remains
# weak so abandoned synchronous SQLite journals retain their recovery behavior.
_PENDING_LIBSQL_CLOSES: dict[tuple[int, Path], Any] = {}


def _current_timing() -> TimingInfo:
    return TimingInfo(
        wall_ns=time.time_ns(),
        mono_ns=time.monotonic_ns(),
        cpu_ns=time.process_time_ns(),
    )


class _SqlJournalBase:
    """Shared implementation for the SQL-backed journals.

    ``SqliteJournal`` (local WAL) and ``LibsqlJournal`` (embedded replica)
    persist to identically-shaped ``journal`` tables and only differ in how
    they open the connection and commit/sync a write.  Everything that reads
    the table or wraps a write — the ``append()`` guard+timing wrapper,
    ``read()``/``slice()``, the ``latest_sequence``/``degraded``/``db_path``
    properties, and the ``_row_to_record`` decoder — is identical and lives
    here so the two backends cannot silently diverge.

    Subclasses set ``_conn``, ``_lock``, ``_seq``, ``_degraded``, ``_closed``,
    and ``_db_path`` in their own ``__init__`` and override ``_do_append``,
    ``_enter_degraded``, ``flush``, ``finalize``, and ``close`` with the
    connection-specific commit/sync semantics.  The in-memory ring buffer is
    deliberately NOT a subclass: its ``append`` guard omits ``_closed`` and its
    ``_do_append``/``_enter_degraded`` operate on a deque, not a connection.
    """

    _conn: Any
    _lock: threading.Lock
    _seq: int
    _degraded: bool
    _closed: bool
    _db_path: Path
    _redaction: RedactionPolicy

    # ── ExecutionJournal interface (shared) ───────────────────────

    def append(
        self,
        kind: JournalRecordKind,
        name: str,
        session_id: str,
        turn_id: str | None = None,
        data: dict[str, Any] | None = None,
        error: ErrorInfo | None = None,
        tags: frozenset[str] = frozenset(),
        input_ref: str | None = None,
        output_ref: str | None = None,
    ) -> int:
        started = time.perf_counter()
        result = "fail"
        if self._degraded or self._closed:
            record_histogram(
                "easycat.journal.append.latency",
                time.perf_counter() - started,
                {"easycat.result": result},
            )
            return -1
        try:
            sequence = self._do_append(
                kind,
                name,
                session_id,
                turn_id,
                data,
                error,
                tags,
                input_ref,
                output_ref,
            )
            # ``close()`` can begin after the inexpensive check above but
            # before a concurrent writer acquires its connection lock.  The
            # connection-specific writer rechecks its state under that lock
            # and returns this normal drop sentinel rather than attempting a
            # write against a closed connection (which must not degrade a
            # cleanly shut-down journal).
            if sequence < 0:
                return -1
            result = "pass"
            return sequence
        except Exception as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
            self._enter_degraded(session_id, exc)
            return -1
        finally:
            record_histogram(
                "easycat.journal.append.latency",
                time.perf_counter() - started,
                {"easycat.result": result},
            )

    def read(self, start: int = 0, limit: int | None = None) -> list[JournalRecord]:
        _validate_read_limit(limit)
        with self._lock:
            sql = "SELECT * FROM journal WHERE sequence >= ? ORDER BY sequence"
            params: list[Any] = [start]
            if limit is not None:
                sql += " LIMIT ?"
                params.append(limit)
            rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_record(r) for r in rows]

    def slice(
        self,
        *,
        kind: JournalRecordKind | None = None,
        session_id: str | None = None,
        turn_id: str | None = None,
        name: str | None = None,
        tags: frozenset[str] | None = None,
    ) -> list[JournalRecord]:
        where, params = _build_slice_where(
            kind=kind,
            session_id=session_id,
            turn_id=turn_id,
            name=name,
            tags=tags,
            # A live backend always has the ``journal_tags`` junction (created +
            # backfilled on open), so tag filters use the index rather than a
            # comma-string scan.
            use_tag_index=True,
        )
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM journal{where} ORDER BY sequence", params
            ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def slice_by_stage(self, stage_name: str) -> list[JournalRecord]:
        """Return records whose indexed stage token equals *stage_name*.

        Backs :meth:`JournalView.filter_by_stage`. The two derived columns
        preserve the public ``stage OR observed_stage`` contract even when a
        producer supplies different values; both predicates are indexed.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM journal WHERE stage = ? OR observed_stage = ? ORDER BY sequence",
                [stage_name, stage_name],
            ).fetchall()
        return [self._row_to_record(r) for r in rows]

    @property
    def latest_sequence(self) -> int:
        with self._lock:
            return self._seq

    @property
    def degraded(self) -> bool:
        return self._degraded

    @property
    def db_path(self) -> Path:
        return self._db_path

    # ── Connection-specific hooks (overridden by subclasses) ───────

    def _do_append(
        self,
        kind: JournalRecordKind,
        name: str,
        session_id: str,
        turn_id: str | None,
        data: dict[str, Any] | None,
        error: ErrorInfo | None,
        tags: frozenset[str],
        input_ref: str | None = None,
        output_ref: str | None = None,
    ) -> int:
        raise NotImplementedError

    def _enter_degraded(self, session_id: str, exc: Exception) -> None:
        raise NotImplementedError

    # ── Shared write helpers ──────────────────────────────────────

    def _insert_record_locked(
        self,
        *,
        sequence: int,
        timing: TimingInfo,
        kind: JournalRecordKind,
        name: str,
        session_id: str,
        turn_id: str | None,
        data: dict[str, Any] | None,
        error: ErrorInfo | None,
        tags: frozenset[str],
        input_ref: str | None,
        output_ref: str | None,
    ) -> None:
        """Insert one row and its tag index entries without committing.

        The caller holds ``_lock`` and owns the transaction or savepoint, so
        the row and its tags land or roll back together.
        """
        record = _journal_record_for_append(
            sequence=sequence,
            session_id=session_id,
            kind=kind,
            name=name,
            timing=timing,
            turn_id=turn_id,
            data=data,
            error=error,
            tags=tags,
            input_ref=input_ref,
            output_ref=output_ref,
            redaction=self._redaction,
        )
        self._conn.execute(
            _JOURNAL_INSERT_SQL,
            _encode_journal_row(
                sequence=record.sequence,
                session_id=record.session_id,
                kind=record.kind,
                name=record.name,
                wall_ns=record.timing.wall_ns,
                mono_ns=record.timing.mono_ns,
                cpu_ns=record.timing.cpu_ns,
                turn_id=record.turn_id,
                data=record.data,
                error=record.error,
                tags=record.tags,
                input_ref=record.input_ref,
                output_ref=record.output_ref,
            ),
        )
        _insert_tag_index_rows(self._conn, record.sequence, record.tags)

    def _reject_foreign_live_owner(self) -> None:
        """Raise when the ``live_pid`` marker names another running process."""
        row = self._conn.execute(
            "SELECT value FROM session_state WHERE key = 'live_pid'"
        ).fetchone()
        if row is None or row[0] in (None, ""):
            return
        try:
            live_pid = int(row[0])
        except (TypeError, ValueError):
            live_pid = 0
        if live_pid != os.getpid() and _has_live_pid(self._conn):
            raise RuntimeError(f"Journal is active in process {live_pid}: {self._db_path}")

    def _restore_live_owner_marker(self) -> None:
        """Mark this connection's process as the durable journal owner."""
        self._conn.execute(
            "INSERT OR REPLACE INTO session_state (key, value) VALUES ('live_pid', ?)",
            (str(os.getpid()),),
        )
        process_birth = self_birth_identity()
        if process_birth is not None:
            self._conn.execute(
                "INSERT OR REPLACE INTO session_state (key, value) VALUES ('live_pid_start', ?)",
                (process_birth,),
            )
        else:
            self._conn.execute("DELETE FROM session_state WHERE key = 'live_pid_start'")

    # ── Shared row decoder ─────────────────────────────────────────

    _row_to_record = staticmethod(_row_to_record)


def _begin_filesystem_artifact_epoch(root: Path, session_id: str, conn: Any) -> None:
    """Rotate managed artifact ownership after journal recovery completes."""
    try:
        rows = conn.execute(
            "SELECT input_ref AS ref FROM journal WHERE input_ref IS NOT NULL "
            "UNION SELECT output_ref AS ref FROM journal WHERE output_ref IS NOT NULL"
        ).fetchall()
        referenced_refs = {row[0] for row in rows if isinstance(row[0], str)}
        store = FilesystemArtifactStore(session_id, data_dir=root)
        try:
            store.begin_journal_epoch(referenced_refs)
        finally:
            store.close()
    except Exception:
        # Artifact capture is best-effort and must not prevent the journal from
        # starting. Managed markers remain conservative on failure, so a later
        # epoch can retry without blanket deletion.
        logger.warning(
            "Artifact journal-epoch startup failed for session %s",
            session_id,
            exc_info=True,
        )
