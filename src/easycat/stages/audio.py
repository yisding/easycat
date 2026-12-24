"""AudioStage — wraps EchoCanceller + NoiseReducer with journal recording."""

from __future__ import annotations

from typing import Any

from easycat._turn_context import TurnContext
from easycat.runtime.context import RunContext
from easycat.runtime.records import AEC_REFERENCE_FRAME_NAME
from easycat.runtime.replay import ReplayCassette, ReplayFidelity, ReplaySpec
from easycat.stages._capture import (
    audio_capture_allowed,
    audio_frame_fields,
    captures_verbose_stage_io,
    set_audio_capture_allowed,
    store_audio,
)
from easycat.stages._provider_stage import (
    ProviderStage,
    replay_recorded_output,
)
from easycat.stages.base import journal_append_event_async, live_replay_input


class AudioStage(ProviderStage):
    """Stage wrapper around :class:`EchoCanceller` and :class:`NoiseReducer`.

    ``execute`` feeds the input chunk through the AEC → NR chain: echo
    cancellation runs on the raw mic signal *before* noise reduction
    because NR's nonlinear processing breaks AEC convergence. It records
    the raw input bytes as ``input_ref`` on ``stage_start`` and the
    processed output as ``output_ref`` on ``stage_complete`` so LIVE
    replay can re-drive a fresh NR backend and ARTIFACT replay can skip
    processing entirely.
    """

    name = "audio"
    surface = "stt"

    def __init__(self, provider: Any, *, echo_canceller: Any = None) -> None:
        super().__init__(provider)
        self._echo_canceller = echo_canceller

    async def execute(self, input: Any, ctx: RunContext, turn: TurnContext) -> Any:
        async with self._recorded_call(ctx, turn, audio=input) as call:
            chunk = input
            # Naming the component in flight attributes a raised exception to
            # the one that failed, not always to the noise reducer.
            if self._echo_canceller is not None:
                call.provider = type(self._echo_canceller).__name__.lower()
                chunk = await self._echo_canceller.process(chunk)
            call.provider = self._provider_name()
            result = await self._provider.process(chunk)
            set_audio_capture_allowed(result, audio_capture_allowed(ctx, input))
            call.audio = result
        return result

    async def record_reference(
        self,
        chunk: Any,
        ctx: RunContext,
        turn: TurnContext,
    ) -> None:
        """Journal one AEC far-end reference frame (the bot playback fed to AEC).

        The reference (far-end) audio handed to the echo canceller is the one
        leg of the AEC chain that the pipeline never journals on its own: the
        captured mic-in lands as the audio stage's ``stage_start`` ``input_ref``
        and the post-AEC result as its ``stage_complete`` ``output_ref``, but
        the bot's own playback subtracted from the mic is fed straight into the
        canceller as a delivery side effect.  Capturing it under
        :data:`AEC_REFERENCE_FRAME_NAME` (mirroring TTSStage's ``tts_frame``)
        lets the debugger align all three tracks on the timeline and compute
        ERLE / double-talk / self-echo.

        This is best-effort and additive: the caller invokes it only when AEC
        is enabled and an artifact store is present, and when there is nothing
        to store (no store, empty payload, or over the size cap) the frame is
        simply skipped — no record, no raise.  A capture failure must never
        disturb the live audio delivery path.
        """
        if not captures_verbose_stage_io(ctx):
            return
        ref = await store_audio(ctx, chunk)
        if ref is None:
            return
        await journal_append_event_async(
            ctx,
            stage=self.name,
            name=AEC_REFERENCE_FRAME_NAME,
            turn_id=turn.id,
            output_ref=ref,
            data_extra=audio_frame_fields(chunk),
        )

    def _state_fields(self) -> dict[str, Any]:
        fields: dict[str, Any] = {"noise_reducer": type(self._provider).__name__}
        if self._echo_canceller is not None:
            fields["echo_canceller"] = type(self._echo_canceller).__name__
        return fields

    def replay(
        self,
        spec: ReplaySpec,
        cassette: ReplayCassette | None = None,
    ) -> Any:
        """Replay Audio (NR/AEC) stage.

        ``ARTIFACT`` returns the captured processed audio from the
        cassette's output ref.  ``LIVE`` returns the raw input bytes so
        the caller can re-run the NR/AEC pipeline against a backend at
        the same version.
        """
        if spec.fidelity is ReplayFidelity.LIVE:
            return live_replay_input(spec, cassette)
        return replay_recorded_output(spec, cassette, "audio", "result", blob="first")
