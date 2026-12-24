"""Journal the change that a barge-in makes to a framework's history.

The journal records what is about to change before the change happens, so a
crash in between stays visible. One interruption writes, in this order:

1. a snapshot of the state before the change,
2. ``state_committed``, which announces the change,
3. after the change: a snapshot of the new state and ``cancellation_boundary``,
   or ``interruption_apply_failed`` when the change raised.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from easycat.integrations.agents.base import AgentRecorder
from easycat.runtime.records import ErrorInfo

logger = logging.getLogger(__name__)


class InterruptionJournal:
    """Writes the records around one change to a framework's history.

    ``kind`` names the change in the journal, for example
    ``"interrupt_truncate"``. ``state_ref`` identifies the changed state.
    Without a ``recorder`` every step is a no-op.
    """

    def __init__(self, recorder: AgentRecorder | None, *, kind: str, state_ref: str) -> None:
        self._recorder = recorder
        self._kind = kind
        self._pre_ref = f"{state_ref}-pre"
        self._post_ref = f"{state_ref}-post"

    def begin(self, serialize_state: Callable[[], bytes]) -> bool:
        """Announce the change. ``False`` means: do not make it.

        A journal that cannot record the change blocks it, so the framework's
        history never differs from what the journal says.
        """
        if self._recorder is None:
            return True
        self._pre_ref = self._recorder.record_state_snapshot(
            self._pre_ref, payload=serialize_state()
        )
        try:
            self._recorder.record_state_committed(
                mutation_kind=self._kind,
                pre_state_ref=self._pre_ref,
                post_state_ref=self._post_ref,
            )
        except Exception:
            logger.debug("journal refused the interruption record", exc_info=True)
            return False
        return True

    def failed(self, error: BaseException) -> None:
        """Record that the announced change raised ``error``."""
        if self._recorder is not None:
            self._recorder.record_interruption_apply_failed(
                mutation_kind=self._kind,
                pre_state_ref=self._pre_ref,
                post_state_ref=self._post_ref,
                failure_error=ErrorInfo.from_exception(error),
            )

    def succeeded(self, serialize_state: Callable[[], bytes]) -> None:
        """Record the new state. The change is made, so journal errors are only logged."""
        if self._recorder is None:
            return
        try:
            self._recorder.record_state_snapshot(self._post_ref, payload=serialize_state())
            self._recorder.record_cancellation_boundary(reason=self._kind)
        except Exception:
            logger.debug(
                "interruption post-snapshot/boundary journal write failed; "
                "mutation already applied",
                exc_info=True,
            )


def journal_interruption(
    recorder: AgentRecorder | None,
    *,
    kind: str,
    state_ref: str,
    serialize_state: Callable[[], bytes],
    change: Callable[[], None],
) -> bool:
    """Run ``change`` with the journal records of an interruption around it.

    Returns ``False`` when the journal could not announce the change, in which
    case ``change`` did not run. An exception from ``change`` is journaled and
    raised again.
    """
    journal = InterruptionJournal(recorder, kind=kind, state_ref=state_ref)
    if not journal.begin(serialize_state):
        return False
    try:
        change()
    except Exception as exc:
        journal.failed(exc)
        raise
    journal.succeeded(serialize_state)
    return True
