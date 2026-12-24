"""Local WAL-mode SQLite journal backend."""

from __future__ import annotations

import concurrent.futures
import heapq
import itertools
import json
import logging
import os
import sqlite3
import threading
import time
import weakref
from pathlib import Path
from typing import Any, ClassVar, Literal

from easycat._observability import observe_gauge, record_histogram
from easycat._session_id import validate_persistent_session_id
from easycat.redaction import RedactionPolicy, validate_redaction_policy
from easycat.runtime._crash_sweep_schedule import _sweep_crashed_journals_if_due
from easycat.runtime._journal_codec import (
    _JOURNAL_INSERT_SQL,
    _SQLITE_SCHEMA,
    _build_slice_where,
    _encode_journal_row,
    _ensure_index_backfill,
    _ensure_journal_schema,
    _insert_tag_index_rows,
    _journal_record_for_append,
    _persist_degraded_marker,
    _row_to_record,
)
from easycat.runtime._journal_lock import journal_file_claim
from easycat.runtime._private_files import harden_sqlite_files, mkdir_private, touch_private_file
from easycat.runtime.artifacts import FilesystemArtifactStore
from easycat.runtime.crash_sweep import (
    _copy_journal_to_crash_dump,
    _has_live_pid,
    discard_crash_dump,
    reserve_crash_dump_paths,
    self_birth_identity,
    snapshot_crash_dump_artifacts,
)
from easycat.runtime.journal import _validate_read_limit
from easycat.runtime.journal_retention import run_retention, validate_retention_mode
from easycat.runtime.records import ErrorInfo, JournalRecord, JournalRecordKind, TimingInfo

logger = logging.getLogger(__name__)

# One live writer per journal path in this process.
_LIVE_JOURNALS_LOCK = threading.Lock()
_LIVE_JOURNALS: weakref.WeakValueDictionary[tuple[int, Path], SqliteJournal] = (
    weakref.WeakValueDictionary()
)


def _current_timing() -> TimingInfo:
    return TimingInfo(
        wall_ns=time.time_ns(),
        mono_ns=time.monotonic_ns(),
        cpu_ns=time.process_time_ns(),
    )


