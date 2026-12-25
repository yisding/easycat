"""Canonical Session owner for turn identity publication and clearing."""

from __future__ import annotations

from easycat._internal.epoch import Epoch, Lease
from easycat.session._turn_context import TurnContext

__all__ = ["TurnLifecycle"]


class TurnLifecycle:
    """Own one Session's turn-identity epoch.

    Session is the single logical writer. Readers may capture a lease from any
    thread, but liveness-sensitive effects still guard it on the event loop as
    required by :mod:`easycat._internal.epoch`.
    """

    __slots__ = ("_identity",)

    def __init__(self) -> None:
        self._identity: Epoch[TurnContext | None] = Epoch(None)

    @property
    def current(self) -> TurnContext | None:
        """Return the identity payload current at this point-in-time read."""
        return self._identity.capture().value

    @property
    def generation(self) -> int:
        """Return the current identity generation."""
        return self._identity.generation

    def capture_identity(self) -> Lease[TurnContext | None]:
        """Capture the current identity generation and TurnContext atomically."""
        return self._identity.capture()

    def publish_identity(self, turn: TurnContext) -> Lease[TurnContext | None]:
        """Install ``turn``, stamp its generation, and invalidate prior leases."""
        next_generation = self._identity.generation + 1
        turn.generation = next_generation
        published_generation = self._identity.bump(turn)
        lease = self._identity.capture()
        if __debug__:
            assert published_generation == next_generation
            assert lease.generation == turn.generation
            assert lease.value is turn
            assert lease.is_current()
        return lease

    def clear_identity(self) -> Lease[TurnContext | None]:
        """Clear the installed turn and invalidate every outstanding identity lease."""
        cleared_generation = self._identity.bump(None)
        lease = self._identity.capture()
        if __debug__:
            assert lease.generation == cleared_generation
            assert lease.value is None
            assert lease.is_current()
        return lease
