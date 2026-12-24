"""TTSStage — wraps a TTSProvider with journal recording and audio capture."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from typing import Any

from easycat._turn_context import TurnContext
from easycat.integrations.agents._helpers import aclose_quietly
from easycat.runtime.context import RunContext
from easycat.runtime.replay import ReplayCassette, ReplayFidelity, ReplaySpec
from easycat.stages._capture import (
    audio_frame_fields,
    captures_verbose_stage_io,
    store_audio,
)
from easycat.stages._provider_stage import (
    ProviderStage,
    replay_recorded_output,
)
from easycat.stages.base import (
    StageStateSnapshot,
    journal_append_event_async,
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
