"""What the pipeline stages write to the journal, and how."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from easycat.runtime.context import RunContext
from easycat.runtime.journal import append_journal_record_async
from easycat.runtime.nondeterministic import NONDETERMINISTIC_FIELDS  # noqa: F401  (re-export)
from easycat.runtime.record_contracts import validate_builtin_record
from easycat.runtime.records import JournalRecordKind

if TYPE_CHECKING:
    # Annotation-only: ``runtime.replay`` imports the stages, which import this module.
    from easycat.runtime.replay import ReplayCassette, ReplaySpec


@dataclass(frozen=True)
class StageStateSnapshot:
    """Serialisable snapshot of a stage's internal state."""

    stage_name: str
    fields: dict[str, Any] = field(default_factory=dict)
    state_ref: str | None = None


def journal_append_event(
    ctx: RunContext,
    *,
    stage: str,
    name: str,
    turn_id: str | None = None,
    state_before: StageStateSnapshot | None = None,
    state_after: StageStateSnapshot | None = None,
    input_ref: str | None = None,
    output_ref: str | None = None,
    data_extra: dict[str, Any] | None = None,
) -> int | None:
    """Append one stage record and return its sequence, or ``None`` without a journal."""
    if ctx.journal is None:
        return None
    return ctx.journal.append(
        kind=JournalRecordKind.EVENT,
        name=name,
        session_id=ctx.session_id,
        turn_id=turn_id,
        data=_record_data(name, stage, state_before, state_after, data_extra),
        input_ref=input_ref,
        output_ref=output_ref,
    )


async def journal_append_event_async(
    ctx: RunContext,
    *,
    stage: str,
    name: str,
    turn_id: str | None = None,
    state_before: StageStateSnapshot | None = None,
    state_after: StageStateSnapshot | None = None,
    input_ref: str | None = None,
    output_ref: str | None = None,
    data_extra: dict[str, Any] | None = None,
) -> int | None:
    """:func:`journal_append_event` for the audio loop: a write to disk runs in a thread."""
    if ctx.journal is None:
        return None
    return await append_journal_record_async(
        ctx.journal,
        kind=JournalRecordKind.EVENT,
        name=name,
        session_id=ctx.session_id,
        turn_id=turn_id,
        data=_record_data(name, stage, state_before, state_after, data_extra),
        input_ref=input_ref,
        output_ref=output_ref,
    )


def _record_data(
    name: str,
    stage: str,
    state_before: StageStateSnapshot | None,
    state_after: StageStateSnapshot | None,
    data_extra: dict[str, Any] | None,
) -> dict[str, Any]:
    """Build the record's JSON-safe ``data``, checked against its documented contract."""
    data: dict[str, Any] = {"stage": stage}
    if state_before is not None:
        data["state_before"] = str(state_before)
    if state_after is not None:
        data["state_after"] = str(state_after)
    data.update(data_extra or {})
    validate_builtin_record(name=name, kind=JournalRecordKind.EVENT, data=data)
    return data


def live_replay_input(
    spec: ReplaySpec,
    cassette: ReplayCassette | None,
    *,
    record_name: str = "stage_start",
    source: Literal["input_ref", "output_ref", "data_input"] = "input_ref",
) -> Any:
    """Resolve a stage's LIVE-fidelity replay input.

    Shared prologue for every stage's ``replay`` LIVE branch: an explicit
    ``spec.overrides["input"]`` wins, otherwise the cassette's last
    ``record_name`` record (falling back to its last record) supplies the
    captured input.  ``source`` selects the extraction — the blob behind
    the record's ``input_ref`` / ``output_ref`` artifact ref, or the
    inline ``data["input"]`` string.
    """
    overrides = spec.overrides
    if "input" in overrides:
        return overrides["input"]
    if cassette is not None:
        record = cassette.last_record(record_name) or cassette.last_record()
        if record is not None:
            if source == "data_input":
                data = record.get("data") or {}
                if isinstance(data, dict) and "input" in data:
                    return data["input"]
            else:
                blob = cassette.blob(record.get(source))
                if blob is not None:
                    return blob
    return None
