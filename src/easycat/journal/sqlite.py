"""The journal that is kept on disk, in one SQLite file per session.

Below the data folder (``EASYCAT_DATA_DIR``, normally ``.easycat``)::

    journals/<session_id>.sqlite       a session that runs, or that ended cleanly
    artifacts/<session_id>/            its audio, see ``artifacts``
    crash-dumps/<session_id>.sqlite    a session whose process died, see ``crash_sweep``
    archive/<session_id>.tar.gz        an old session, see ``retention``

Records are committed in batches: after 100 ms or 100 records, and at once at the start and
the end of a turn and in ``flush()``, ``finalize()`` and ``close()``. A process that dies,
even by SIGKILL, loses at most the batch that was open. There is no ``fsync`` while a call
runs, so a power cut can lose the last seconds before it.
"""

from __future__ import annotations

import concurrent.futures
import heapq
import itertools
import logging
import os
import sqlite3
import threading
import time
import weakref
from dataclasses import replace
from pathlib import Path
from typing import Any, ClassVar, Literal

from easycat._internal.private_files import harden_sqlite_files, mkdir_private, touch_private_file
from easycat._internal.session_id import validate_persistent_session_id
from easycat._internal.telemetry import observe_gauge
from easycat.journal._crash_sweep_schedule import _sweep_crashed_journals_if_due
from easycat.journal._lock import journal_file_claim
from easycat.journal.artifacts import FilesystemArtifactStore
from easycat.journal.base import WritableJournal
from easycat.journal.codec import (
    _SQLITE_SCHEMA,
    SqlJournalQueries,
    has_current_journal,
    insert_record,
    persist_degraded_marker,
)
from easycat.journal.crash_sweep import (
    _copy_journal_to_crash_dump,
    _has_live_pid,
    discard_crash_dump,
    reserve_crash_dump_paths,
    self_birth_identity,
    snapshot_crash_dump_artifacts,
)
from easycat.journal.records import JournalRecord, RecoveredSessionMarker, TimingInfo
from easycat.journal.retention import run_retention, validate_retention_mode
from easycat.redaction import RedactionPolicy, validate_redaction_policy

logger = logging.getLogger(__name__)

# One live writer per journal path in this process.
_LIVE_JOURNALS_LOCK = threading.Lock()
_LIVE_JOURNALS: weakref.WeakValueDictionary[tuple[int, Path], SqliteJournal] = (
    weakref.WeakValueDictionary()
)


class _SqliteBatchCommitCoordinator:
    """Commit a batch of any journal when its time is up.

    One thread waits for the deadlines, and a few workers commit, so that a stalled disk does
    not delay every other journal. A deadline carries the number of its batch, and does nothing
    when that batch has been committed in the meantime.
    """

    _condition = threading.Condition()
    _deadlines: ClassVar[list[tuple[float, int, weakref.ReferenceType[Any], int]]] = []
    _counter = itertools.count()
    _thread: threading.Thread | None = None
    _executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=4,
        thread_name_prefix="easycat-sqlite-journal-commit",
    )

    @classmethod
    def schedule(cls, journal: SqliteJournal, deadline: float, generation: int) -> None:
        with cls._condition:
            heapq.heappush(
                cls._deadlines,
                (deadline, next(cls._counter), weakref.ref(journal), generation),
            )
            if cls._thread is None:
                cls._thread = threading.Thread(
                    target=cls._run,
                    daemon=True,
                    name="easycat-sqlite-journal-commit",
                )
                cls._thread.start()
            cls._condition.notify()

    @classmethod
    def _run(cls) -> None:
        while True:
            with cls._condition:
                while True:
                    if not cls._deadlines:
                        cls._thread = None
                        return
                    deadline, _order, journal_ref, generation = cls._deadlines[0]
                    remaining = deadline - time.monotonic()
                    if remaining > 0:
                        cls._condition.wait(timeout=remaining)
                        continue
                    heapq.heappop(cls._deadlines)
                    break
            journal = journal_ref()
            if journal is not None:
                cls._executor.submit(journal._commit_scheduled_batch, generation)


