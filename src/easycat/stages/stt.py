"""STTStage — wraps an STTProvider with journal recording and input capture."""

from __future__ import annotations

import time
from typing import Any

from easycat._turn_context import TurnContext
from easycat.runtime.context import RunContext
from easycat.stages._capture import (
    audio_capture_allowed,
    audio_payload,
    audio_payload_fields,
    captures_verbose_stage_io,
    put_artifact_async,
)
from easycat.stages._provider_stage import ProviderStage
from easycat.stages.base import journal_append_event_async, journal_ctx


class STTStage(ProviderStage):
    """Stage wrapper around an :class:`STTProvider`.

    ``execute`` accepts one audio chunk at a time, hands it to the
    provider's ``send_audio``, and journals a ``stage_start`` /
    ``stage_complete`` pair.  The chunk's bytes are stored as a
    ``replay_critical`` artifact and attached to ``stage_start`` via
    ``input_ref``, so a recording holds the exact audio the provider
    received.
    """

    name = "stt"
    surface = "stt"

    async def execute(self, input: Any, ctx: RunContext, turn: TurnContext) -> Any:
        ctx = journal_ctx(ctx, self._journal)
        started = time.perf_counter()
        state_before = self.snapshot_state()
        capture_detail = captures_verbose_stage_io(ctx)
        with self._span("easycat.stt.stream"):
            start_sequence: int | None = None
            if capture_detail:
                input_ref = await put_artifact_async(
                    ctx,
                    audio_payload(input),
                    capture_allowed=audio_capture_allowed(ctx, input),
                )
                start_sequence = await journal_append_event_async(
                    ctx,
                    stage=self.name,
                    name="stage_start",
                    turn_id=turn.id,
                    state_before=state_before,
                    input_ref=input_ref,
                    data_extra=audio_payload_fields(input),
                )
            with self._observed_call(
                ctx,
                turn.id,
                started=started,
                sequence=start_sequence,
                state_before=state_before,
            ):
                await self._provider.send_audio(input)
            if capture_detail:
                await journal_append_event_async(
                    ctx,
                    stage=self.name,
                    name="stage_complete",
                    turn_id=turn.id,
                    state_before=state_before,
                    state_after=self.snapshot_state(),
                    data_extra={"elapsed_ms": (time.perf_counter() - started) * 1000},
                )
            return input
