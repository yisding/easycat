"""Whether the caller's audio may be written to the journal right now."""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable

logger = logging.getLogger(__name__)


class CaptureConsent:
    """The ``capture_audio`` setting, and what the application changed since.

    ``epoch`` goes up each time capture is switched off, so that a stage can tell that
    the audio it still holds was recorded before that. ``discard_held_audio`` runs when
    capture comes back on: what was held meanwhile was heard without consent.
    """

    def __init__(
        self, policy: bool | Callable[[], bool], *, discard_held_audio: Callable[[], None]
    ) -> None:
        self._policy = policy
        self._discard_held_audio = discard_held_audio
        self._override: bool | None = None
        self._has_warned = False
        self._last_decision: bool | None = None
        self.epoch = 0

    def is_given(self) -> bool:
        if isinstance(self._policy, bool):
            enabled = self._policy if self._override is None else self._override
        else:
            enabled = self._ask(self._policy)
            # A callable is the consent ceiling: a runtime pause can disable
            # capture, but resuming cannot override a predicate that was revoked.
            if self._override is False:
                enabled = False
        if not enabled and self._last_decision is True:
            self.epoch += 1
        if enabled and self._last_decision is False:
            self._discard_held_audio()
        self._last_decision = enabled
        return enabled

    def override(self, enabled: bool | None) -> None:
        """Pause or resume capture, or go back to the setting with ``None``."""
        if enabled is not None and not isinstance(enabled, bool):
            raise TypeError("enabled must be a bool or None")
        self._override = enabled
        self.is_given()

    def _ask(self, policy: Callable[[], bool]) -> bool:
        """Call the application's predicate. No clear answer means no."""
        try:
            decision = policy()
        except Exception:
            if not self._has_warned:
                logger.warning(
                    "capture_audio predicate failed; audio artifact capture is disabled",
                    exc_info=True,
                )
            self._has_warned = True
            return False
        if isinstance(decision, bool):
            return decision
        if inspect.isawaitable(decision):
            close = getattr(decision, "close", None)
            if callable(close):
                close()
        if not self._has_warned:
            logger.warning(
                "capture_audio predicate returned %s instead of bool; "
                "audio artifact capture is disabled",
                type(decision).__name__,
            )
        self._has_warned = True
        return False
