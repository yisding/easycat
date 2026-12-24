"""TransportStage — wraps a Transport with journal recording and capture."""

from __future__ import annotations

from typing import Any

from easycat._internal import telemetry as observability
from easycat.session._run_context import RunContext
from easycat.session._stages.capture import audio_payload, audio_payload_fields
from easycat.session._stages.provider_stage import ProviderStage
from easycat.session._turn_context import TurnContext


class TransportStage(ProviderStage):
    """Stage wrapper around a :class:`Transport`.

    ``execute`` wraps the outbound ``send_audio`` call: the chunk's
    bytes are stored as an artifact and attached to ``stage_complete``
    via ``output_ref``, so a recording holds exactly what the transport
    pushed toward the client.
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


def _count_sent_audio(payload: Any) -> None:
    if not observability.metrics_available() or not isinstance(payload, (bytes, bytearray)):
        return
    surface = {"easycat.surface": "tts"}
    observability.increment_counter(
        "easycat.audio.bytes.total", value=len(payload), attributes=surface
    )
    observability.increment_counter("easycat.audio.frames.total", attributes=surface)