class _SqliteBatchCommitCoordinator:
    """Schedule elapsed-time SQLite batch commits with bounded isolation.

    One coordinator maintains the deadline heap while a small worker pool runs
    due commits. A stalled filesystem operation can occupy one worker without
    delaying every other journal. Heap entries carry a journal generation, so
    stale deadlines become cheap no-ops after a count/turn/lifecycle boundary
    commits the transaction first.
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


class SqliteJournal:
    """WAL-mode SQLite journal backend.

    - ``PRAGMA synchronous=NORMAL`` — writes go to the kernel page cache,
      application-crash durable without fsync on the hot path.
    - Appends share a transaction for at most 100 ms or 100 records; turn
      boundaries and lifecycle flushes commit immediately.
    - ``PRAGMA wal_autocheckpoint=1000`` — committed WAL pages are folded
      back into the database throughout long-running sessions.
    - Single-writer discipline via ``threading.Lock``.
    - Eager file-open warmup so the first turn doesn't pay cold-PRAGMA cost.
    """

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

        # The claim is deliberately acquired before a session opens its
        # SQLite connection and held until ``live_pid`` is committed below.
        # A crash/retention sweep uses the same claim for final revalidation
        # and removal, preventing it from unlinking a just-opened database.
        with journal_file_claim(self._db_path, blocking=True) as claimed:
            assert claimed
            # Sweep crashed-but-unswept prior journals (different session ids
            # whose process died without a clean close) before we open our own
            # file. The same-id recovery path below only fires when *this*
            # session's id is reused; orphaned ids never reopen, so the sweep
            # is what promotes them to crash-dumps/. Best-effort: never block
            # or fail journal startup.
            _sweep_crashed_journals_if_due(root, skip=self._db_path)

            touch_private_file(self._db_path)

            # ── Check for prior unclean shutdown ─────────────────
            existed = self._db_path.exists()

            # Eager warmup — open DB and apply PRAGMAs now.
            self._conn = self._open_connection()
            self._conn.executescript(_SQLITE_SCHEMA)
            _ensure_journal_schema(self._conn)

            try:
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
            # ``close()`` closes admission before it acquires the connection
            # lock. Keep the path claim exclusive until teardown releases the
            # registry entry; otherwise a replacement can open beside the
            # still-live connection and inherit a stale transaction snapshot.
            # ``_closed`` without ``_closing`` represents an abandoned/crashed
            # connection and remains eligible for the existing recovery path.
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
        # After reconcile the live table is empty (prior rows were promoted
        # or truncated), so the pre-v2 backfill only stamps the version.
        _ensure_index_backfill(self._conn)

        # Clear prior-session state markers (we're starting a new session).
        self._conn.execute("DELETE FROM session_state WHERE key IN ('clean_close', 'degraded')")

        # Stamp our PID and process-birth identity as liveness markers
        # (committed so a separate crash-sweep connection can read them).
        # An idle WAL journal between turns holds no write lock, so the
        # orphan sweep cannot tell "live but idle" from "crashed" by lock
        # alone. The birth identity distinguishes this process from a later
        # process that reuses its PID, even after a reboot.
        self._restore_live_owner_marker()
        self._conn.commit()

        # Recover sequence counter from any existing records.  Both the
        # crash-recovery and clean-reuse paths truncate the journal table
        # above, so for a reused session_id this leaves ``_seq`` at 0 and the
        # first real append starts at sequence=1. The out-of-band degraded
        # marker (sequence -1) is excluded so it can never seed the counter.
        row = self._conn.execute(
            "SELECT MAX(sequence) FROM journal WHERE sequence >= 0"
        ).fetchone()
        if row and row[0] is not None:
            self._seq = row[0]

        # Start a transaction for batched writes.
        self._conn.execute("BEGIN")

        # Emit recovery marker at sequence=0 if we detected unclean shutdown.
        if self._recovered:
            self._insert_recovery_marker(session_id, prior_count)
            self._pending_records = 1
            self._schedule_batch_commit_locked()

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self._db_path),
            check_same_thread=False,
            isolation_level=None,  # autocommit for PRAGMAs
        )
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute(f"PRAGMA wal_autocheckpoint={self._wal_autocheckpoint_pages}")
        harden_sqlite_files(self._db_path)
        return conn

    def _reconcile_prior_session(self, session_id: str) -> int:
        """Handle a pre-existing DB file: crash recovery or clean reuse.

        Detects unclean shutdown (file existed but ``clean_close`` marker
        absent) and promotes the prior records to a crash dump; a cleanly
        closed prior session is simply truncated.  Returns the prior
        record count for the recovery marker.
        """
        row = self._conn.execute(
            "SELECT value FROM session_state WHERE key = 'clean_close'"
        ).fetchone()
        prior_count_row = self._conn.execute("SELECT COUNT(*) FROM journal").fetchone()
        prior_count = prior_count_row[0] if prior_count_row else 0

        if row is None and prior_count > 0:
            # Unclean shutdown from a previous session — promote to crash-dump.
            self._promote_crash_dump(session_id, prior_count)

        if row is not None and prior_count > 0:
            # Clean reuse — prior session closed normally. Truncate stale
            # records so the new session starts with an empty journal.
            self._conn.execute("DELETE FROM journal")
            self._conn.execute("DELETE FROM journal_tags")
        return prior_count

    def _promote_crash_dump(self, session_id: str, prior_count: int) -> None:
        """Copy the unclean prior journal to ``crash-dumps/`` and start fresh."""
        # Capture the prior session's id before we truncate so it can be
        # recorded on the recovery marker (see ``original_session_id``).
        prior_session_row = self._conn.execute(
            "SELECT session_id FROM journal ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
        self._original_session_id = prior_session_row[0] if prior_session_row else session_id

        # Copy rather than move so we can keep writing to the current path.
        # Hold the lock across the close→copy→reopen sequence so no
        # concurrent append() can use the connection while it's closed.
        with self._lock:
            try:
                crash_path, artifact_root = reserve_crash_dump_paths(self._root, session_id)
                # Close our live connection so the shared file-level promoter
                # can checkpoint+copy the on-disk database (the same core the
                # orphan sweep uses), then reopen.  Checkpointing folds any
                # WAL-only pages into the main DB before the byte copy.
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
                # The prior session's records are now safely preserved
                # in the crash dump.  Truncate the live journal so the
                # new session starts fresh at sequence=1 (the documented
                # contract) instead of continuing the prior counter and
                # interleaving prior-session rows under the same id.
                self._conn.execute("DELETE FROM journal")
                self._conn.execute("DELETE FROM journal_tags")
                # Only now — after the crash dump was copied AND the live
                # journal truncated — is the recovery fully successful.
                # Setting the flag here (rather than before the copy)
                # guarantees the seq=0 recovery marker is emitted only on
                # a consistent "started fresh at sequence=1" state.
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
        # The copy or a PRAGMA may have failed after we closed the
        # connection (close happens before copy).  Reopen it so the
        # rest of __init__ does not run against a closed handle, and
        # truncate the prior-session rows directly: _recovered stays
        # False (no recovery marker), but the new session must still
        # start fresh rather than interleave prior-session records.
        try:
            self._conn.close()
        except sqlite3.Error:
            pass
        self._conn = self._open_connection()
        try:
            self._conn.execute("DELETE FROM journal")
            self._conn.execute("DELETE FROM journal_tags")
        except sqlite3.Error:
            logger.warning(
                "Failed to truncate live journal after crash-dump failure for session %s",
                session_id,
                exc_info=True,
            )

    def _insert_recovery_marker(self, session_id: str, prior_count: int) -> None:
        now = TimingInfo(
            wall_ns=time.time_ns(),
            mono_ns=time.monotonic_ns(),
            cpu_ns=time.process_time_ns(),
        )
        self._conn.execute(
            "INSERT OR REPLACE INTO journal "
            "(sequence, session_id, kind, name, wall_ns, mono_ns, data, tags) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                0,
                session_id,
                JournalRecordKind.RECOVERY.value,
                "recovered_session",
                now.wall_ns,
                now.mono_ns,
                json.dumps(
                    {
                        "recovered_record_count": prior_count,
                        "original_session_id": self._original_session_id,
                    }
                ),
                "",
            ),
        )

    # ── ExecutionJournal interface ────────────────────────────────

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
            # before a concurrent writer acquires its connection lock.
            # ``_do_append`` rechecks its state under that lock and returns
            # this normal drop sentinel rather than attempting a write against
            # a closed connection (which must not degrade a cleanly shut-down
            # journal).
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
        return [_row_to_record(r) for r in rows]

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
            # A live journal always has the ``journal_tags`` junction (created +
            # backfilled on open), so tag filters use the index rather than a
            # comma-string scan.
            use_tag_index=True,
        )
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM journal{where} ORDER BY sequence", params
            ).fetchall()
        return [_row_to_record(r) for r in rows]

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
        return [_row_to_record(r) for r in rows]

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
                    try:
                        self._commit_transaction_locked(reopen=False)
                    except (sqlite3.OperationalError, sqlite3.ProgrammingError):
                        pass  # no active transaction or already closed
                    self._harden_files_on_close()
                    try:
                        self._conn.execute(
                            "INSERT OR REPLACE INTO session_state "
                            "(key, value) VALUES ('clean_close', '1')"
                        )
                        # Drop the liveness marker: the process is shutting down, so
                        # the journal is no longer "live" for the crash sweep.
                        self._conn.execute(
                            "DELETE FROM session_state WHERE key IN ('live_pid', 'live_pid_start')"
                        )
                        self._clean_close_marked = True
                    except (sqlite3.OperationalError, sqlite3.ProgrammingError):
                        pass
                    try:
                        self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    except (sqlite3.OperationalError, sqlite3.ProgrammingError):
                        logger.debug("WAL checkpoint skipped on close", exc_info=True)
                    self._harden_files_on_close()
                finally:
                    try:
                        self._conn.close()
                    except sqlite3.Error:
                        logger.debug("SQLite connection close failed", exc_info=True)
        finally:
            # A permission-hardening failure is diagnostic, not permission to
            # leave an open connection and an unretryable process-local claim.
            self._release_live_journal()
        # Run retention opportunistically — never block a turn.
        try:
            run_retention(self._root, mode=self._retention_mode, skip=self._db_path)
        except Exception:
            logger.debug("Retention sweep failed", exc_info=True)

    def _harden_files_on_close(self) -> None:
        try:
            harden_sqlite_files(self._db_path)
        except OSError:
            logger.warning("Failed to harden SQLite journal files during close", exc_info=True)

    def flush(self) -> None:
        """Commit the current transaction and start a new one."""
        if self._closed:
            return
        with self._lock:
            try:
                self._commit_transaction_locked()
                harden_sqlite_files(self._db_path)
            except sqlite3.OperationalError:
                pass

    def finalize(self) -> None:
        """Write clean_close marker and checkpoint the WAL without closing the connection.

        Retention is intentionally deferred to ``close()`` so it never blocks
        a turn (see the comment in ``close()``).  The connection remains open
        and a new transaction is started so that subsequent ``append()`` calls
        (e.g. post-stop debug events) are still wrapped in a transaction.
        """
        if self._closed:
            return
        with self._lock:
            try:
                self._commit_transaction_locked(reopen=False)
                harden_sqlite_files(self._db_path)
            except (sqlite3.OperationalError, sqlite3.ProgrammingError):
                pass
            try:
                self._conn.execute(
                    "INSERT OR REPLACE INTO session_state (key, value) VALUES ('clean_close', '1')"
                )
                self._conn.execute(
                    "DELETE FROM session_state WHERE key IN ('live_pid', 'live_pid_start')"
                )
                self._conn.commit()
                self._clean_close_marked = True
            except (sqlite3.OperationalError, sqlite3.ProgrammingError):
                pass
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                harden_sqlite_files(self._db_path)
            except (sqlite3.OperationalError, sqlite3.ProgrammingError):
                logger.debug("WAL checkpoint skipped on finalize", exc_info=True)
            # Restart a transaction so subsequent appends are batched.
            try:
                self._conn.execute("BEGIN")
                self._reset_batch_state_locked()
            except (sqlite3.OperationalError, sqlite3.ProgrammingError):
                pass

    # ── Internals ─────────────────────────────────────────────────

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
        timing = _current_timing()

        with self._lock:
            if self._closed or self._degraded:
                return -1
            clear_clean_close = self._clean_close_marked
            previous_seq = self._seq
            if clear_clean_close:
                self._conn.execute("SAVEPOINT post_finalize_append")
            # The savepoint only buys multi-statement atomicity (row INSERT +
            # tag-index INSERTs); a lone INSERT is already statement-atomic,
            # so skip the two extra statements per untagged hot-path append.
            append_savepoint_open = bool(tags)
            if append_savepoint_open:
                self._conn.execute("SAVEPOINT journal_append")
            try:
                if clear_clean_close:
                    self._clear_clean_close_marker_before_write()
                self._seq = previous_seq + 1
                seq = self._seq
                self._insert_record_locked(
                    sequence=seq,
                    timing=timing,
                    kind=kind,
                    name=name,
                    session_id=session_id,
                    turn_id=turn_id,
                    data=data,
                    error=error,
                    tags=tags,
                    input_ref=input_ref,
                    output_ref=output_ref,
                )
                if append_savepoint_open:
                    self._conn.execute("RELEASE SAVEPOINT journal_append")
                    append_savepoint_open = False
            except Exception:
                self._seq = previous_seq
                try:
                    if append_savepoint_open:
                        try:
                            self._conn.execute("ROLLBACK TO SAVEPOINT journal_append")
                        finally:
                            self._conn.execute("RELEASE SAVEPOINT journal_append")
                finally:
                    if clear_clean_close:
                        try:
                            self._conn.execute("ROLLBACK TO SAVEPOINT post_finalize_append")
                        finally:
                            self._conn.execute("RELEASE SAVEPOINT post_finalize_append")
                raise
            self._finish_append_locked(name, post_finalize=clear_clean_close)
        return seq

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

    def _finish_append_locked(self, name: str, *, post_finalize: bool) -> None:
        if post_finalize:
            self._conn.execute("RELEASE SAVEPOINT post_finalize_append")
            self._clean_close_marked = False
        self._pending_records += 1
        if post_finalize:
            # Schedule deadline so the single post-finalize record becomes visible (gh 1035).
            self._schedule_batch_commit_locked()
            return
        if (
            name in self._commit_boundary_names
            or self._pending_records >= self._batch_commit_records
        ):
            self._commit_transaction_locked(recover_failed_batch=True)
            return
        self._schedule_batch_commit_locked()

    def _schedule_batch_commit_locked(self) -> None:
        if self._batch_deadline is not None or self._closed:
            return
        self._batch_generation += 1
        generation = self._batch_generation
        deadline = time.monotonic() + self._batch_commit_interval_s
        self._batch_deadline = deadline
        _SqliteBatchCommitCoordinator.schedule(self, deadline, generation)

    def _commit_scheduled_batch(self, generation: int) -> None:
        """Commit a still-current elapsed-time batch on the coordinator thread."""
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
        """Commit the open transaction and invalidate any scheduled deadline."""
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
        """Execute COMMIT through a narrow seam used by failure-path tests."""
        self._conn.execute("COMMIT")

    def _recover_failed_batch_commit_locked(self, *, reopen: bool) -> None:
        """Rollback a failed batch before degraded-marker persistence."""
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

    def _clear_clean_close_marker_before_write(self) -> None:
        self._conn.execute("DELETE FROM session_state WHERE key = 'clean_close'")
        # finalize() removes the durable owner marker. A successful
        # post-finalize append reopens the journal, so restore the marker in
        # the same savepoint as the marker deletion and record insert. If the
        # append fails, rolling the savepoint back retains clean-close state.
        self._restore_live_owner_marker()

    def _enter_degraded(self, session_id: str, exc: Exception) -> None:
        self._degraded = True
        observe_gauge("easycat.journal.degraded", 1)
        logger.warning("Journal entered degraded mode: %s: %s", type(exc).__name__, exc)
        # After finalize() the journal is contractually "cleanly closed": a
        # failed post-finalize append must leave no durable trace (the
        # SAVEPOINT in _do_append already rolled its write back, restoring the
        # clean_close marker).  Persisting a degraded marker here would both
        # add a spurious journal row and COMMIT, defeating that rollback and
        # making a crash-after-finalize DB look uncleanly closed.  Skip it.
        if self._clean_close_marked or not self._degraded_marker_safe:
            return
        with self._lock:
            _persist_degraded_marker(self._conn, session_id, exc)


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
