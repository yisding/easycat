"""STTStage — wraps an STTProvider with journal recording and input capture."""

from __future__ import annotations

from typing import Any

from easycat.session._run_context import RunContext
from easycat.session._stages.provider_stage import ProviderStage
from easycat.session._turn_context import TurnContext


class STTStage(ProviderStage):
    """Stage wrapper around an :class:`STTProvider`.

    ``execute`` accepts one audio chunk at a time, hands it to the
    provider's ``send_audio``, and journals a ``stage_start`` /
    ``stage_complete`` pair.  The chunk's bytes are stored as an
    artifact and attached to ``stage_start`` via ``input_ref``, so a
    recording holds the exact audio the provider received.
    """

    name = "stt"
    surface = "stt"

    async def execute(self, input: Any, ctx: RunContext, turn: TurnContext) -> Any:
        async with self._recorded_call(ctx, turn, audio=input, span="easycat.stt.stream"):
            await self._provider.send_audio(input)
        return input
