"""STTStage — wraps an STTProvider with journal recording and input capture."""

from __future__ import annotations

from typing import Any

from easycat._turn_context import TurnContext
from easycat.runtime.context import RunContext
from easycat.runtime.replay import ReplayCassette, ReplayFidelity, ReplaySpec
from easycat.stages._provider_stage import (
    ProviderStage,
    replay_recorded_output,
)
from easycat.stages.base import live_replay_input


class STTStage(ProviderStage):
    """Stage wrapper around an :class:`STTProvider`.

    ``execute`` accepts one audio chunk at a time, hands it to the
    provider's ``send_audio``, and journals a ``stage_start`` /
    ``stage_complete`` pair.  The chunk's bytes are stored as a
    ``replay_critical`` artifact and attached to ``stage_start`` via
    ``input_ref`` so a LIVE-fidelity replay can re-drive a fresh STT
    provider from the original audio.
    """

    name = "stt"
    surface = "stt"

    async def execute(self, input: Any, ctx: RunContext, turn: TurnContext) -> Any:
        async with self._recorded_call(ctx, turn, audio=input, span="easycat.stt.stream"):
            await self._provider.send_audio(input)
        return input

    def replay(
        self,
        spec: ReplaySpec,
        cassette: ReplayCassette | None = None,
    ) -> Any:
        """Replay STT stage.

        Precedence: explicit ``spec.overrides["transcript"]`` wins (the
        escape hatch for unit tests), otherwise the cassette's last
        ``stage_complete`` record supplies the transcript. For ``LIVE``
        fidelity, the stage returns the captured input bytes so the caller
        can re-run ``send_audio`` on a fresh provider.

        Caveat: this stage's own ``execute`` does not journal the
        transcript (STT results arrive asynchronously via the event bus,
        ``STTFinal``, outside ``execute``), so a real recording's
        ``stage_complete`` may not carry one — the cassette read below
        primarily serves ``SIMULATED`` and synthetic cassettes that do.
        """
        if spec.fidelity is ReplayFidelity.LIVE:
            return live_replay_input(spec, cassette)
        return replay_recorded_output(spec, cassette, "transcript", "text", "result", blob="last")
