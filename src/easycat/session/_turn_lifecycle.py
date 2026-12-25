"""Which turn is the current one, and a way to notice that it no longer is."""

from __future__ import annotations

from easycat._internal.epoch import Epoch, Lease
from easycat.session._turn_context import TurnContext

__all__ = ["TurnLifecycle"]


class TurnLifecycle:
    """The current turn of one session, in an :class:`~easycat._internal.epoch.Epoch`.

    Only the session changes it. Everybody else captures a lease, and checks the lease
    before acting for the turn.
    """

    __slots__ = ("_identity",)

    def __init__(self) -> None:
        self._identity: Epoch[TurnContext | None] = Epoch(None)

    @property
    def current(self) -> TurnContext | None:
        """The current turn at this moment, or ``None`` between turns."""
        return self._identity.capture().value

    @property
    def generation(self) -> int:
        """How often the current turn has changed."""
        return self._identity.generation

    def capture_identity(self) -> Lease[TurnContext | None]:
        """Return a lease on the current turn."""
        return self._identity.capture()

    def publish_identity(self, turn: TurnContext) -> Lease[TurnContext | None]:
        """Make ``turn`` the current one, which ends all earlier leases."""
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
        """Leave no turn current, which ends all earlier leases."""
        cleared_generation = self._identity.bump(None)
        lease = self._identity.capture()
        if __debug__:
            assert lease.generation == cleared_generation
            assert lease.value is None
            assert lease.is_current()
        return lease
