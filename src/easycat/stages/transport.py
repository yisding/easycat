"""TransportStage — wraps a Transport with journal recording and capture."""

from __future__ import annotations

from typing import Any

from easycat import _observability as observability
from easycat._turn_context import TurnContext
from easycat.runtime.context import RunContext
from easycat.runtime.replay import ReplayCassette, ReplayFidelity, ReplaySpec
from easycat.stages._capture import audio_payload, audio_payload_fields
from easycat.stages._provider_stage import (
    ProviderStage,
    replay_recorded_output,
)
from easycat.stages.base import live_replay_input


class TransportStage(ProviderStage):
    """Stage wrapper around a :class:`Transport`.

    ``execute`` wraps the outbound ``send_audio`` call: the chunk's
    bytes are stored as a ``replay_critical`` artifact and attached to
    ``stage_complete`` via ``output_ref``, so a replay can reconstruct
    exactly what the transport pushed toward the client.
    """

    name = "transport"
    surface = "tts"

    async def execute(self, input: Any, ctx: RunContext, turn: TurnContext) -> bool:
        """Send audio through the wrapped transport and return whether it was accepted.

        ``False`` means the transport dropped the chunk, for example because
        the peer is disconnected. A transport that returns ``None`` accepted it.
        """
        async with self._recorded_call(
            ctx, turn, fields=audio_payload_fields(input), span="easycat.transport.send"
        ) as call:
            _count_sent_audio(audio_payload(input))
            accepted = await self._provider.send_audio(input)
            delivered = True if accepted is None else bool(accepted)
            if not delivered:
                call.result = "drop"
            call.audio = input
            call.fields = {"delivered": delivered}
        return delivered

    def replay(
        self,
        spec: ReplaySpec,
        cassette: ReplayCassette | None = None,
    ) -> Any:
        """Replay Transport stage.

        Transport replay is a passthrough cassette. The transport stage
        only ever sends *outbound* frames, which ``execute`` captures
        under the ``stage_complete`` ``output_ref``. Both ``ARTIFACT``
        and ``LIVE`` therefore return those captured outbound frames;
        ``LIVE`` exists so the caller can push them through a fresh
        transport (for offline analysis, not a real socket).
        """
        if spec.fidelity is ReplayFidelity.LIVE:
            return live_replay_input(
                spec, cassette, record_name="stage_complete", source="output_ref"
            )
        return replay_recorded_output(spec, cassette, "data", "result", blob="first")


def _count_sent_audio(payload: Any) -> None:
    if not observability.metrics_available() or not isinstance(payload, (bytes, bytearray)):
        return
    surface = {"easycat.surface": "tts"}
    observability.increment_counter(
        "easycat.audio.bytes.total", value=len(payload), attributes=surface
    )
    observability.increment_counter("easycat.audio.frames.total", attributes=surface)
