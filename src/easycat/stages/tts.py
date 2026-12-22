"""TTSStage — wraps a TTSProvider with journal recording and audio capture."""

from __future__ import annotations

import contextlib
import inspect
import time
from collections.abc import AsyncIterator
from typing import Any

from easycat._turn_context import TurnContext
from easycat.runtime.context import RunContext
from easycat.runtime.replay import ReplayCassette, ReplayFidelity, ReplaySpec
from easycat.stages._capture import (
    audio_capture_allowed,
    audio_frame_fields,
    captures_verbose_stage_io,
    put_artifact_async,
)
from easycat.stages._provider_stage import (
    ProviderStage,
    replay_recorded_output,
)
from easycat.stages.base import (
    StageStateSnapshot,
    journal_append_event_async,
    journal_ctx,
    live_replay_input,
)
from easycat.tts.input import TTSInput, TTSInputFormat


def _tts_input_fields(input: Any) -> dict[str, Any]:
    """Return the ``stage_start`` fields that let LIVE replay re-synthesize.

    Records the text to synthesize as ``input`` (what
    :func:`live_replay_input` reads) and, for a :class:`TTSInput`, its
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


def _live_replay_tts_input(spec: ReplaySpec, cassette: ReplayCassette | None) -> Any:
    """Rebuild the text a recorded TTS turn synthesized, for LIVE replay.

    A session synthesizes one turn in several chunks (one ``execute`` per
    sentence), so a per-turn cassette holds one ``stage_start`` per chunk.
    Every chunk's recorded ``input`` is used, in journal order, so LIVE
    replay covers the same speech that ARTIFACT replay's concatenated
    ``tts_frame`` bytes do. Chunks keep their own whitespace, so plain
    text chunks are joined with ``""``.

    Returns ``spec.overrides["input"]`` when given. Otherwise returns a
    ``str`` when every chunk is plain text, a :class:`TTSInput` with
    ``format="ssml"`` for a single SSML chunk, and a ``tuple`` of
    :class:`TTSInput` (one per chunk) when several chunks include SSML,
    because separate SSML documents cannot be joined into one. Cassettes
    without recorded ``input`` text fall back to :func:`live_replay_input`.
    """
    if "input" in spec.overrides:
        return spec.overrides["input"]
    if cassette is not None:
        chunks: list[TTSInput] = []
        for record in cassette.records_named("stage_start"):
            data = record.get("data") or {}
            if not isinstance(data, dict):
                continue
            text = data.get("input")
            if not isinstance(text, str):
                continue
            fmt: TTSInputFormat = "ssml" if data.get("input_format") == "ssml" else "plain"
            chunks.append(TTSInput(text=text, format=fmt))
        if chunks:
            if all(chunk.format == "plain" for chunk in chunks):
                return "".join(chunk.text for chunk in chunks)
            if len(chunks) == 1:
                return chunks[0]
            return tuple(chunks)
    return live_replay_input(spec, cassette, source="data_input")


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
        """Stream provider events without constructing replay-only metadata."""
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

    def replay(
        self,
        spec: ReplaySpec,
        cassette: ReplayCassette | None = None,
    ) -> Any:
        """Replay TTS stage.

        ``ARTIFACT``/``SIMULATED`` returns the captured audio bytes —
        preferring concatenated ``tts_frame`` blobs when the cassette
        has them, falling back to ``spec.overrides["audio"]`` or the
        legacy ``stage_complete`` output ref.  ``LIVE`` returns the
        captured input of every synthesis chunk in the cassette so the
        caller can re-run synthesis on a fresh provider: the joined
        ``str`` for plain text, or :class:`TTSInput` values that keep
        the SSML format (see :func:`_live_replay_tts_input`).
        """
        if spec.fidelity is ReplayFidelity.LIVE:
            return _live_replay_tts_input(spec, cassette)

        if cassette is not None and not spec.overrides.keys() & {"audio", "result"}:
            blobs = [
                cassette.blob(record.get("output_ref"))
                for record in cassette.records_named("tts_frame")
            ]
            concatenated = b"".join(blob for blob in blobs if blob is not None)
            if concatenated:
                return concatenated
        return replay_recorded_output(
            spec, cassette, "audio", "audio_bytes", "result", blob="first"
        )
