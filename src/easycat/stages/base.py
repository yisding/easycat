"""Stage protocol and shared types for the EasyCat pipeline.

Every pipeline stage (STT, TTS, VAD, Agent, etc.) implements the
``Stage`` protocol.  Stages are thin wrappers around existing providers
that add journal recording and a uniform ``execute`` / ``snapshot_state``
surface.
"""

from __future__ import annotations

import dataclasses
import logging
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

from easycat import _observability as observability
from easycat._turn_context import TurnContext
from easycat.runtime.context import RunContext
from easycat.runtime.journal import append_journal_record_async
from easycat.runtime.record_contracts import validate_builtin_record
from easycat.runtime.records import JournalRecordKind

logger = logging.getLogger(__name__)


# ── Control signals ──────────────────────────────────────────────


@dataclass(frozen=True)
class ControlSignal:
    """Base for upstream control signals.

    A control signal is an *observation* that is fanned out through every
    stage's :meth:`Stage.handle_upstream` so the signal path shows up in
    the journal.  Receiving a signal does not, by itself, change pipeline
    behaviour: the actual cancel/truncate/pause work is owned by the
    ``CancelOrchestrator`` and the turn runner, not by the stages that
    observe the signal.  The verbs in the subclasses below describe the
    intent the orchestrator acts on, not work that ``handle_upstream``
    performs.
    """

    signal_id: str


@dataclass(frozen=True)
class InterruptSignal(ControlSignal):
    """User barged in.

    Intent: the orchestrator/turn runner cancels downstream work and
    truncates playback.  Stages only observe and journal this signal.
    """


@dataclass(frozen=True)
class CancelSignal(ControlSignal):
    """Cancel the current operation.

    Intent acted on by the orchestrator/turn runner; stages only observe
    and journal this signal.
    """


@dataclass(frozen=True)
class PauseSignal(ControlSignal):
    """Pause the pipeline (e.g. during hold).

    Intent acted on by the orchestrator; stages only observe and journal
    this signal.
    """


@dataclass(frozen=True)
class ResumeSignal(ControlSignal):
    """Resume a previously paused pipeline.

    Intent acted on by the orchestrator; stages only observe and journal
    this signal.
    """


@dataclass(frozen=True)
class BackpressureSignal(ControlSignal):
    """Downstream is overwhelmed — slow down.

    Intent acted on by the orchestrator; stages only observe and journal
    this signal.
    """


# ── Stage state ──────────────────────────────────────────────────


@dataclass(frozen=True)
class StageStateSnapshot:
    """Serialisable snapshot of a stage's internal state."""

    stage_name: str
    fields: dict[str, Any] = field(default_factory=dict)
    state_ref: str | None = None


# ── Stage protocol ───────────────────────────────────────────────


@runtime_checkable
class Stage(Protocol):
    """Uniform interface for every pipeline stage."""

    name: str

    async def execute(self, input: Any, ctx: RunContext, turn: TurnContext) -> Any:
        """Run the stage on *input* and return the result."""
        ...

    def snapshot_state(self) -> StageStateSnapshot:
        """Return a frozen snapshot of current internal state."""
        ...

    async def handle_upstream(self, signal: ControlSignal, ctx: RunContext | None = None) -> None:
        """Observe (and journal) an upstream control signal.

        This is observation/journaling only.  When *ctx* is supplied, the
        stage journals a ``ControlSignalRecord`` so the signal path is
        visible alongside normal stage events; it performs **no**
        cancellation or truncation.  The real cancel/truncate work is
        owned out-of-band by the ``CancelOrchestrator`` and the turn
        runner (which cancel the in-flight task and call
        ``provider.cancel()``).  Custom stages should follow the same
        contract: react to a signal here by recording/adjusting local
        observability state, not by trying to tear down downstream work.
        """
        ...


# ── Shared journal helpers ───────────────────────────────────────


