"""libSQL embedded-replica journal backend."""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Any

from easycat._numeric import is_finite_number
from easycat._observability import observe_gauge
from easycat._session_id import validate_persistent_session_id
from easycat.runtime._journal_codec import (
    _SQLITE_SCHEMA,
    _ensure_index_backfill,
    _ensure_journal_schema,
    _persist_degraded_marker,
)
from easycat.runtime._journal_lock import journal_file_claim
from easycat.runtime._private_files import harden_sqlite_files, mkdir_private, touch_private_file
from easycat.runtime.journal_sql import (
    _LIVE_JOURNALS,
    _LIVE_JOURNALS_LOCK,
    _PENDING_LIBSQL_CLOSES,
    _begin_filesystem_artifact_epoch,
    _current_timing,
    _SqlJournalBase,
)
from easycat.runtime.records import ErrorInfo, JournalRecordKind
from easycat.teardown_budgets import JOURNAL_LIBSQL_SYNC_THREAD_JOIN_TIMEOUT_S
from easycat.validation.redaction import RedactionPolicy, validate_redaction_policy

logger = logging.getLogger(__name__)


def _resolve_libsql_sync_interval(sync_interval_s: object | None) -> float:
    """Return a finite positive sync interval from config or the environment."""
    value = sync_interval_s
    if value is None:
        raw = os.environ.get("EASYCAT_JOURNAL_LIBSQL_SYNC_INTERVAL_S", "10")
        try:
            value = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("sync_interval_s must be a finite positive number") from exc
    if not is_finite_number(value) or value <= 0:
        raise ValueError("sync_interval_s must be a finite positive number")
    return float(value)


