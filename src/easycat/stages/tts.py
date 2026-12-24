"""TTSStage — wraps a TTSProvider with journal recording and audio capture."""

from __future__ import annotations

import contextlib
import inspect
import time
from collections.abc import AsyncIterator
from typing import Any

from easycat._turn_context import TurnContext
from easycat.runtime.context import RunContext
from easycat.stages._capture import (
    audio_capture_allowed,
    audio_frame_fields,
    captures_verbose_stage_io,
    put_artifact_async,
)
from easycat.stages._provider_stage import ProviderStage
from easycat.stages.base import (
    StageStateSnapshot,
    journal_append_event_async,
    journal_ctx,
)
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

    async def execute(self, input: Any, ctx: RunContext, turn: TurnContext) -> Any:
        ctx = journal_ctx(ctx, self._journal)
        capture_enabled = captures_verbose_stage_io(ctx)
        started = time.perf_counter()
        state_before = self.snapshot_state() if capture_enabled else None
        start_sequence = None
        if capture_enabled:
            start_sequence = await journal_append_event_async(
                ctx,
                stage=self.name,
                name="stage_start",
                turn_id=turn.id,
                state_before=state_before,
                data_extra=_tts_input_fields(input),
            )
        try:
            result = self._provider.synthesize(input)
        except Exception as exc:
            self._record_failure(
                exc,
                ctx,
                turn.id,
                started=started,
                sequence=start_sequence,
                state_before=state_before,
            )
            raise

        if isinstance(result, AsyncIterator) or inspect.isasyncgen(result):
            if not capture_enabled:
                return self._wrap_stream_without_capture(result, ctx, turn.id)
            return self._wrap_stream(result, ctx, turn.id, state_before, start_sequence)

        if capture_enabled:
            await journal_append_event_async(
                ctx,
                stage=self.name,
                name="stage_complete",
                turn_id=turn.id,
                state_before=state_before,
                state_after=self.snapshot_state(),
                data_extra={"elapsed_ms": (time.perf_counter() - started) * 1000},
            )
        return result

    @contextlib.asynccontextmanager
    async def _observed_stream(
        self,
        stream: Any,
        ctx: RunContext,
        turn_id: str,
        *,
        started: float,
        sequence: int | None = None,
        state_before: StageStateSnapshot | None = None,
    ) -> AsyncIterator[None]:
        """Trace, time, and close *stream* around its consumer's loop."""
        outcome = "pass"
        try:
            with self._span_if_tracing("easycat.tts.synthesize"):
                yield
        except Exception as exc:
            outcome = "fail"
            self._record_failure(
                exc,
                ctx,
                turn_id,
                started=started,
                sequence=sequence,
                state_before=state_before,
            )
            raise
        finally:
            await self._close_stream(stream)
            self._record_latency(started, outcome)

    async def _wrap_stream_without_capture(
        self,
        stream: Any,
        ctx: RunContext,
        turn_id: str,
    ) -> AsyncIterator[Any]:
        """Stream provider events without recording their audio."""
        async with self._observed_stream(stream, ctx, turn_id, started=time.perf_counter()):
            async for event in stream:
                yield event

    async def _wrap_stream(
        self,
        stream: Any,
        ctx: RunContext,
        turn_id: str,
        state_before: StageStateSnapshot | None,
        start_sequence: int | None,
    ) -> AsyncIterator[Any]:
        """Iterate *stream*, capture audio bytes per frame, yield each event.

        Each TTSEvent with audio gets a ``tts_frame`` journal record with
        ``output_ref`` pointing at the captured bytes.  Byte-identical
        replay walks these records in order and concatenates the blobs.
        """
        frame_count = 0
        total_bytes = 0
        started = time.perf_counter()
        async with self._observed_stream(
            stream,
            ctx,
            turn_id,
            started=started,
            sequence=start_sequence,
            state_before=state_before,
        ):
            async for event in stream:
                audio = getattr(event, "audio", None)
                audio_bytes = getattr(audio, "data", None)
                if audio_bytes:
                    output_ref = await put_artifact_async(
                        ctx,
                        audio_bytes,
                        capture_allowed=audio_capture_allowed(ctx, audio),
                    )
                    await journal_append_event_async(
                        ctx,
                        stage=self.name,
                        name="tts_frame",
                        turn_id=turn_id,
                        output_ref=output_ref,
                        data_extra={**audio_frame_fields(audio), "frame_index": frame_count},
                    )
                    frame_count += 1
                    total_bytes += len(audio_bytes)
                yield event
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

    @staticmethod
    async def _close_stream(stream: Any) -> None:
        """Forward early wrapper close/cancellation to the provider iterator."""
        aclose = getattr(stream, "aclose", None)
        if callable(aclose):
            with contextlib.suppress(Exception):
                await aclose()
