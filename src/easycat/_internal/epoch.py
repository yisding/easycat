"""Notice that something was replaced while you waited.

An :class:`Epoch` holds a value, such as the current turn. ``capture()`` returns a
:class:`Lease` with that value, and ``bump(value)`` replaces it, after which the lease
is no longer current. Work that waits checks its lease again right before it changes
anything, because the answer holds only until the next ``await``::

    lease = epoch.capture()
    if not lease.guard():
        return
    result = await prepare(lease.value)
    if lease.guard():
        commit(result)

Any thread may call ``bump()``. ``guard()`` works only on the event loop. On another
thread ``is_current()`` is only a hint, since a ``bump()`` can follow at any moment.
"""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass
from typing import Generic, TypeVar

__all__ = ["Epoch", "Lease"]

_T = TypeVar("_T")


class Epoch(Generic[_T]):
    """One thread-safe generation and its atomically published payload."""

    __slots__ = ("_generation", "_lock", "_value")

    def __init__(self, value: _T) -> None:
        self._lock = threading.Lock()
        self._generation = 0
        self._value = value

    @property
    def generation(self) -> int:
        """Return the current generation as a thread-safe point-in-time read."""
        with self._lock:
            return self._generation

    def capture(self) -> Lease[_T]:
        """Capture the current generation and payload in one critical section."""
        with self._lock:
            return Lease(
                _epoch=self,
                generation=self._generation,
                value=self._value,
            )

    def bump(self, value: _T) -> int:
        """Publish ``value``, invalidate outstanding leases, and return the generation."""
        with self._lock:
            self._generation += 1
            self._value = value
            return self._generation

    def _current_generation(self) -> int:
        with self._lock:
            return self._generation


@dataclass(frozen=True, slots=True)
class Lease(Generic[_T]):
    """A generation check paired with the payload captured at that generation."""

    _epoch: Epoch[_T]
    generation: int
    value: _T

    def is_current(self) -> bool:
        """Check freshness at this instant; cross-thread callers must treat it as advisory."""
        return self.generation == self._epoch._current_generation()

    def guard(self) -> bool:
        """Check freshness on the event loop, right before an effect commits."""
        try:
            asyncio.get_running_loop()
        except RuntimeError as exc:
            raise RuntimeError("Lease.guard() requires a running event loop") from exc
        return self.is_current()

    def holds(self, value: object) -> bool:
        """Whether the epoch still publishes *value*, on the event loop like :meth:`guard`."""
        return self.value is value and self.guard()
