"""What a journal can do (:class:`ExecutionJournal`), and what an app sees of it.

An app reads ``Session.journal``, which is a :class:`JournalView`. The journals themselves are
``InMemoryRingBuffer`` in ``memory``, ``SqliteJournal`` in ``sqlite``, and two that can only be
read, in ``views``.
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


@runtime_checkable
class ExecutionJournal(Protocol):
    """Stores the records of a session. A record is never changed once it is stored."""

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
        """Store a record and return its number.

        Never raises. After a failure, ``degraded`` is True and the number is -1. Write the
        artifacts that *input_ref* and *output_ref* name first, so that a record never names one
        that does not exist.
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
        """Note that the session has ended as it should, so that it does not count as crashed.

        The records can still be read. Call ``close()`` as well.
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
    """Store a record from async code.

    A journal with ``writes_block = True`` waits for a disk, so it gets a thread. For one in memory
    the thread would cost more than the write.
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
            # The thread cannot be stopped. Wait for it, or the journal could be closed while
            # it still writes.
            while not worker.done():
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    continue
            try:
                worker.result()
            except BaseException:  # noqa: BLE001, S110 intentional boundary or best-effort cleanup
                # We are cancelled. Reading the result keeps asyncio from logging it.
                pass
            raise
    return _append()


class JournalView:
    """What ``Session.journal`` lets you read."""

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
        """Yield each record as it is written, until *stop* is set or you leave the loop.

        It starts with the next record, or with number *from_sequence*. 0 gives you all of them.

        A journal in memory forgets its oldest records. When some are gone before you got them,
        you get one :class:`BufferOverflow` for them, and its ``data["gap"]`` says how many.
        """
        if from_sequence is not None:
            cursor = from_sequence
        else:
            cursor = self._journal.latest_sequence + 1
        while True:
            if stop is not None and stop.is_set():
                return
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
        """The number of the last record, or 0. Asking for it is cheap."""
        return self._journal.latest_sequence

    @property
    def degraded(self) -> bool:
        return self._journal.degraded

    @property
    def dropped_records(self) -> int:
        """Number of records evicted by a bounded backend (zero otherwise)."""
        value = getattr(self._journal, "dropped_records", 0)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0
