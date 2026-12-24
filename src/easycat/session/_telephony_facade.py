"""Telephony helper facade exposed as ``session.telephony``.

Telephony features (outbound call manager, call-state machine, number
health monitor, disposition tracker, DTMF/voicemail detectors) are
:class:`SessionHelper` objects, which the Session starts and stops.
``session.telephony.get(NumberHealthMonitor)`` finds one by its type.
"""

from __future__ import annotations

from typing import TypeVar

from easycat.session._types import SessionHelper

_HelperT = TypeVar("_HelperT")


class TelephonyFacade:
    """Typed access to the telephony helpers attached to a Session."""

    def __init__(self, helpers: list[SessionHelper]) -> None:
        self._helpers = helpers

    @property
    def helpers(self) -> list[SessionHelper]:
        """The attached telephony helpers (lifecycle-managed by Session)."""
        return self._helpers

    def get(self, helper_type: type[_HelperT]) -> _HelperT | None:
        """Return the first attached helper that is an instance of *helper_type*."""
        for helper in self._helpers:
            if isinstance(helper, helper_type):
                return helper
        return None


__all__ = ["TelephonyFacade"]
