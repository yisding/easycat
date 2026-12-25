"""ExecutionJournal protocol and the read-only JournalView query surface.

Backend implementations live in sibling modules:

- :mod:`easycat.journal.memory` — ``InMemoryRingBuffer``
- :mod:`easycat.journal.sqlite` — ``SqliteJournal``
- :mod:`easycat.journal.views` — ``ReadonlySqliteJournal`` /
  ``FrozenJournalSnapshot``
- :mod:`easycat.journal.retention` — ``run_retention``
"""

from __future__ import annotations

import asyncio
import collections
import time
from collections.abc import Iterable
from typing import Any, Protocol, runtime_checkable

from easycat._internal.telemetry import record_histogram
from easycat.journal.records import (
    BufferOverflow,
    ErrorInfo,
    JournalRecord,
    JournalRecordKind,
    TimingInfo,
)
from easycat.journal.sanitize import apply_write_filter
from easycat.redaction import RedactionPolicy

__all__ = [
    "ExecutionJournal",
    "JournalView",
    "append_journal_record_async",
]


def _validate_read_limit(limit: int | None) -> None:
    if limit is not None and limit < 0:
        raise ValueError("limit must be >= 0")


def _read_records(
    records: Iterable[JournalRecord],
    *,
    start: int = 0,
    limit: int | None = None,
) -> list[JournalRecord]:
    """Apply the in-memory journal read contract to a record snapshot."""
    _validate_read_limit(limit)
    out = [record for record in records if record.sequence >= start]
    if limit is not None:
        out = out[:limit]
    return out


def _slice_records(
    records: Iterable[JournalRecord],
    *,
    kind: JournalRecordKind | None = None,
    turn_id: str | None = None,
) -> list[JournalRecord]:
    """Return the records of *kind* and of the turn. None means all of them."""
    return [
        record
        for record in records
        if (kind is None or record.kind == kind) and (turn_id is None or record.turn_id == turn_id)
    ]


# ── Protocol ──────────────────────────────────────────────────────


@runtime_checkable
class ExecutionJournal(Protocol):
    """Append-only structured journal for session records."""

    def append(
        self,
        kind: JournalRecordKind,
        name: str,
        session_id: str,
        turn_id: str | None = None,
        data: dict[str, Any] | None = None,
        error: ErrorInfo | None = None,
        input_ref: str | None = None,
        output_ref: str | None = None,
    ) -> int:
        """Append a record. Returns the assigned sequence number.

        *input_ref* / *output_ref* are stable artifact-store refs (SHA-256
        hex).  The caller must ensure the referenced artifact has been
        committed **before** calling ``append`` — this is the atomicity
        contract that guarantees no durable record carries a dangling ref.

        Must never raise — failures trigger degraded mode.
        """
        ...

    def read(self, start: int = 0, limit: int | None = None) -> list[JournalRecord]:
        """Return records with ``sequence >= start``, up to *limit*."""
        ...

    def slice(
        self, *, kind: JournalRecordKind | None = None, turn_id: str | None = None
    ) -> list[JournalRecord]:
        """Return the records of *kind* and of the turn. None means all of them."""
        ...

    def close(self) -> None: ...

    def flush(self) -> None: ...

    def finalize(self) -> None:
        """Mark the session as cleanly closed without closing the backend.

        Writes the ``clean_close`` marker (for backends that support it)
        so that a subsequent session with the same id is not treated as
        crash recovery.  The backend remains readable — callers can still
        query records after this call.  ``close()`` is still required to
        release the underlying connection.
        """
        ...

    @property
    def latest_sequence(self) -> int: ...

    @property
    def degraded(self) -> bool: ...


class WritableJournal:
    """The part of ``append`` that the backends share. A backend writes the record."""

    _degraded: bool
    _redaction: RedactionPolicy

    def append(
        self,
        kind: JournalRecordKind,
        name: str,
        session_id: str,
        turn_id: str | None = None,
        data: dict[str, Any] | None = None,
        error: ErrorInfo | None = None,
        input_ref: str | None = None,
        output_ref: str | None = None,
    ) -> int:
        started = time.perf_counter()
        sequence = -1
        try:
            if not self._degraded:
                record = JournalRecord(
                    sequence=-1,
                    session_id=session_id,
                    kind=kind,
                    name=name,
                    timing=TimingInfo.now(),
                    turn_id=turn_id,
                    data=data or {},
                    error=error,
                    input_ref=input_ref,
                    output_ref=output_ref,
                )
                sequence = self._do_append(apply_write_filter(record, redaction=self._redaction))
        except Exception as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
            self._enter_degraded(session_id, exc)
        finally:
            record_histogram(
                "easycat.journal.append.latency",
                time.perf_counter() - started,
                {"easycat.result": "pass" if sequence >= 0 else "fail"},
            )
        return sequence

    def _do_append(self, record: JournalRecord) -> int:
        """Give the record its number and store it.

        Returns the number, or -1 when the journal was closed or failed in the meantime.
        """
        raise NotImplementedError

    def _enter_degraded(self, session_id: str, exc: Exception) -> None:
        """Stop writing, and leave a note about *exc* if that is possible."""
        raise NotImplementedError


class ReadOnlyJournal:
    """A journal that takes no more records."""

    def append(self, *_args: Any, **_kwargs: Any) -> int:
        return -1

    def close(self) -> None:
        pass

    def flush(self) -> None:
        pass

    def finalize(self) -> None:
        pass


