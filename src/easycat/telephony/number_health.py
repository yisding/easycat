"""Watch whether carriers and people still take the calls of your phone numbers."""

from __future__ import annotations

import logging
import time
from collections import defaultdict
from dataclasses import dataclass

from easycat._internal.privacy import redacted_phone_number_label
from easycat.events import (
    CallEnded,
    CallFailed,
    CallInitiated,
    EventBus,
    EventSubscription,
)
from easycat.telephony.outbound import BLOCK_REASONS

logger = logging.getLogger(__name__)


@dataclass
class _CallRecord:
    """Internal record of a call from a specific number."""

    timestamp: float
    answered: bool
    blocked: bool = False


class NumberHealthMonitor:
    """Tracks per-number health metrics for outbound calling.

    Give it the event bus on which your calls are reported, ``start()`` it, and ask
    :meth:`can_place_call` before each call.

    It refuses a number that calls too often or whose reputation has degraded:
    when its block count (SIP 607/608 within ``record_ttl_s``) reaches
    ``block_count_threshold``, or when its answer rate falls below
    ``answer_rate_threshold`` once at least ``answer_rate_min_calls`` completed
    calls are on record. The minimum sample keeps a brand-new number, or one
    unlucky first call, from locking the number out.
    """

    _MAX_RECORDS_PER_NUMBER = 500
    _MAX_TRACKED_NUMBERS = 10_000

    def __init__(
        self,
        event_bus: EventBus,
        *,
        answer_rate_threshold: float = 0.4,
        block_count_threshold: int = 5,
        answer_rate_min_calls: int = 5,
        max_calls_per_minute: int = 10,
        min_inter_call_delay_s: float = 2.0,
        max_concurrent_per_number: int = 3,
        record_ttl_s: float = 86400.0,
    ) -> None:
        self._event_bus = event_bus
        self._answer_rate_threshold = answer_rate_threshold
        self._block_count_threshold = block_count_threshold
        self._answer_rate_min_calls = max(1, answer_rate_min_calls)
        self._max_calls_per_minute = max_calls_per_minute
        self._min_inter_call_delay_s = min_inter_call_delay_s
        self._max_concurrent_per_number = max_concurrent_per_number
        self._record_ttl_s = record_ttl_s

        self._records: dict[str, list[_CallRecord]] = defaultdict(list)
        self._concurrent: dict[str, int] = defaultdict(int)
        self._last_call_time: dict[str, float] = {}
        self._call_sid_to_number: dict[str, str] = {}
        self._terminal_call_sids: dict[str, None] = {}
        self._max_sid_tracking = 10_000
        self._started = False
        self._subscriptions: list[EventSubscription] = []

    def start(self) -> None:
        if self._started:
            return
        self._subscriptions = [
            self._event_bus.subscribe(CallInitiated, self._on_call_initiated),
            self._event_bus.subscribe(CallFailed, self._on_call_failed),
            self._event_bus.subscribe(CallEnded, self._on_call_ended),
        ]
        self._started = True

    def stop(self) -> None:
        if self._started:
            for subscription in self._subscriptions:
                subscription.unsubscribe()
        self._started = False

    def record_call(self, number: str, answered: bool, blocked: bool = False) -> None:
        """Record a call outcome for a number."""
        if not number:
            # Defense-in-depth: never file analytics under an empty key.
            return
        now = time.monotonic()
        self._ensure_number_capacity(number)
        records = self._records[number]
        records.append(_CallRecord(timestamp=now, answered=answered, blocked=blocked))
        # Cap per-number records to prevent unbounded growth.
        if len(records) > self._MAX_RECORDS_PER_NUMBER:
            self._records[number] = records[-self._MAX_RECORDS_PER_NUMBER :]
        self._touch_number(number, now)

    def _touch_number(self, number: str, now: float) -> None:
        """Record activity for *number* and move it to the newest end.

        Re-assigning an existing dict key keeps its original position, so pop
        first: ``_ensure_number_capacity`` relies on ``_last_call_time`` being
        ordered least-recently-active first.
        """
        self._last_call_time.pop(number, None)
        self._last_call_time[number] = now

    def _ensure_number_capacity(self, number: str) -> None:
        """Keep per-number analytics bounded by evicting oldest inactive numbers."""
        # Common path: already tracked, or still under cap. Both are O(1) — no
        # set-union of every tracking map on each call.
        if number in self._last_call_time or len(self._last_call_time) < self._MAX_TRACKED_NUMBERS:
            return

        # At cap. ``_last_call_time`` sees every initiated and completed call, and
        # ``_touch_number`` moves a refreshed number to the end, so iteration is
        # least-recently-active first. Prefer evicting a completed/inactive
        # number (no in-flight concurrency).
        for candidate in self._last_call_time:
            if candidate == number or self._concurrent.get(candidate, 0) > 0:
                continue
            self._drop_number(candidate)
            return

        # All tracked numbers appear active. Drop the oldest bucket anyway rather
        # than let untrusted status-callback values grow memory without bound.
        candidate = next(iter(self._last_call_time))
        if candidate != number:
            self._drop_number(candidate)

    def _drop_number(self, number: str) -> None:
        self._records.pop(number, None)
        self._last_call_time.pop(number, None)
        self._concurrent.pop(number, None)
        # Purge any lingering SID→number mappings so a later terminal event for a
        # force-dropped number short-circuits via ``_resolve_number() is None``
        # instead of decrementing a phantom concurrency bucket.
        stale = [sid for sid, n in self._call_sid_to_number.items() if n == number]
        for sid in stale:
            self._call_sid_to_number.pop(sid, None)

    def answer_rate(self, number: str) -> float:
        """Return the answer rate for a number (0.0-1.0)."""
        records = self._active_records(number)
        if not records:
            return 1.0
        answered = sum(1 for r in records if r.answered)
        return answered / len(records)

    def block_count(self, number: str) -> int:
        """Return number of times this number has been blocked."""
        records = self._active_records(number)
        return sum(1 for r in records if r.blocked)

    def can_place_call(self, number: str) -> bool:
        """Check whether this number may place another call right now.

        Returns ``False`` when pacing or concurrency limits are hit, or when
        the number's reputation has degraded (see :meth:`is_reputation_healthy`).
        """
        if not self.is_reputation_healthy(number):
            return False

        now = time.monotonic()

        if self._concurrent.get(number, 0) >= self._max_concurrent_per_number:
            return False

        last = self._last_call_time.get(number)
        if last and (now - last) < self._min_inter_call_delay_s:
            return False

        # Completed records + in-flight attempts.
        one_minute_ago = now - 60.0
        recent = [r for r in self._records.get(number, []) if r.timestamp > one_minute_ago]
        in_flight = self._concurrent.get(number, 0)
        return not len(recent) + in_flight >= self._max_calls_per_minute

    def is_reputation_healthy(self, number: str) -> bool:
        """Return ``False`` when the number breaches a reputation threshold.

        Both checks use only records within ``record_ttl_s``. The block count
        must stay below ``block_count_threshold``; the answer rate must stay at
        or above ``answer_rate_threshold``, judged only once at least
        ``answer_rate_min_calls`` calls are on record.
        """
        if self.block_count(number) >= self._block_count_threshold:
            return False
        too_few_to_judge = len(self._active_records(number)) < self._answer_rate_min_calls
        return too_few_to_judge or self.answer_rate(number) >= self._answer_rate_threshold

    def _active_records(self, number: str) -> list[_CallRecord]:
        """Return records within TTL for a number, pruning expired entries."""
        now = time.monotonic()
        cutoff = now - self._record_ttl_s
        records = self._records.get(number, [])
        active = [r for r in records if r.timestamp > cutoff]
        if len(active) < len(records):
            self._records[number] = active
        return active

    def _resolve_number(self, call_sid: str, event_number: str | None) -> str | None:
        """Resolve the outbound caller ID for a call.

        Prefer the number tracked from ``CallInitiated`` for this ``call_sid``
        so terminal callbacks with callee-oriented fields cannot decrement a
        different bucket than the one incremented at call start. Fall back to
        the terminal event's number for events that have no tracked SID.
        Returns ``None`` when neither is available so callers can skip recording
        rather than filing analytics under an empty or SID-shaped phantom key
        (e.g. placement failures emit an empty SID).
        """
        tracked_number = self._call_sid_to_number.get(call_sid)
        if tracked_number:
            return tracked_number
        if event_number:
            return event_number
        return None

    async def _on_call_initiated(self, event: CallInitiated) -> None:
        # Guard against duplicate CallInitiated for the same call_sid
        # (place_call() emits one, and the Twilio "initiated" status callback
        # emits another via emit_call_status).
        if not event.call_sid or not event.from_:
            return
        if event.call_sid in self._call_sid_to_number:
            return
        if event.call_sid in self._terminal_call_sids:
            return
        number = event.from_
        self._call_sid_to_number[event.call_sid] = number
        self._ensure_number_capacity(number)
        self._concurrent[number] = self._concurrent.get(number, 0) + 1
        self._touch_number(number, time.monotonic())

        # Evict stale SID mappings (zombie calls that never ended).
        if len(self._call_sid_to_number) > self._max_sid_tracking:
            evict_count = self._max_sid_tracking // 2
            logger.warning(
                "SID tracking limit exceeded (%d > %d), evicting %d oldest entries",
                len(self._call_sid_to_number),
                self._max_sid_tracking,
                evict_count,
            )
            oldest = list(self._call_sid_to_number.keys())[:evict_count]
            for sid in oldest:
                # Decrement concurrent count for evicted calls.
                evicted_number = self._call_sid_to_number.pop(sid, None)
                if evicted_number:
                    self._decrement_concurrent(evicted_number)
                # Tombstone the evicted SID so a late terminal callback (now
                # carrying ``number=From``) cannot be treated as an untracked
                # caller-ID event and double-decrement the same bucket via
                # ``_on_call_ended`` / ``_on_call_failed``. ``_mark_terminal``
                # bounds ``_terminal_call_sids`` so memory stays bounded.
                self._mark_terminal(sid)

    def _decrement_concurrent(self, number: str) -> None:
        prev = self._concurrent.get(number, 0)
        if prev <= 0:
            logger.debug(
                "Concurrent count already 0 for %s — possible unbalanced init/end events",
                redacted_phone_number_label(),
            )
            self._concurrent.pop(number, None)
            return
        if prev == 1:
            self._concurrent.pop(number, None)
            return
        self._concurrent[number] = prev - 1

    def _mark_terminal(self, call_sid: str) -> bool:
        """Return False when this call SID was already recorded as terminal."""
        if not call_sid:
            return True
        if call_sid in self._terminal_call_sids:
            return False
        self._terminal_call_sids[call_sid] = None
        if len(self._terminal_call_sids) > self._max_sid_tracking:
            oldest = next(iter(self._terminal_call_sids))
            self._terminal_call_sids.pop(oldest, None)
        return True

    async def _on_call_failed(self, event: CallFailed) -> None:
        if not self._mark_terminal(event.call_sid):
            return
        number = self._resolve_number(event.call_sid, event.number)
        if number is None:
            # Unresolvable number (e.g. placement-failure CallFailed with an
            # empty SID): skip recording rather than poison analytics.
            return
        self._decrement_concurrent(number)
        is_blocked = event.reason in BLOCK_REASONS
        self.record_call(number, answered=False, blocked=is_blocked)
        self._call_sid_to_number.pop(event.call_sid, None)

    async def _on_call_ended(self, event: CallEnded) -> None:
        if not self._mark_terminal(event.call_sid):
            return
        number = self._resolve_number(event.call_sid, event.number)
        if number is None:
            return
        self._decrement_concurrent(number)
        self.record_call(number, answered=True)
        self._call_sid_to_number.pop(event.call_sid, None)
