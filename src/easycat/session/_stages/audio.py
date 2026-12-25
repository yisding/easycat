"""AudioStage — wraps EchoCanceller + NoiseReducer with journal recording."""

from __future__ import annotations

from typing import Any

from easycat.journal.records import AEC_REFERENCE_FRAME_NAME
from easycat.session._run_context import RunContext
from easycat.session._stages.capture import (
    audio_capture_allowed,
    audio_frame_fields,
    captures_verbose_stage_io,
    set_audio_capture_allowed,
    store_audio,
)
from easycat.session._stages.provider_stage import ProviderStage
from easycat.session._stages.records import journal_append_event_async
from easycat.session._turn_context import TurnContext


class AudioStage(ProviderStage):
    """Stage wrapper around :class:`EchoCanceller` and :class:`NoiseReducer`.

    ``execute`` feeds the input chunk through the AEC → NR chain: echo
    cancellation runs on the raw mic signal *before* noise reduction
    because NR's nonlinear processing breaks AEC convergence. It records
    the raw input bytes as ``input_ref`` on ``stage_start`` and the
    processed output as ``output_ref`` on ``stage_complete``, so a
    recording holds the audio from before and after cleaning.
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
        """Journal a frame of what the echo canceller subtracts from the microphone.

        The microphone and the result are in the records of this stage. With this
        one the debugger shows all three, and how much echo is left.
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