async def append_journal_record_async(
    journal: ExecutionJournal,
    *,
    kind: JournalRecordKind,
    name: str,
    session_id: str,
    turn_id: str | None = None,
    data: dict[str, Any] | None = None,
    error: ErrorInfo | None = None,
    input_ref: str | None = None,
    output_ref: str | None = None,
) -> int:
    """Append without blocking the event loop for disk-backed journals.

    Persistent/custom backends declare ``writes_block = True`` when their
    synchronous ``append`` path can cross a syscall boundary. Those writes
    run in the loop's worker pool; in-memory journals stay inline because a
    thread hop costs more than their lock-and-deque append.
    """

    def _append() -> int:
        return journal.append(
            kind=kind,
            name=name,
            session_id=session_id,
            turn_id=turn_id,
            data=data,
            error=error,
            input_ref=input_ref,
            output_ref=output_ref,
        )

    if bool(getattr(journal, "writes_block", False)):
        worker = asyncio.create_task(asyncio.to_thread(_append))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            # Cancelling an asyncio wrapper cannot stop a synchronous worker.
            # Keep ownership until the append is finished so teardown cannot
            # close the backend while an untracked write is still in flight.
            while not worker.done():
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    continue
            try:
                worker.result()
            except BaseException:  # noqa: BLE001, S110 intentional boundary or best-effort cleanup
                # Cancellation remains the caller-visible outcome; retrieving
                # the result prevents a detached worker exception warning.
                pass
            raise
    return _append()


# ── JournalView (read-only surface) ──────────────────────────────


class JournalView:
    """Read-only view exposed as ``Session.journal``."""

    def __init__(self, journal: ExecutionJournal) -> None:
        self._journal = journal

    def read(self, start: int = 0, limit: int | None = None) -> list[JournalRecord]:
        _validate_read_limit(limit)
        return self._journal.read(start=start, limit=limit)

    def slice(
        self, *, kind: JournalRecordKind | None = None, turn_id: str | None = None
    ) -> list[JournalRecord]:
        """Return the records of *kind* and of the turn. None means all of them."""
        return self._journal.slice(kind=kind, turn_id=turn_id)

    def filter_by_turn(self, turn_id: str) -> list[JournalRecord]:
        """Return the records of a turn, as :meth:`RunBundle.filter_by_turn` does."""
        return self.slice(turn_id=turn_id)

    async def follow(
        self,
        *,
        from_sequence: int | None = None,
        poll_interval: float = 0.05,
        stop: asyncio.Event | None = None,
    ) -> collections.abc.AsyncIterator[JournalRecord]:
        """Yield new records as they are appended.

        *from_sequence* sets the starting cursor.  ``None`` (default) means
        start after the current ``latest_sequence`` — i.e. only future records.
        Pass ``0`` to replay the full history then live-tail.

        Polls ``latest_sequence`` on *poll_interval* seconds.

        **Lossiness on bounded buffers:** with the in-memory ring buffer,
        records can be evicted (``deque`` ``maxlen``) before this loop observes
        them if appends outpace *poll_interval*.  When the cursor falls behind
        the oldest retained record, ``follow`` yields a synthetic
        :class:`BufferOverflow` notice (``data['dropped_from'] == 'follow_gap'``
        with ``data['gap']`` = number of skipped sequences) so the consumer has
        an in-band signal that the sequence stream is non-contiguous.  A SQLite
        journal retains every record, so no gap occurs there.

        **Stopping:** the loop exits when *stop* (an :class:`asyncio.Event`) is
        set, or when the caller closes the generator (``aclose()`` / breaking
        out of ``async for``), which raises ``GeneratorExit`` at the next yield.
        """
        if from_sequence is not None:
            cursor = from_sequence
        else:
            # Read latest_sequence and compute cursor atomically — the
            # property getter holds the backend lock, so no record can
            # slip in between read and +1.
            cursor = self._journal.latest_sequence + 1
        while True:
            if stop is not None and stop.is_set():
                return
            # Fetch records from cursor onward.  read() is lock-protected
            # in every backend, so we won't miss records that were appended
            # between the previous iteration's yield and this call.
            records = self._journal.read(start=cursor)
            # The first record has number 1, so a reader that starts at 0 has not missed anything.
            expected = max(cursor, 1)
            if records and records[0].sequence > expected:
                yield BufferOverflow(
                    sequence=expected,
                    session_id=records[0].session_id,
                    timing=records[0].timing,
                    data={
                        "dropped_from": "follow_gap",
                        "gap": records[0].sequence - expected,
                    },
                )
            for rec in records:
                yield rec
                # Advance cursor past the yielded record so we never
                # re-deliver it, even if the caller suspends mid-batch.
                cursor = rec.sequence + 1
            if stop is not None and stop.is_set():
                return
            if stop is not None:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=poll_interval)
                    return
                except TimeoutError:
                    continue
            await asyncio.sleep(poll_interval)

    @property
    def latest_sequence(self) -> int:
        """The highest sequence number appended so far (``0`` when empty).

        Re-exposes the backend's O(1) counter so callers can cheaply detect
        journal growth (e.g. a live-tail loop gating on append) without
        re-reading or re-serializing the whole journal.
        """
        return self._journal.latest_sequence

    @property
    def degraded(self) -> bool:
        return self._journal.degraded

    @property
    def dropped_records(self) -> int:
        """Number of records evicted by a bounded backend (zero otherwise)."""
        value = getattr(self._journal, "dropped_records", 0)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0
