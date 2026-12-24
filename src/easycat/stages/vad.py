"""VADStage — wraps a VADProvider with journal recording and input capture."""

from __future__ import annotations

import dataclasses
import logging
from typing import Any

from easycat._audio_utils import AudioFrameAligner, to_mono_chunk
from easycat._turn_context import TurnContext
from easycat.audio_format import AudioChunk
from easycat.integrations.agents._helpers import aclose_quietly
from easycat.runtime.context import RunContext
from easycat.runtime.replay import ReplayCassette, ReplayFidelity, ReplaySpec
from easycat.stages._capture import audio_capture_allowed, set_audio_capture_allowed
from easycat.stages._provider_stage import (
    DecisionStage,
    replay_recorded_output,
)
from easycat.stages.base import live_replay_input

logger = logging.getLogger(__name__)


def _serialize_event(event: Any) -> dict[str, Any]:
    """Serialize a VAD event into a replay-reconstructable descriptor.

    Records the event's class name under ``type`` and, when the event is
    a dataclass, its fields (timestamps, correlation ids, speech/silence
    boundaries, probabilities) so ARTIFACT replay can rebuild the event
    rather than recovering only its class name.
    """
    descriptor: dict[str, Any] = {"type": type(event).__name__}
    if dataclasses.is_dataclass(event) and not isinstance(event, type):
        descriptor["fields"] = dataclasses.asdict(event)
    return descriptor


class VADStage(DecisionStage):
    """Stage wrapper around a :class:`VADProvider`.

    ``execute`` runs the provider on a single chunk, captures the raw
    input bytes as an ``input_ref`` artifact for LIVE-fidelity replay,
    and returns the list of events emitted.  ``stage_complete`` carries
    a serialized descriptor per event in ``data["events"]`` — each a
    dict of the event's ``type`` plus its dataclass fields (timestamps,
    correlation ids, etc.) — so ARTIFACT replay can reconstruct the VAD
    output without re-running the model.
    """

    name = "vad"
    surface = "stt"

    _MAX_EVENTS_PER_CHUNK: int = 64

    def __init__(self, provider: Any) -> None:
        super().__init__(provider)
        self._input_frame_aligner = AudioFrameAligner()

    async def execute(self, input: Any, ctx: RunContext, turn: TurnContext) -> list[Any]:
        if isinstance(input, AudioChunk) and (
            input.format.encoding != "pcm" or input.format.sample_width != 2
        ):
            raise ValueError(
                "VAD requires PCM16 audio "
                f"(got encoding={input.format.encoding!r}, "
                f"sample_width={input.format.sample_width!r})"
            )
        events: list[Any] = []
        async with self._recorded_call(ctx, turn, audio=input, span="easycat.vad.detect") as call:
            stream = self._provider.process(self._mono_frames(input, ctx))
            try:
                async for event in stream:
                    events.append(event)
                    if len(events) >= self._MAX_EVENTS_PER_CHUNK:
                        logger.warning(
                            "VAD provider yielded too many events for a single chunk; truncating"
                        )
                        break
            finally:
                # ``async for`` does not close the provider's generator on ``break``.
                await aclose_quietly(stream)
            if events:
                self._last_decision = type(events[-1]).__name__
            call.fields = {"events": [_serialize_event(event) for event in events]}
        return events

    def _mono_frames(self, input: Any, ctx: RunContext) -> Any:
        """Return *input* as the whole mono frames that VAD backends expect.

        Backends read the bytes as flat int16 mono. Whole source frames come
        first, so a transport chunk that splits an interleaved frame cannot
        lose or cross-pair channel samples. The recording keeps the bytes and
        channel layout that arrived.
        """
        if not isinstance(input, AudioChunk):
            return input
        frames = self._input_frame_aligner.align(input)
        if frames.format.channels > 1:
            frames = to_mono_chunk(frames)
            set_audio_capture_allowed(frames, audio_capture_allowed(ctx, input))
        return frames

    def replay(
        self,
        spec: ReplaySpec,
        cassette: ReplayCassette | None = None,
    ) -> Any:
        """Replay VAD stage.

        ``ARTIFACT`` returns the captured frame events from the
        cassette (or ``spec.overrides["events"]``).  ``LIVE`` returns
        the captured input audio for re-execution against a fresh VAD
        backend.
        """
        if spec.fidelity is ReplayFidelity.LIVE:
            return live_replay_input(spec, cassette)
        return replay_recorded_output(spec, cassette, "events", "result", blob="never", default=[])