def journal_ctx(ctx: RunContext, fallback_journal: Any) -> RunContext:
    """Return *ctx*, substituting *fallback_journal* when ctx has no journal.

    Recording normally flows through ``ctx.journal``; when the RunContext
    was built without one but the stage was handed a journal directly
    (direct construction), we record into that fallback so recording is
    never silently dead.
    """
    if ctx.journal is None and fallback_journal is not None:
        return dataclasses.replace(ctx, journal=fallback_journal)
    return ctx


def annotate_stage_exception(
    exc: BaseException,
    *,
    stage: str,
    provider: str | None = None,
    elapsed_ms: float | None = None,
    sequence: int | None = None,
    record_key: str | None = None,
) -> None:
    """Attach common PEP 678 context for stage-raised exceptions."""
    from easycat.events import _add_exception_notes

    record_key = record_key or _checkpoint_ref(sequence)
    sequence = sequence if sequence is not None and sequence >= 0 else None
    _add_exception_notes(
        exc,
        stage=stage,
        provider=provider,
        elapsed_ms=elapsed_ms,
        sequence=sequence,
        record_key=record_key,
    )


def stage_error_context(
    *,
    elapsed_ms: float,
    input_sequence: int | None = None,
) -> dict[str, Any]:
    """Build shared ``stage_error`` data for provider failures."""
    payload: dict[str, Any] = {"elapsed_ms": elapsed_ms}
    record_ref = _checkpoint_ref(input_sequence)
    if input_sequence is not None and input_sequence >= 0 and record_ref is not None:
        payload["input_sequence"] = input_sequence
        payload["input_record_ref"] = record_ref
    return payload


def _checkpoint_ref(sequence: int | None) -> str | None:
    if sequence is None or sequence < 0:
        return None
    from easycat.debug.bundle import checkpoint_id

    return checkpoint_id(sequence)


def journal_append_event(
    ctx: RunContext,
    *,
    stage: str,
    name: str,
    turn_id: str | None = None,
    kind: JournalRecordKind = JournalRecordKind.EVENT,
    state_before: StageStateSnapshot | None = None,
    state_after: StageStateSnapshot | None = None,
    error: str | None = None,
    input_ref: str | None = None,
    output_ref: str | None = None,
    data_extra: dict[str, Any] | None = None,
    tags: frozenset[str] = frozenset(),
) -> int | None:
    """Append a stage-scoped journal record.

    Centralises the boilerplate every stage used to duplicate: stamping
    ``data["stage"]`` for filtering by stage, stringifying state
    snapshots for JSON serialization, and passing artifact refs through
    to the journal's first-class ``input_ref`` / ``output_ref`` fields
    instead of burying them in ``data`` as strings.
    """
    if ctx.journal is None:
        return None
    payload = _stage_journal_payload(
        stage=stage,
        state_before=state_before,
        state_after=state_after,
        error=error,
        data_extra=data_extra,
    )
    validate_builtin_record(name=name, kind=kind, data=payload)
    return ctx.journal.append(
        kind=kind,
        name=name,
        session_id=ctx.session_id,
        turn_id=turn_id,
        data=payload,
        input_ref=input_ref,
        output_ref=output_ref,
        tags=tags,
    )


async def journal_append_event_async(
    ctx: RunContext,
    *,
    stage: str,
    name: str,
    turn_id: str | None = None,
    kind: JournalRecordKind = JournalRecordKind.EVENT,
    state_before: StageStateSnapshot | None = None,
    state_after: StageStateSnapshot | None = None,
    error: str | None = None,
    input_ref: str | None = None,
    output_ref: str | None = None,
    data_extra: dict[str, Any] | None = None,
    tags: frozenset[str] = frozenset(),
) -> int | None:
    """Async stage append that keeps persistent journal I/O off the live loop."""
    if ctx.journal is None:
        return None
    payload = _stage_journal_payload(
        stage=stage,
        state_before=state_before,
        state_after=state_after,
        error=error,
        data_extra=data_extra,
    )
    return await append_journal_record_async(
        ctx.journal,
        kind=kind,
        name=name,
        session_id=ctx.session_id,
        turn_id=turn_id,
        data=payload,
        input_ref=input_ref,
        output_ref=output_ref,
        tags=tags,
    )