class LibsqlJournal(_SqlJournalBase):
    """Journal backend using the libSQL embedded-replica SDK.

    Reads are local; appends commit locally and sync to the remote
    primary asynchronously every ``sync_interval_s`` seconds (default 10,
    configurable via ``EASYCAT_JOURNAL_LIBSQL_SYNC_INTERVAL_S``).

    If the ``libsql_experimental`` SDK is not installed, logs a warning
    and raises ``ImportError`` — the factory catches this and falls back
    to ``SqliteJournal``.
    """

    writes_block = True

    def __init__(
        self,
        session_id: str,
        *,
        data_dir: str | Path | None = None,
        sync_url: str | None = None,
        auth_token: str | None = None,
        sync_interval_s: float | None = None,
        redaction: RedactionPolicy = "secrets",
    ) -> None:
        validate_persistent_session_id(session_id)
        self._redaction = validate_redaction_policy(redaction)
        import libsql_experimental as libsql

        self._libsql = libsql
        self._sync_interval = _resolve_libsql_sync_interval(sync_interval_s)

        root = Path(data_dir) if data_dir else Path(os.environ.get("EASYCAT_DATA_DIR", ".easycat"))
        journals_dir = root / "journals"
        mkdir_private(journals_dir)
        self._db_path = journals_dir / f"{session_id}.sqlite"
        self._lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._degraded = False
        self._closed = False
        self._connection_closed = False
        self._finalize_requested = False
        # True while the durable file holds a committed ``clean_close`` marker
        # written by this instance. The next successful append clears it in
        # the same transaction (mirroring ``SqliteJournal``), so a crash after
        # a post-finalize write is not mistaken for a clean close on reuse.
        self._clean_close_marked = False
        self._finalize_thread: threading.Thread | None = None
        self._close_thread: threading.Thread | None = None

        url = sync_url or os.environ.get("EASYCAT_LIBSQL_URL", "")
        token = auth_token or os.environ.get("EASYCAT_LIBSQL_AUTH_TOKEN", "")

        connect_kwargs: dict[str, Any] = {"uri": str(self._db_path)}
        if url:
            connect_kwargs["sync_url"] = url
        if token:
            connect_kwargs["auth_token"] = token

        # A prior Session may already have been collected after swapping its
        # live journal for a read-only postmortem view. Service that retained
        # writer's bounded close retry before opening another SDK connection,
        # but reject this admission attempt because the path was still owned
        # when it began. A later attempt can proceed once physical close has
        # removed the process-global pending claim.
        if self._retry_pending_close_for_path():
            raise RuntimeError(f"Journal is already active: {self._db_path}")

        # Serialize startup until the durable live-owner marker is committed.
        # The local replica has the same sequence primary key as SqliteJournal,
        # so two live writers would otherwise begin from the same ``MAX`` and
        # permanently degrade the loser on its first duplicate insert.
        with journal_file_claim(self._db_path, blocking=True) as claimed:
            assert claimed
            touch_private_file(self._db_path)
            self._conn = libsql.connect(**connect_kwargs)
            harden_sqlite_files(self._db_path)
            try:
                self._initialize_live_replica(session_id)
                _begin_filesystem_artifact_epoch(root, session_id, self._conn)
            except BaseException:
                self._release_live_journal()
                self._conn.close()
                raise

        self._sync_stop = threading.Event()
        self._sync_thread: threading.Thread | None = None
        if url:
            self._sync_thread = threading.Thread(
                target=self._sync_loop,
                daemon=True,
                name="libsql-sync",
            )
            self._sync_thread.start()

        logger.info(
            "Journal: backend=libsql sync_interval=%.1fs path=%s",
            self._sync_interval,
            self._db_path,
        )

    def _initialize_live_replica(self, session_id: str) -> None:
        self._conn.executescript(_SQLITE_SCHEMA)
        _ensure_journal_schema(self._conn)
        self._claim_live_journal()

        # Handle session-id reuse: mirror only SqliteJournal's *clean-reuse*
        # truncation. libSQL does NOT implement crash recovery — there is no
        # crash-dump promotion, no RecoveredSessionMarker, and no _recovered
        # flag. An unclean reuse continues appending into the prior table with
        # a continued sequence counter. This divergence from the SqliteJournal
        # contract is documented in DURABILITY.md ("Backend support").
        row = self._conn.execute(
            "SELECT value FROM session_state WHERE key = 'clean_close'"
        ).fetchone()
        prior_count_row = self._conn.execute("SELECT COUNT(*) FROM journal").fetchone()
        prior_count = prior_count_row[0] if prior_count_row else 0

        truncated = row is not None and prior_count > 0
        if truncated:
            # Clean reuse — the prior (cleanly closed) journal is discarded,
            # so its persisted ``degraded`` marker would be stale. Clear both
            # the ``clean_close`` and ``degraded`` keys alongside truncation.
            self._conn.execute("DELETE FROM journal")
            self._conn.execute("DELETE FROM journal_tags")
            self._conn.execute(
                "DELETE FROM session_state WHERE key IN ('clean_close', 'degraded')"
            )
        else:
            # Unclean reuse — prior rows are retained (libSQL has no crash
            # recovery), including any ``JournalDegraded`` row. Only clear the
            # ``clean_close`` marker; preserve ``degraded`` so file/bundle
            # inspection stays consistent with the retained history.
            self._conn.execute("DELETE FROM session_state WHERE key = 'clean_close'")

        # Unclean reuse retains prior rows, so pre-v2 files must be backfilled
        # here (post-truncation) for stage/tag queries to see them.
        _ensure_index_backfill(self._conn)

        # Recover sequence counter from any remaining records. A retained
        # ``JournalDegraded`` marker sits at sequence -1; excluding it keeps
        # ``latest_sequence`` at 0 for a marker-only journal so the first real
        # append still starts at 1.
        row = self._conn.execute(
            "SELECT MAX(sequence) FROM journal WHERE sequence >= 0"
        ).fetchone()
        self._seq = row[0] if row and row[0] is not None else 0
        self._restore_live_owner_marker()
        self._conn.commit()

    def _claim_live_journal(self) -> None:
        """Reject a second live writer for this local replica path."""
        key = (os.getpid(), self._db_path.absolute())
        with _LIVE_JOURNALS_LOCK:
            current = _PENDING_LIBSQL_CLOSES.get(key) or _LIVE_JOURNALS.get(key)
            # ``close()`` marks the instance closed before it removes the
            # persisted owner marker. Keep the in-process claim exclusive
            # until teardown reaches ``_release_live_journal()``.
            if current is not None:
                raise RuntimeError(f"Journal is already active: {self._db_path}")

            self._reject_foreign_live_owner()
            _LIVE_JOURNALS[key] = self

    def _retry_pending_close_for_path(self) -> bool:
        """Retry a retained predecessor without opening a replacement connection."""
        key = (os.getpid(), self._db_path.absolute())
        with _LIVE_JOURNALS_LOCK:
            pending = _PENDING_LIBSQL_CLOSES.get(key)
        if pending is None:
            return False
        try:
            pending.close()
        except Exception:
            logger.warning("Pending libSQL close retry failed", exc_info=True)
        return True

    def _retain_pending_close(self) -> None:
        """Keep this journal alive until its SDK connection physically closes."""
        key = (os.getpid(), self._db_path.absolute())
        with _LIVE_JOURNALS_LOCK:
            pending = _PENDING_LIBSQL_CLOSES.get(key)
            if pending is not None and pending is not self:
                raise RuntimeError(f"Journal is already active: {self._db_path}")
            _PENDING_LIBSQL_CLOSES[key] = self

    def _release_live_journal(self) -> None:
        key = (os.getpid(), self._db_path.absolute())
        with _LIVE_JOURNALS_LOCK:
            if _LIVE_JOURNALS.get(key) is self:
                _LIVE_JOURNALS.pop(key, None)
            if _PENDING_LIBSQL_CLOSES.get(key) is self:
                _PENDING_LIBSQL_CLOSES.pop(key, None)

    # ── ExecutionJournal interface ───────────────────────────────
    # append(), read(), slice(), latest_sequence, degraded, db_path, and
    # _row_to_record are inherited from _SqlJournalBase.  Only the
    # sync-specific overrides live here.

    def flush(self) -> None:
        if self._closed:
            return
        try:
            with self._lock:
                self._conn.sync()
                # Re-harden at the flush (rotation) boundary: sidecars created
                # after open pick up private perms here rather than on every
                # append (see ``_do_append``).
                harden_sqlite_files(self._db_path)
        except Exception:
            logger.debug("libsql sync failed during flush", exc_info=True)

    def finalize(self) -> None:
        with self._lifecycle_lock:
            if self._closed:
                return
            self._finalize_requested = True
            worker = self._finalize_thread
            if worker is None or not worker.is_alive():
                worker = threading.Thread(
                    target=self._finalize_in_background,
                    daemon=True,
                    name="libsql-finalize",
                )
                self._finalize_thread = worker
                worker.start()
        worker.join(timeout=JOURNAL_LIBSQL_SYNC_THREAD_JOIN_TIMEOUT_S)
        if worker.is_alive():
            logger.warning(
                "libSQL finalize exceeded %.1fs; cleanup remains runtime-owned",
                JOURNAL_LIBSQL_SYNC_THREAD_JOIN_TIMEOUT_S,
            )

    def _finalize_in_background(self) -> None:
        with self._lock:
            if self._connection_closed:
                return
            try:
                self._conn.execute(
                    "INSERT OR REPLACE INTO session_state (key, value) VALUES ('clean_close', '1')"
                )
                self._conn.commit()
                self._clean_close_marked = True
                harden_sqlite_files(self._db_path)
            except Exception:
                logger.debug("libsql clean_close marker write failed", exc_info=True)
            try:
                self._conn.sync()
            except Exception:
                logger.debug("libsql sync failed during finalize", exc_info=True)

    def close(self) -> None:
        with self._lifecycle_lock:
            if not self._connection_closed:
                self._retain_pending_close()
            worker = self._close_thread
            if worker is None or (not worker.is_alive() and not self._connection_closed):
                self._closed = True
                self._sync_stop.set()
                worker = threading.Thread(
                    target=self._close_in_background,
                    daemon=True,
                    name="libsql-close",
                )
                self._close_thread = worker
                worker.start()
        worker.join(timeout=JOURNAL_LIBSQL_SYNC_THREAD_JOIN_TIMEOUT_S)
        if worker.is_alive():
            logger.warning(
                "libSQL close exceeded %.1fs; cleanup remains runtime-owned",
                JOURNAL_LIBSQL_SYNC_THREAD_JOIN_TIMEOUT_S,
            )

    @property
    def close_complete(self) -> bool:
        """Whether the SDK connection has confirmed physical closure."""
        return self._connection_closed

    def _close_in_background(self) -> None:
        """Finish close after every connection user has released the writer lock."""
        try:
            current = threading.current_thread()
            with self._lifecycle_lock:
                workers = (self._sync_thread, self._finalize_thread)
            for worker in workers:
                if worker is not None and worker is not current:
                    worker.join()

            # Serialize final mutation/sync/close with an append that started
            # just before admission closed. If an SDK call is stuck, only this
            # daemon owner waits; the public close boundary stays bounded.
            with self._lock:
                if self._connection_closed:
                    return
                if self._finalize_requested:
                    try:
                        self._conn.execute(
                            "INSERT OR REPLACE INTO session_state "
                            "(key, value) VALUES ('clean_close', '1')"
                        )
                        self._conn.commit()
                        self._clean_close_marked = True
                    except Exception:
                        logger.debug("libsql clean_close marker write failed", exc_info=True)
                try:
                    self._conn.execute(
                        "DELETE FROM session_state WHERE key IN ('live_pid', 'live_pid_start')"
                    )
                    self._conn.commit()
                except Exception:
                    logger.debug("libsql live-owner marker cleanup failed", exc_info=True)

                # Remove the local owner marker before the final remote sync.
                # Syncing first would publish the live marker and then close
                # with its deletion only committed to the local replica.
                try:
                    self._conn.sync()
                    harden_sqlite_files(self._db_path)
                except Exception:
                    logger.debug("libsql final sync failed on close", exc_info=True)

                if not self._close_connection_locked():
                    return
                self._connection_closed = True
        finally:
            if self._connection_closed:
                self._release_live_journal()

    def _close_connection_locked(self) -> bool:
        """Close the SDK connection, restoring ownership when close fails."""
        try:
            self._conn.close()
        except Exception:
            logger.warning(
                "libSQL connection close failed; cleanup remains retryable",
                exc_info=True,
            )
            self._restore_owner_after_close_failure_locked()
            return False
        return True

    def _restore_owner_after_close_failure_locked(self) -> None:
        # Closing can fail before the SDK releases the local replica. Restore
        # the marker removed above so another process cannot mistake that
        # still-owned connection for a cleanly released writer.
        try:
            self._restore_live_owner_marker()
            self._conn.commit()
        except Exception:
            logger.warning(
                "libSQL live-owner marker restoration failed after close error",
                exc_info=True,
            )
            return
        try:
            self._conn.sync()
        except Exception:
            logger.warning(
                "libSQL restored owner marker could not sync after close error",
                exc_info=True,
            )

    # ── Internals ────────────────────────────────────────────────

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
            self._seq = previous_seq + 1
            seq = self._seq
            try:
                if clear_clean_close:
                    # A durable post-finalize write reopens the journal: drop
                    # the clean_close marker in the same transaction as the
                    # row so a crash before close() reads as unclean reuse
                    # (prior rows retained) instead of clean-reuse truncation.
                    # A failed append rolls this deletion back with the row.
                    self._conn.execute("DELETE FROM session_state WHERE key = 'clean_close'")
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
                self._conn.commit()
            except Exception:
                self._seq = previous_seq
                try:
                    self._conn.rollback()
                except Exception:
                    logger.debug("libsql append rollback failed", exc_info=True)
                raise
            if clear_clean_close:
                self._clean_close_marked = False
            # NB: file-permission hardening is intentionally NOT done here.  It
            # is a stat+chmod over the DB and its WAL/SHM sidecars, so running
            # it on every append wastes syscalls on the hot path.  Hardening
            # happens once per open (``__init__``) and at each rotation boundary
            # (``flush``/``finalize``/``close``), mirroring ``SqliteJournal``.
        return seq

    def _sync_loop(self) -> None:
        """Background thread: periodically call ``conn.sync()``."""
        while not self._sync_stop.wait(timeout=self._sync_interval):
            try:
                with self._lock:
                    self._conn.sync()
            except Exception:
                logger.debug("libsql periodic sync failed", exc_info=True)

    def _enter_degraded(self, session_id: str, exc: Exception) -> None:
        self._degraded = True
        observe_gauge("easycat.journal.degraded", 1)
        logger.warning("Journal entered degraded mode: %s: %s", type(exc).__name__, exc)
        with self._lock:
            _persist_degraded_marker(self._conn, session_id, exc)