class SqliteJournal(SqlJournalQueries, WritableJournal):
    """A journal in a SQLite file. One live journal per file; any thread may append."""

    writes_block = True
    _batch_commit_interval_s = 0.1
    _batch_commit_records = 100
    _wal_autocheckpoint_pages = 1000
    _commit_boundary_names = frozenset({"turn_started", "turn_ended"})

    def __init__(
        self,
        session_id: str,
        *,
        data_dir: str | Path | None = None,
        retention_mode: Literal["archive", "delete"] = "archive",
        redaction: RedactionPolicy = "secrets",
    ) -> None:
        validate_persistent_session_id(session_id)
        self._redaction = validate_redaction_policy(redaction)
        # Validate here, not only in run_retention: close() swallows its errors.
        self._retention_mode = validate_retention_mode(retention_mode)
        root = Path(data_dir) if data_dir else Path(os.environ.get("EASYCAT_DATA_DIR", ".easycat"))
        self._root = root
        journals_dir = root / "journals"
        mkdir_private(journals_dir)
        self._db_path = journals_dir / f"{session_id}.sqlite"
        self._session_id = session_id
        self._lock = threading.Lock()
        self._seq = 0
        self._degraded = False
        self._closed = False
        self._closing = False
        self._recovered = False
        self._original_session_id = session_id
        self._clean_close_marked = False
        self._degraded_marker_safe = True
        self._pending_records = 0
        self._batch_generation = 0
        self._batch_deadline: float | None = None

        # Held from before the file is opened until ``live_pid`` is committed. The crash sweep
        # and retention take the same claim before they remove a file, so they cannot remove
        # this one while it opens.
        with journal_file_claim(self._db_path, blocking=True) as claimed:
            assert claimed
            # Sessions that crashed under another id are never opened again. This moves them
            # to crash-dumps/. It does not fail or block the start.
            _sweep_crashed_journals_if_due(root, skip=self._db_path)

            touch_private_file(self._db_path)
            existed = self._db_path.exists()
            self._conn = self._open_connection()

            try:
                if not has_current_journal(self._conn, self._db_path):
                    self._conn.executescript(_SQLITE_SCHEMA)
                self._claim_live_journal()
                self._initialize_live_journal(session_id, existed=existed)
                _begin_filesystem_artifact_epoch(root, session_id, self._conn)
            except BaseException:
                self._release_live_journal()
                self._conn.close()
                raise

    # ── Startup phases ────────────────────────────────────────────

    def _claim_live_journal(self) -> None:
        """Reject a second live writer for this process/path identity."""
        key = (os.getpid(), self._db_path.absolute())
        with _LIVE_JOURNALS_LOCK:
            current = _LIVE_JOURNALS.get(key)
            # While ``close()`` runs, the old connection still has its transaction, so a new
            # journal has to wait. ``_closed`` without ``_closing`` is a journal that crashed.
            if current is not None and (not current._closed or current._closing):
                raise RuntimeError(f"Journal is already active: {self._db_path}")

            self._reject_foreign_live_owner()
            _LIVE_JOURNALS[key] = self

    def _release_live_journal(self) -> None:
        key = (os.getpid(), self._db_path.absolute())
        with _LIVE_JOURNALS_LOCK:
            if _LIVE_JOURNALS.get(key) is self:
                _LIVE_JOURNALS.pop(key, None)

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

    def _initialize_live_journal(self, session_id: str, *, existed: bool) -> None:
        prior_count = self._reconcile_prior_session(session_id) if existed else 0

        self._conn.execute("DELETE FROM session_state WHERE key IN ('clean_close', 'degraded')")

        # Committed, so that the crash sweep of another process sees it. Between turns the file
        # has no lock, and without this it would look like a crashed session.
        self._restore_live_owner_marker()
        self._conn.commit()

        # A reused session id normally has no records left here, so the first record gets
        # number 1. The degraded marker has number -1 and does not count.
        row = self._conn.execute(
            "SELECT MAX(sequence) FROM journal WHERE sequence >= 0"
        ).fetchone()
        if row and row[0] is not None:
            self._seq = row[0]

        self._conn.execute("BEGIN")
        if self._recovered:
            marker = RecoveredSessionMarker(
                sequence=0,
                session_id=session_id,
                timing=TimingInfo.now(),
                data={
                    "recovered_record_count": prior_count,
                    "original_session_id": self._original_session_id,
                },
            )
            insert_record(self._conn, marker, replace=True)
            self._pending_records = 1
            self._schedule_batch_commit_locked()

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self._db_path),
            check_same_thread=False,
            isolation_level=None,  # this class runs BEGIN and COMMIT itself
        )
        conn.execute("PRAGMA journal_mode=WAL")
        # Without fsync at every commit. The next one keeps the WAL file small in a long call.
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute(f"PRAGMA wal_autocheckpoint={self._wal_autocheckpoint_pages}")
        harden_sqlite_files(self._db_path)
        return conn

    def _reconcile_prior_session(self, session_id: str) -> int:
        """Clear out an earlier session with this id, and return how many records it had.

        Without a ``clean_close`` marker it crashed, and its records go to ``crash-dumps/``.
        """
        row = self._conn.execute(
            "SELECT value FROM session_state WHERE key = 'clean_close'"
        ).fetchone()
        prior_count_row = self._conn.execute("SELECT COUNT(*) FROM journal").fetchone()
        prior_count = prior_count_row[0] if prior_count_row else 0

        if row is None and prior_count > 0:
            self._promote_crash_dump(session_id, prior_count)

        if row is not None and prior_count > 0:
            self._conn.execute("DELETE FROM journal")
        return prior_count

    def _promote_crash_dump(self, session_id: str, prior_count: int) -> None:
        """Copy the crashed journal to ``crash-dumps/`` and empty this one."""
        prior_session_row = self._conn.execute(
            "SELECT session_id FROM journal ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
        self._original_session_id = prior_session_row[0] if prior_session_row else session_id

        with self._lock:
            try:
                crash_path, artifact_root = reserve_crash_dump_paths(self._root, session_id)
                # The copy works on the file, so the connection has to be closed for it.
                self._conn.close()
                try:
                    _copy_journal_to_crash_dump(self._db_path, crash_path)
                    if not snapshot_crash_dump_artifacts(
                        self._root,
                        self._db_path,
                        artifact_root,
                    ):
                        discard_crash_dump(crash_path, artifact_root)
                        self._conn = self._open_connection()
                        raise RuntimeError(
                            "Crash artifact snapshot was incomplete; "
                            "refusing to truncate the source journal"
                        )
                except (OSError, sqlite3.Error):
                    discard_crash_dump(crash_path, artifact_root)
                    raise
                self._conn = self._open_connection()
                self._conn.execute("DELETE FROM journal")
                # Last, because it writes the recovery marker: "there is a dump, and this
                # journal starts at record 1".
                self._recovered = True
                logger.info(
                    "Recovered unclean journal for session %s (%d records) → %s",
                    session_id,
                    prior_count,
                    crash_path,
                )
            except (OSError, sqlite3.Error):
                logger.warning(
                    "Failed to promote crash dump for session %s",
                    session_id,
                    exc_info=True,
                )
                self._reopen_after_failed_crash_dump(session_id)

    def _reopen_after_failed_crash_dump(self, session_id: str) -> None:
        # The connection can be closed at this point. The new session starts with an empty
        # journal even so, because records of two sessions must not mix.
        try:
            self._conn.close()
        except sqlite3.Error:
            pass
        self._conn = self._open_connection()
        try:
            self._conn.execute("DELETE FROM journal")
        except sqlite3.Error:
            logger.warning(
                "Failed to truncate live journal after crash-dump failure for session %s",
                session_id,
                exc_info=True,
            )

    # ── ExecutionJournal interface ────────────────────────────────

    def _rows(self, sql: str, params: list[Any]) -> list[tuple[Any, ...]]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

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

    def close(self) -> None:
        if self._closed:
            return
        self._closing = True
        self._closed = True
        try:
            with self._lock:
                try:
                    self._mark_clean_close_locked()
                finally:
                    try:
                        self._conn.close()
                    except sqlite3.Error:
                        logger.debug("SQLite connection close failed", exc_info=True)
        finally:
            self._release_live_journal()
        # Here and not in finalize(), because it takes time and a turn must not wait for it.
        try:
            run_retention(self._root, mode=self._retention_mode, skip=self._db_path)
        except Exception:
            logger.debug("Retention sweep failed", exc_info=True)

    def _harden_files(self) -> None:
        """Make the files private. Some file systems refuse, and the journal still works there."""
        try:
            harden_sqlite_files(self._db_path)
        except OSError:
            logger.warning("Could not make the journal files private", exc_info=True)

    def flush(self) -> None:
        """Commit the current transaction and start a new one."""
        if self._closed:
            return
        with self._lock:
            try:
                self._commit_transaction_locked()
            except sqlite3.OperationalError:
                pass
            self._harden_files()

    def finalize(self) -> None:
        """Mark the journal as cleanly closed. It stays open for records that come late."""
        if self._closed:
            return
        with self._lock:
            self._mark_clean_close_locked()
            try:
                self._conn.execute("BEGIN")
                self._reset_batch_state_locked()
            except (sqlite3.OperationalError, sqlite3.ProgrammingError):
                pass

    # ── Internals ─────────────────────────────────────────────────

    def _mark_clean_close_locked(self) -> None:
        try:
            self._commit_transaction_locked(reopen=False)
        except (sqlite3.OperationalError, sqlite3.ProgrammingError):
            pass  # no open transaction, or the connection is closed
        self._harden_files()
        try:
            # Outside a transaction, so each statement is committed at once.
            self._conn.execute(
                "INSERT OR REPLACE INTO session_state (key, value) VALUES ('clean_close', '1')"
            )
            self._conn.execute(
                "DELETE FROM session_state WHERE key IN ('live_pid', 'live_pid_start')"
            )
            self._clean_close_marked = True
        except (sqlite3.OperationalError, sqlite3.ProgrammingError):
            pass
        try:
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except (sqlite3.OperationalError, sqlite3.ProgrammingError):
            logger.debug("WAL checkpoint skipped", exc_info=True)
        self._harden_files()

    def _do_append(self, record: JournalRecord) -> int:
        with self._lock:
            # A closed journal drops the record. That is not a failure.
            if self._closed or self._degraded:
                return -1
            record = replace(record, sequence=self._seq + 1)
            if self._clean_close_marked:
                self._insert_after_finalize_locked(record)
            else:
                insert_record(self._conn, record)
            self._seq = record.sequence
            self._pending_records += 1
            if (
                record.name in self._commit_boundary_names
                or self._pending_records >= self._batch_commit_records
            ):
                self._commit_transaction_locked(recover_failed_batch=True)
            else:
                self._schedule_batch_commit_locked()
        return record.sequence

    def _insert_after_finalize_locked(self, record: JournalRecord) -> None:
        """Write the first record after :meth:`finalize`, which makes the journal live again.

        When that fails, the file must still count as cleanly closed.
        """
        self._conn.execute("SAVEPOINT after_finalize")
        try:
            self._conn.execute("DELETE FROM session_state WHERE key = 'clean_close'")
            self._restore_live_owner_marker()
            insert_record(self._conn, record)
        except Exception:
            try:
                self._conn.execute("ROLLBACK TO SAVEPOINT after_finalize")
            finally:
                self._conn.execute("RELEASE SAVEPOINT after_finalize")
            raise
        self._conn.execute("RELEASE SAVEPOINT after_finalize")
        self._clean_close_marked = False

    def _schedule_batch_commit_locked(self) -> None:
        if self._batch_deadline is not None or self._closed:
            return
        self._batch_generation += 1
        generation = self._batch_generation
        deadline = time.monotonic() + self._batch_commit_interval_s
        self._batch_deadline = deadline
        _SqliteBatchCommitCoordinator.schedule(self, deadline, generation)

    def _commit_scheduled_batch(self, generation: int) -> None:
        """Commit the batch with this number, unless that has been done already."""
        exc: Exception | None = None
        with self._lock:
            if (
                self._closed
                or self._degraded
                or generation != self._batch_generation
                or self._batch_deadline is None
                or self._pending_records == 0
            ):
                return
            try:
                self._commit_transaction_locked(recover_failed_batch=True)
            except Exception as commit_exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
                exc = commit_exc
        if exc is not None:
            self._enter_degraded(self._session_id, exc)

    def _commit_transaction_locked(
        self,
        *,
        reopen: bool = True,
        recover_failed_batch: bool = False,
    ) -> None:
        try:
            self._execute_commit_locked()
        except Exception:
            if recover_failed_batch:
                self._recover_failed_batch_commit_locked(reopen=reopen)
            raise
        self._reset_batch_state_locked()
        if reopen:
            self._conn.execute("BEGIN")

    def _execute_commit_locked(self) -> None:
        """Run COMMIT. A method of its own, so that a test can make it fail."""
        self._conn.execute("COMMIT")

    def _recover_failed_batch_commit_locked(self, *, reopen: bool) -> None:
        """Roll back, so that the degraded marker can be written without the failed batch."""
        rollback_succeeded = False
        try:
            self._conn.execute("ROLLBACK")
            rollback_succeeded = True
        except sqlite3.Error:
            logger.debug("Failed to roll back journal batch after COMMIT error", exc_info=True)
        self._reset_batch_state_locked()
        self._degraded_marker_safe = rollback_succeeded
        if not rollback_succeeded:
            return
        try:
            row = self._conn.execute(
                "SELECT MAX(sequence) FROM journal WHERE sequence >= 0"
            ).fetchone()
            self._seq = int(row[0]) if row and row[0] is not None else 0
            if reopen:
                self._conn.execute("BEGIN")
        except sqlite3.Error:
            self._degraded_marker_safe = False
            logger.debug("Failed to restore journal after batch rollback", exc_info=True)

    def _reset_batch_state_locked(self) -> None:
        self._pending_records = 0
        self._batch_deadline = None
        self._batch_generation += 1

    def _enter_degraded(self, session_id: str, exc: Exception) -> None:
        self._degraded = True
        observe_gauge("easycat.journal.degraded", 1)
        logger.warning("Journal entered degraded mode: %s: %s", type(exc).__name__, exc)
        # After finalize() the file counts as cleanly closed, and a failed append must not
        # change that. A marker would.
        if self._clean_close_marked or not self._degraded_marker_safe:
            return
        with self._lock:
            persist_degraded_marker(self._conn, session_id, exc)


def _begin_filesystem_artifact_epoch(root: Path, session_id: str, conn: Any) -> None:
    """Delete the artifacts of an earlier session with this id that no record refers to."""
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
        # The journal has to start without audio too. The next session with this id tries again.
        logger.warning(
            "Artifact journal-epoch startup failed for session %s",
            session_id,
            exc_info=True,
        )
