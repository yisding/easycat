"""Shared behaviour for stages that wrap one provider.

Concrete stages own what is specific to them: how the provider is called and
which inputs and outputs are captured. Journal records, failures, latency
samples, and state snapshots are the same for every stage and live here.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextlib import AbstractContextManager, asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from typing import Any, Literal

from easycat import _observability as observability
from easycat._turn_context import TurnContext
from easycat.events import _add_exception_notes
from easycat.runtime.context import RunContext
from easycat.runtime.replay import ReplayCassette, ReplaySpec
from easycat.stages._capture import (
    audio_capture_allowed,
    audio_payload_fields,
    captures_verbose_stage_io,
    store_audio,
)
from easycat.stages.base import (
    StageStateSnapshot,
    journal_append_event,
    journal_append_event_async,
)

_MISSING = object()


@dataclass(slots=True)
class ProviderCall:
    """What a stage reports about the provider call it is making.

    ``provider`` names the component currently in flight, so a stage that
    drives more than one can attribute a failure to the one that raised.
    ``result`` labels the latency sample. ``audio`` and ``fields`` are the
    call's output audio and the other data for its ``stage_complete`` record.
    """

    provider: str
    result: str = "pass"
    audio: Any = None
    fields: dict[str, Any] = field(default_factory=dict)


class ProviderStage:
    """Base for the pipeline stages, which add ``execute`` and ``replay``.

    ``surface`` is the observability surface that failures are counted under.
    """

    name: str
    surface: str

    def __init__(self, provider: Any) -> None:
        self._provider = provider

    @asynccontextmanager
    async def _recorded_call(
        self,
        ctx: RunContext,
        turn: TurnContext,
        *,
        audio: Any = None,
        audio_allowed: bool = True,
        fields: dict[str, Any] | None = None,
        span: str | None = None,
        always: bool = False,
    ) -> AsyncIterator[ProviderCall]:
        """Time and record the provider call made in the body.

        Writes ``stage_start`` with the input *audio* and *fields*, then
        ``stage_complete`` with what the body put on the yielded
        :class:`ProviderCall`. Most stages run once per audio frame, so both
        records need ``debug="full"`` unless *always* is set. A failure is
        recorded either way.
        """
        record = always or captures_verbose_stage_io(ctx)
        started = time.perf_counter()
        state_before = self.snapshot_state() if record else None
        sequence: int | None = None
        if record:
            audio_allowed = audio_allowed and audio_capture_allowed(ctx, audio)
            sequence = await journal_append_event_async(
                ctx,
                stage=self.name,
                name="stage_start",
                turn_id=turn.id,
                state_before=state_before,
                input_ref=await store_audio(ctx, audio, allowed=audio_allowed),
                data_extra={**_audio_fields(audio), **(fields or {})},
            )
        call = ProviderCall(self._provider_name())
        try:
            with self._span(span) if span else nullcontext():
                yield call
        except Exception as exc:
            call.result = "fail"
            self._record_failure(
                exc, ctx, turn.id, started=started, sequence=sequence, provider=call.provider
            )
            raise
        finally:
            self._record_latency(started, call.result)
        if record:
            output_ref = await store_audio(ctx, call.audio, allowed=audio_allowed)
            await journal_append_event_async(
                ctx,
                stage=self.name,
                name="stage_complete",
                turn_id=turn.id,
                state_before=state_before,
                state_after=self.snapshot_state(),
                output_ref=output_ref,
                data_extra={
                    **_audio_fields(call.audio),
                    **call.fields,
                    "elapsed_ms": _elapsed_ms(started),
                },
            )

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
        provider: str | None = None,
    ) -> None:
        """Note a provider failure on the exception, the error counter, and the journal."""
        from easycat.debug.bundle import checkpoint_id

        provider = provider or self._provider_name()
        elapsed_ms = _elapsed_ms(started)
        data: dict[str, Any] = {"error": str(exc), "elapsed_ms": elapsed_ms}
        if sequence is not None and sequence >= 0:
            data["input_sequence"] = sequence
            data["input_record_ref"] = checkpoint_id(sequence)
        _add_exception_notes(
            exc,
            stage=self.name,
            provider=provider,
            elapsed_ms=elapsed_ms,
            sequence=data.get("input_sequence"),
            record_key=data.get("input_record_ref"),
        )
        observability.increment_counter(
            "easycat.provider.errors.total",
            attributes={
                "easycat.surface": self.surface,
                "easycat.provider": provider,
                "easycat.error_type": type(exc).__name__,
            },
        )
        journal_append_event(
            ctx,
            stage=self.name,
            name="stage_error",
            turn_id=turn_id,
            state_before=self.snapshot_state(),
            data_extra=data,
        )

    def _record_latency(self, started: float, result: str) -> None:
        if observability.metrics_available():
            observability.record_histogram(
                "easycat.stage.latency",
                time.perf_counter() - started,
                {"easycat.stage": self.name, "easycat.result": result},
            )

    def _span(self, span_name: str) -> AbstractContextManager[Any]:
        return observability.span(
            span_name, {"easycat.stage": self.name, "easycat.surface": self.surface}
        )

    def _span_if_tracing(self, span_name: str) -> AbstractContextManager[Any]:
        """Return a span, or nothing at all on hot streams when tracing is unavailable."""
        return self._span(span_name) if observability.tracing_available() else nullcontext()

    def _state_fields(self) -> dict[str, Any]:
        return {"provider": type(self._provider).__name__}

    def snapshot_state(self) -> StageStateSnapshot:
        return StageStateSnapshot(stage_name=self.name, fields=self._state_fields())


class DecisionStage(ProviderStage):
    """A detector stage whose snapshots carry its most recent decision."""

    def __init__(self, provider: Any) -> None:
        super().__init__(provider)
        self._last_decision: Any = None

    def _state_fields(self) -> dict[str, Any]:
        fields = super()._state_fields()
        if self._last_decision is not None:
            fields["decision"] = self._last_decision
        return fields


def _audio_fields(audio: Any) -> dict[str, Any]:
    return {} if audio is None else audio_payload_fields(audio)


def _elapsed_ms(started: float) -> float:
    return (time.perf_counter() - started) * 1000


def replay_override(spec: ReplaySpec, key: str, default: Any = None) -> Any:
    """Return the caller's ``overrides[key]``, then ``overrides["result"]``, then *default*."""
    overrides = spec.overrides
    return overrides.get(key, overrides.get("result", default))


def replay_recorded_output(
    spec: ReplaySpec,
    cassette: ReplayCassette | None,
    *data_keys: str,
    blob: Literal["first", "last", "never"],
    default: Any = None,
) -> Any:
    """Resolve a stage's captured output for ARTIFACT / SIMULATED replay.

    An override named by the first of *data_keys*, or ``"result"``, wins.
    Otherwise the last ``stage_complete`` record supplies the output, from
    the first of *data_keys* present in its ``data`` and from the artifact
    behind its ``output_ref``. *blob* says which of the two is preferred, or
    that the stage never stores its output as an artifact.
    """
    override = replay_override(spec, data_keys[0], _MISSING)
    if override is not _MISSING:
        return override
    record = None
    if cassette is not None:
        record = cassette.last_record("stage_complete") or cassette.last_record()
    if cassette is None or record is None:
        return default
    stored = None if blob == "never" else cassette.blob(record.get("output_ref"))
    if blob == "first" and stored is not None:
        return stored
    data = record.get("data") or {}
    if isinstance(data, dict):
        for key in data_keys:
            if key in data:
                return data[key]
    return default if stored is None else stored