def _stage_journal_payload(
    *,
    stage: str,
    state_before: StageStateSnapshot | None,
    state_after: StageStateSnapshot | None,
    error: str | None,
    data_extra: dict[str, Any] | None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"stage": stage}
    if state_before is not None:
        payload["state_before"] = str(state_before)
    if state_after is not None:
        payload["state_after"] = str(state_after)
    if error is not None:
        payload["error"] = error
    if data_extra:
        payload.update(data_extra)
    return payload


def record_stage_failure(
    exc: BaseException,
    ctx: RunContext,
    *,
    stage: str,
    provider: str,
    surface: str,
    elapsed_ms: float,
    sequence: int | None,
    turn_id: str | None = None,
    state_before: StageStateSnapshot | None = None,
) -> None:
    """Record the shared provider-failure trio for a raising stage.

    Runs the three uniform side effects every stage repeats in its
    ``except Exception`` arm: PEP 678 exception annotation, the
    ``easycat.provider.errors.total`` counter, and a ``stage_error``
    journal event.  ``provider`` and ``surface`` are passed explicitly
    because they vary per stage and are not derivable from each other —
    ``AudioStage`` in particular threads the in-flight component
    (echo canceller vs. noise reducer) so a failure is attributed to the
    provider that actually raised.  The caller keeps its
    ``result_attr = "fail"`` bookkeeping and the ``raise`` at the call
    site.
    """
    annotate_stage_exception(
        exc,
        stage=stage,
        provider=provider,
        elapsed_ms=elapsed_ms,
        sequence=sequence,
    )
    observability.increment_counter(
        "easycat.provider.errors.total",
        attributes={
            "easycat.surface": surface,
            "easycat.provider": provider,
            "easycat.error_type": type(exc).__name__,
        },
    )
    journal_append_event(
        ctx,
        stage=stage,
        name="stage_error",
        turn_id=turn_id,
        state_before=state_before,
        error=str(exc),
        data_extra=stage_error_context(
            elapsed_ms=elapsed_ms,
            input_sequence=sequence,
        ),
    )


_SIGNAL_KIND_BY_CLASS: dict[str, str] = {
    "InterruptSignal": "interrupt",
    "CancelSignal": "cancel",
    "PauseSignal": "pause",
    "ResumeSignal": "resume",
    "BackpressureSignal": "backpressure",
}


def journal_append_control_signal(
    ctx: RunContext,
    *,
    stage: str,
    signal: ControlSignal,
    turn_id: str | None = None,
    direction: Literal["upstream", "downstream"] = "upstream",
    cause: str | None = None,
) -> None:
    """Append a ``ControlSignalRecord`` describing one stage observing a signal.

    Emits ``kind=JournalRecordKind.CONTROL`` with the signal's class
    mapped into the canonical ``signal_kind`` enum and the observing
    stage stamped into ``data["observed_stage"]`` so filtering by stage
    finds it.  The ``signal_id`` is preserved so
    upstream fan-out across stages can be correlated.
    """
    if ctx.journal is None:
        return
    signal_cls = type(signal).__name__
    signal_kind = _SIGNAL_KIND_BY_CLASS.get(signal_cls, signal_cls.lower().replace("signal", ""))
    ctx.journal.append(
        kind=JournalRecordKind.CONTROL,
        name="control_signal",
        session_id=ctx.session_id,
        turn_id=turn_id,
        data={
            "stage": stage,
            "observed_stage": stage,
            "signal_kind": signal_kind,
            "signal_id": getattr(signal, "signal_id", ""),
            "direction": direction,
            "cause": cause,
        },
    )
