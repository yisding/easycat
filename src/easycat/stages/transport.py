"""TransportStage — wraps a Transport with journal recording and capture."""

from __future__ import annotations

import time
from typing import Any

from easycat import _observability as observability
from easycat._turn_context import TurnContext
from easycat.runtime.context import RunContext
from easycat.runtime.replay import ReplayCassette, ReplayFidelity, ReplaySpec
from easycat.stages._capture import (
    audio_capture_allowed,
    audio_payload,
    audio_payload_fields,
    captures_verbose_stage_io,
    put_artifact_async,
)
from easycat.stages._provider_stage import (
    ProviderStage,
    replay_recorded_output,
)
from easycat.stages.base import (
    journal_append_event_async,
    journal_ctx,
    live_replay_input,
)

REDACT_CAPTURE_CHUNK_ATTR = "_easycat_redact_capture"
"""Chunk attribute asking verbose capture to store silence instead of audio.

Set by the session router on in-band DTMF tone frames under
``journal_redaction="pii"``: the tones encode the digits, so the captured
artifact keeps the frame length but not its content.
"""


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
        """Send audio through the wrapped transport.

        Returns ``True`` when the transport accepted the chunk for
        delivery and ``False`` when it was silently dropped (for
        example because the peer is disconnected). Legacy transports
        that return ``None`` after a successful send are treated as
        delivered for backward compatibility.
        """
        ctx = journal_ctx(ctx, self._journal)
        capture_enabled = captures_verbose_stage_io(ctx)
        started = time.perf_counter()
        state_before = self.snapshot_state() if capture_enabled else None
        audio_bytes = audio_payload(input)
        start_sequence = None
        output_ref = None
        extra: dict[str, Any] = {}
        if capture_enabled:
            capture_bytes = audio_bytes
            if getattr(input, REDACT_CAPTURE_CHUNK_ATTR, False) and isinstance(
                audio_bytes, (bytes, bytearray)
            ):
                capture_bytes = bytes(len(audio_bytes))
            output_ref = await put_artifact_async(
                ctx,
                capture_bytes,
                capture_allowed=audio_capture_allowed(ctx, input),
            )
            extra = audio_payload_fields(input)
            start_sequence = await journal_append_event_async(
                ctx,
                stage=self.name,
                name="stage_start",
                turn_id=turn.id,
                state_before=state_before,
                data_extra=extra,
            )
        with (
            self._observed_call(
                ctx,
                turn.id,
                started=started,
                sequence=start_sequence,
                state_before=state_before,
            ) as call,
            self._span("easycat.transport.send"),
        ):
            if observability.metrics_available() and isinstance(audio_bytes, (bytes, bytearray)):
                observability.increment_counter(
                    "easycat.audio.bytes.total",
                    value=len(audio_bytes),
                    attributes={"easycat.surface": "tts"},
                )
                observability.increment_counter(
                    "easycat.audio.frames.total",
                    attributes={"easycat.surface": "tts"},
                )
            delivered = await self._provider.send_audio(input)
            result = True if delivered is None else bool(delivered)
            if not result:
                # A falsy return is a silent drop, not a successful send;
                # tag the latency sample so drops are distinguishable from
                # deliveries in easycat.stage.latency. Legacy implicit
                # ``None`` returns still mean delivered.
                call.result = "drop"
        if capture_enabled:
            await journal_append_event_async(
                ctx,
                stage=self.name,
                name="stage_complete",
                turn_id=turn.id,
                state_before=state_before,
                state_after=self.snapshot_state(),
                output_ref=output_ref,
                data_extra={
                    **extra,
                    "delivered": result,
                    "elapsed_ms": (time.perf_counter() - started) * 1000,
                },
            )
        return result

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
