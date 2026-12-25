"""Bounded in-memory journal backend (the default ``debug="light"`` backend)."""

from __future__ import annotations

import collections
import copy
import logging
import threading
from dataclasses import replace
from typing import TYPE_CHECKING

from easycat._internal.telemetry import observe_gauge
from easycat.journal.base import WritableJournal, _read_records, _slice_records
from easycat.journal.records import (
    BufferOverflow,
    JournalDegraded,
    JournalRecord,
    JournalRecordKind,
    TimingInfo,
)
from easycat.journal.views import FrozenJournalSnapshot
from easycat.redaction import RedactionPolicy, validate_redaction_policy

if TYPE_CHECKING:
    from easycat.journal.artifacts import InMemoryArtifactStore

logger = logging.getLogger(__name__)


# ── InMemoryRingBuffer backend ───────────────────────────────────


class InMemoryRingBuffer(WritableJournal):
    """Bounded in-memory journal backend.

    Safe for concurrent sync writes (``threading.Lock``).  Drops the oldest
    record when capacity is exceeded and emits a ``BufferOverflow`` marker.
    """

    def __init__(
        self,
        capacity: int = 10_000,
        artifact_store: InMemoryArtifactStore | None = None,
        *,
        redaction: RedactionPolicy = "secrets",
    ) -> None:
        if not isinstance(capacity, int) or isinstance(capacity, bool) or capacity <= 0:
            raise ValueError("capacity must be a positive integer")
        self._redaction = validate_redaction_policy(redaction)
        self._capacity = capacity
        self._buf: collections.deque[JournalRecord] = collections.deque(maxlen=capacity)
        self._lock = threading.Lock()
        self._seq = 0
        self._degraded = False
        logger.debug("In-memory journal: crash-durability waived (data lost on process exit)")
        self._dropped_records = 0
        self._overflow_marker_sequence: int | None = None
        self._artifact_store = artifact_store
        self._ref_counts: dict[str, int] = {}  # ref → number of records referencing it

    # ── ExecutionJournal interface ────────────────────────────────

    def read(self, start: int = 0, limit: int | None = None) -> list[JournalRecord]:
        with self._lock:
            records = self._records_with_current_overflow_count()
        return copy.deepcopy(_read_records(records, start=start, limit=limit))

    def slice(
        self,
        *,
        kind: JournalRecordKind | None = None,
        turn_id: str | None = None,
    ) -> list[JournalRecord]:
        with self._lock:
            records = self._records_with_current_overflow_count()
        return copy.deepcopy(_slice_records(records, kind=kind, turn_id=turn_id))

    def close(self) -> None:
        pass

    def flush(self) -> None:
        pass

    def finalize(self) -> None:
        pass

    def snapshot(self) -> FrozenJournalSnapshot:
        """Return a read-only copy of the current buffer contents."""
        with self._lock:
            return FrozenJournalSnapshot(
                copy.deepcopy(self._records_with_current_overflow_count()),
                degraded=self._degraded,
                latest_sequence=self._seq,
                dropped_records=self._dropped_records,
            )

    @property
    def latest_sequence(self) -> int:
        with self._lock:
            return self._seq

    @property
    def degraded(self) -> bool:
        with self._lock:
            return self._degraded

    @property
    def dropped_records(self) -> int:
        with self._lock:
            return self._dropped_records

    # ── Internals ─────────────────────────────────────────────────

    def _do_append(self, record: JournalRecord) -> int:
        input_ref, output_ref = record.input_ref, record.output_ref
        with self._lock:
            # Another thread can have failed since ``append`` looked.
            if self._degraded:
                return -1
            was_full = len(self._buf) == self._capacity
            evicted_sequence = self._buf[0].sequence if was_full else None
            evicted_refs = self._refs_of_next_eviction() if was_full else []
            self._seq = seq = self._seq + 1
            self._buf.append(replace(record, sequence=seq))

            # Reference counts exist solely to release artifacts when their
            # records age out.  Without an artifact store there is nothing to
            # release, so retaining every caller-supplied ref would turn this
            # bounded journal into an unbounded metadata cache.
            if self._artifact_store is not None:
                if input_ref:
                    self._ref_counts[input_ref] = self._ref_counts.get(input_ref, 0) + 1
                if output_ref:
                    self._ref_counts[output_ref] = self._ref_counts.get(output_ref, 0) + 1

            # Decrement ref counts for evicted record and clean up orphans.
            if was_full:
                self._dropped_records += 1
                self._decrement_and_evict_refs(evicted_refs)
                if evicted_sequence == self._overflow_marker_sequence:
                    self._overflow_marker_sequence = None

            if was_full and self._overflow_marker_sequence is None:
                self._insert_overflow_marker(record.session_id, record.timing)
        return seq

    def _insert_overflow_marker(self, session_id: str, timing: TimingInfo) -> None:
        """Insert the loss marker after its first or latest eviction. Caller holds lock."""
        # A one-record buffer cannot retain both the newest real record and a
        # separate overflow marker.  Keep the useful record and expose loss
        # through ``dropped_records`` / follow-gap detection instead of
        # evicting every post-overflow event solely to preserve the marker.
        if self._capacity == 1:
            return
        evicted_refs = self._refs_of_next_eviction() if len(self._buf) == self._capacity else []
        if len(self._buf) == self._capacity:
            self._dropped_records += 1
        self._seq += 1
        marker = BufferOverflow(
            sequence=self._seq,
            session_id=session_id,
            timing=timing,
            data={
                "dropped_from": "ring_buffer",
                "dropped_records": self._dropped_records,
            },
        )
        self._buf.append(marker)
        self._overflow_marker_sequence = marker.sequence
        if evicted_refs:
            self._decrement_and_evict_refs(evicted_refs)

    def _records_with_current_overflow_count(self) -> list[JournalRecord]:
        """Copy the deque and refresh its marker for readers. Caller holds lock."""
        records = list(self._buf)
        if self._overflow_marker_sequence is None:
            return records
        for index, record in enumerate(records):
            if record.sequence == self._overflow_marker_sequence:
                records[index] = replace(
                    record,
                    data={
                        "dropped_from": "ring_buffer",
                        "dropped_records": self._dropped_records,
                    },
                )
                break
        return records

    def _refs_of_next_eviction(self) -> list[str]:
        """Artifact refs held by the record about to be evicted. Caller holds lock."""
        refs: list[str] = []
        if self._buf:
            evicted = self._buf[0]
            if evicted.input_ref:
                refs.append(evicted.input_ref)
            if evicted.output_ref:
                refs.append(evicted.output_ref)
        return refs

    def _decrement_and_evict_refs(self, refs: list[str]) -> None:
        """Decrement ref counts and delete orphaned artifacts. Caller holds lock."""
        if self._artifact_store is None:
            return
        for ref in refs:
            count = self._ref_counts.get(ref, 0) - 1
            if count <= 0:
                self._ref_counts.pop(ref, None)
                self._artifact_store.delete(ref)
            else:
                self._ref_counts[ref] = count

    def _enter_degraded(self, session_id: str, exc: Exception) -> None:
        # Commit the one-way transition under the same lock used by appends.
        # Several writers can observe a healthy journal concurrently and then
        # fail, but only the winner may emit the single forensic marker.
        with self._lock:
            if self._degraded:
                return
            self._degraded = True
        observe_gauge("easycat.journal.degraded", 1)
        logger.warning("Journal entered degraded mode: %s: %s", type(exc).__name__, exc)
        # Try to write the marker — best-effort.
        try:
            with self._lock:
                was_full = len(self._buf) == self._capacity
                evicted_sequence = self._buf[0].sequence if was_full else None
                evicted_refs = self._refs_of_next_eviction() if was_full else []
                self._buf.append(JournalDegraded.from_exception(session_id, exc))
                if was_full:
                    self._dropped_records += 1
                    self._decrement_and_evict_refs(evicted_refs)
                    if evicted_sequence == self._overflow_marker_sequence:
                        self._overflow_marker_sequence = None
        except Exception:  # noqa: BLE001, S110 intentional boundary or best-effort cleanup
            pass
