"""Shared behaviour for stages that wrap one provider.

Concrete stages own what is specific to them: how the provider is called and
which inputs and outputs are captured.
Failure recording, latency samples, state snapshots, and control-signal
journaling are the same for every stage and live here.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from typing import Any

from easycat import _observability as observability
from easycat.runtime.context import RunContext
from easycat.stages.base import (
    ControlSignal,
    StageStateSnapshot,
    journal_append_control_signal,
    journal_ctx,
    record_stage_failure,
)

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class ProviderCall:
    """What one observed provider call reports about itself.

    ``provider`` names the component currently in flight, so a stage that
    drives more than one can attribute a failure to the one that raised.
    """

    provider: str
    result: str = "pass"


class ProviderStage:
    """Base for the pipeline stages, which add ``execute``.

    ``surface`` is the observability surface that failures are counted under.
    """

    name: str
    surface: str

    def __init__(self, provider: Any, *, journal: Any = None) -> None:
        self._provider = provider
        self._journal = journal

    # ── Observed provider calls ─────────────────────────────────

    def _span(self, span_name: str) -> AbstractContextManager[Any]:
        return observability.span(
            span_name, {"easycat.stage": self.name, "easycat.surface": self.surface}
        )

    def _span_if_tracing(self, span_name: str) -> AbstractContextManager[Any]:
        """Return a span, or nothing at all on hot streams when tracing is unavailable."""
        return self._span(span_name) if observability.tracing_available() else nullcontext()

    @contextmanager
    def _observed_call(
        self,
        ctx: RunContext,
        turn_id: str | None,
        *,
        started: float,
        sequence: int | None,
        state_before: StageStateSnapshot | None,
    ) -> Iterator[ProviderCall]:
        """Record the failure, if any, and the latency of one provider call."""
        call = ProviderCall(provider=self._provider_name())
        try:
            yield call
        except Exception as exc:
            call.result = "fail"
            self._record_failure(
                exc,
                ctx,
                turn_id,
                started=started,
                sequence=sequence,
                state_before=state_before,
                provider=call.provider,
            )
            raise
        finally:
            self._record_latency(started, call.result)

    def _provider_name(self) -> str:
        return type(self._provider).__name__.lower()

    def _record_failure(
        self,
        exc: Exception,
        ctx: RunContext,
        turn_id: str | None,
        *,
        started: float,
        sequence: int | None,
        state_before: StageStateSnapshot | None,
        provider: str | None = None,
    ) -> None:
        record_stage_failure(
            exc,
            ctx,
            stage=self.name,
            provider=provider or self._provider_name(),
            surface=self.surface,
            elapsed_ms=_elapsed_ms(started),
            sequence=sequence,
            turn_id=turn_id,
            state_before=state_before,
        )

    def _record_latency(self, started: float, result: str) -> None:
        if observability.metrics_available():
            observability.record_histogram(
                "easycat.stage.latency",
                time.perf_counter() - started,
                {"easycat.stage": self.name, "easycat.result": result},
            )

    # ── Stage surface ───────────────────────────────────────────

    def _state_fields(self) -> dict[str, Any]:
        return {"provider": type(self._provider).__name__}

    def snapshot_state(self) -> StageStateSnapshot:
        return StageStateSnapshot(stage_name=self.name, fields=self._state_fields())

    async def handle_upstream(
        self,
        signal: ControlSignal,
        ctx: RunContext | None = None,
    ) -> None:
        """Observe and journal an upstream control signal (no cancel here).

        Cancellation is owned by the ``CancelOrchestrator`` / turn runner,
        which cancels the in-flight task and the provider out-of-band. This
        method only records that the stage saw the signal.
        """
        logger.debug("%s received upstream signal: %s", type(self).__name__, signal)
        if ctx is not None:
            journal_append_control_signal(
                journal_ctx(ctx, self._journal), stage=self.name, signal=signal
            )


class DecisionStage(ProviderStage):
    """A detector stage whose snapshots carry its most recent decision."""

    def __init__(self, provider: Any, *, journal: Any = None) -> None:
        super().__init__(provider, journal=journal)
        self._last_decision: Any = None

    def _state_fields(self) -> dict[str, Any]:
        fields = super()._state_fields()
        if self._last_decision is not None:
            fields["decision"] = self._last_decision
        return fields


def _elapsed_ms(started: float) -> float:
    return (time.perf_counter() - started) * 1000
