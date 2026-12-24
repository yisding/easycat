"""TTSStage — wraps a TTSProvider with journal recording and audio capture."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from typing import Any

from easycat._internal.concurrency import aclose_quietly
from easycat.session._run_context import RunContext
from easycat.session._stages.capture import (
    audio_frame_fields,
    captures_verbose_stage_io,
    store_audio,
)
from easycat.session._stages.provider_stage import ProviderStage
from easycat.session._stages.records import (
    StageStateSnapshot,
    journal_append_event_async,
)
from easycat.session._turn_context import TurnContext
from easycat.tts.input import TTSInput


def _tts_input_fields(input: Any) -> dict[str, Any]:
    """Return the ``stage_start`` fields that say what was synthesized.

    Records the text as ``input`` and, for a :class:`TTSInput`, its
    ``format`` as ``input_format`` so SSML and plain text stay distinct.
    A ``TTSInput`` must not be ``str()``-ed: that would record the
    dataclass repr instead of the text.
    """
    if isinstance(input, str):
        return {"input": input}
    if isinstance(input, TTSInput):
        return {"input": input.text, "input_format": input.format}
    text = getattr(input, "text", None)
    return {"input": text if isinstance(text, str) else str(input)}


class TTSStage(ProviderStage):
    """Stage wrapper around a :class:`TTSProvider`.

    Records one ``stage_start`` at synthesis start and one
    ``stage_complete`` at stream end.  Each audio-bearing TTS event
    emits an additional ``tts_frame`` record whose ``output_ref`` points
    at the chunk's bytes in the artifact store — concatenating those
    blobs in journal order reproduces the outbound stream bit-for-bit.
    """

    name = "tts"
    surface = "tts"

    async def execute(self, input: Any, ctx: RunContext, turn: TurnContext) -> AsyncIterator[Any]:
        started = time.perf_counter()
        capture = captures_verbose_stage_io(ctx)
        state_before = self.snapshot_state() if capture else None
        sequence = None
        if capture:
            sequence = await journal_append_event_async(
                ctx,
                stage=self.name,
                name="stage_start",
                turn_id=turn.id,
                state_before=state_before,
                data_extra=_tts_input_fields(input),
            )
        try:
            events = self._provider.synthesize(input)
        except Exception as exc:
            self._record_failure(exc, ctx, turn.id, started=started, sequence=sequence)
            raise
        return self._stream(events, ctx, turn.id, capture, state_before, sequence)

    async def _stream(
        self,
        events: AsyncIterator[Any],
        ctx: RunContext,
        turn_id: str,
        capture: bool,
        state_before: StageStateSnapshot | None,
        sequence: int | None,
    ) -> AsyncIterator[Any]:
        """Yield the provider's events, recording each frame's audio when *capture* is set."""
        started = time.perf_counter()
        outcome = "pass"
        frame_count = 0
        total_bytes = 0
        try:
            with self._span_if_tracing("easycat.tts.synthesize"):
                async for event in events:
                    audio = getattr(event, "audio", None) if capture else None
                    if audio is not None and audio.data:
                        await self._record_frame(audio, ctx, turn_id, frame_count)
                        frame_count += 1
                        total_bytes += len(audio.data)
                    yield event
        except Exception as exc:
            outcome = "fail"
            self._record_failure(exc, ctx, turn_id, started=started, sequence=sequence)
            raise
        finally:
            # A consumer that stops early must also stop the provider's stream.
            await aclose_quietly(events)
            self._record_latency(started, outcome)
        if capture:
            await journal_append_event_async(
                ctx,
                stage=self.name,
                name="stage_complete",
                turn_id=turn_id,
                state_before=state_before,
                state_after=self.snapshot_state(),
                data_extra={
                    "frame_count": frame_count,
                    "total_bytes": total_bytes,
                    "elapsed_ms": (time.perf_counter() - started) * 1000,
                },
            )

    async def _record_frame(
        self, audio: Any, ctx: RunContext, turn_id: str, frame_index: int
    ) -> None:
        await journal_append_event_async(
            ctx,
            stage=self.name,
            name="tts_frame",
            turn_id=turn_id,
            output_ref=await store_audio(ctx, audio),
            data_extra={**audio_frame_fields(audio), "frame_index": frame_index},
        )
