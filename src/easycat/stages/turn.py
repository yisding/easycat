"""TurnStage — wraps SmartTurn with journal recording and capture."""

from __future__ import annotations

import dataclasses
import time
from typing import Any

from easycat._turn_context import TurnContext
from easycat.runtime.context import RunContext
from easycat.stages._capture import (
    audio_input_capture_allowed,
    put_artifact_async,
)
from easycat.stages._provider_stage import DecisionStage
from easycat.stages.base import journal_append_event, journal_ctx


class TurnStage(DecisionStage):
    """Stage wrapper around :class:`SmartTurnProvider`.

    ``execute`` runs SmartTurn's endpoint classifier on an audio window.
    The raw input audio is captured as ``input_ref`` on ``stage_start``
    and the classifier's ``prediction`` + ``probability`` (the two
    fields of :class:`SmartTurnResult`) on ``stage_complete``.
    """

    name = "turn"
    surface = "stt"

    async def execute(self, input: Any, ctx: RunContext, turn: TurnContext) -> Any:
        ctx = journal_ctx(ctx, self._journal)
        started = time.perf_counter()
        state_before = self.snapshot_state()
        provider_input = _materialize_one_shot_iterable(input)
        audio_bytes = _concat_chunks(provider_input)
        input_ref = await put_artifact_async(
            ctx,
            audio_bytes,
            capture_allowed=audio_input_capture_allowed(ctx, provider_input),
        )
        start_sequence = journal_append_event(
            ctx,
            stage=self.name,
            name="stage_start",
            turn_id=turn.id,
            state_before=state_before,
            input_ref=input_ref,
            data_extra={
                "audio_bytes": len(audio_bytes),
            },
        )
        with self._observed_call(
            ctx,
            turn.id,
            started=started,
            sequence=start_sequence,
            state_before=state_before,
        ):
            result = await self._provider.detect(provider_input)
        fields: dict[str, Any] = {}
        if isinstance(result, dict):
            fields = result
        elif dataclasses.is_dataclass(result) and not isinstance(result, type):
            fields = dataclasses.asdict(result)
        complete_extra: dict[str, Any] = {
            key: fields[key] for key in ("prediction", "probability") if key in fields
        }
        # State snapshots carry the last prediction.
        self._last_decision = fields.get("prediction", self._last_decision)
        complete_extra["elapsed_ms"] = (time.perf_counter() - started) * 1000
        journal_append_event(
            ctx,
            stage=self.name,
            name="stage_complete",
            turn_id=turn.id,
            state_before=state_before,
            state_after=self.snapshot_state(),
            data_extra=complete_extra,
        )
        return result


def _concat_chunks(input_: Any) -> bytes:
    """Flatten the smart-turn input into a single byte string.

    SmartTurn is typically fed an iterable of ``AudioChunk``s but some
    callers hand over a single chunk or raw ``bytes``; accept all three
    shapes without forcing the caller into a normaliser.
    """
    if input_ is None:
        return b""
    if isinstance(input_, (bytes, bytearray)):
        return bytes(input_)
    data = getattr(input_, "data", None)
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    try:
        pieces: list[bytes] = []
        for item in input_:
            chunk_data = getattr(item, "data", None)
            if isinstance(chunk_data, (bytes, bytearray)):
                pieces.append(bytes(chunk_data))
            elif isinstance(item, (bytes, bytearray)):
                pieces.append(bytes(item))
        return b"".join(pieces)
    except TypeError:
        return b""


def _materialize_one_shot_iterable(input_: Any) -> Any:
    """Snapshot iterator inputs once so capture and detection see identical audio."""
    try:
        iterator = iter(input_)
    except TypeError:
        return input_
    if iterator is input_:
        return list(iterator)
    return input_
