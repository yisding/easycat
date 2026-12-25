"""Tells the echo canceller what the bot plays, so that it can remove it from the microphone.

A transport with ``drain_aec_reference_frames()`` knows what its speaker has played, and
:meth:`EchoReference.feed_played` takes that before each microphone frame. For every other
transport :meth:`EchoReference.feed_sent` takes each chunk when it is sent, which is earlier
than the listener hears it, and a :class:`TransportDegraded` event says so once.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from easycat.audio.convert import resample_chunk
from easycat.audio.format import AudioChunk
from easycat.events import TransportDegraded
from easycat.providers import Transport, drain_aec_reference_frames

if TYPE_CHECKING:
    from easycat._internal.task_scope import RuntimeScope
    from easycat.session._journal_sink import SessionJournalSink
    from easycat.session._run_context import RunContext
    from easycat.session._stages.audio import AudioStage
    from easycat.session._turn_context import TurnContext
    from easycat.session._wiring import SessionWiringContext

logger = logging.getLogger(__name__)

# About one captured frame a second. Every frame would be 50 file writes a second.
_CAPTURE_EVERY_N_FRAMES = 50

# How long after a DTMF tone should have ended the captures stay silent, because the
# speaker can lag behind the delivery report.
_TONE_MASK_TAIL_S = 1.0

_DEGRADED_EMIT_TASK_NAME = "aec_reference_degraded_emit"


class EchoReference:
    """Feeds the bot's own audio to the echo canceller, and captures it on request."""

    def __init__(
        self,
        *,
        wiring: SessionWiringContext,
        transport: Transport,
        echo_canceller: Any,
        audio_stage: AudioStage,
        run_ctx: RunContext,
        no_turn: TurnContext,
        journal_sink: SessionJournalSink,
        runtime_scope: RuntimeScope,
        capture: bool = False,
    ) -> None:
        self._enable_aec = wiring.enable_aec
        self._emit = wiring.emit
        self._transport = transport
        self._echo_canceller = echo_canceller
        self._audio_stage = audio_stage
        self._run_ctx = run_ctx
        self._no_turn = no_turn
        self._journal_sink = journal_sink
        self._runtime_scope = runtime_scope
        self._capture = capture
        self._captured_frame_index = 0

        self._transport_reports_played_audio = callable(
            getattr(transport, "drain_aec_reference_frames", None)
        )
        # Set by the first failure: a feed that fails once fails for every chunk.
        self._failed = False
        self._degraded_reported = False

        # Sample rate of the microphone audio, known after its first frame.
        self.mic_rate: int | None = None

        # The frames a speaker reports are bare audio, so a DTMF tone among them is
        # known only by its time.
        self._tone_bursts_sending = 0
        self._tones_audible_until = 0.0

    async def feed_played(self, turn: TurnContext | None) -> None:
        """Feed what the speaker has played since the last microphone frame.

        Call it before the canceller gets the next microphone frame: the canceller has
        to know a sound before its echo arrives.
        """
        if not self._enable_aec() or not self._transport_reports_played_audio or self._failed:
            return
        for chunk in drain_aec_reference_frames(self._transport) or ():
            if self._failed:
                break
            await self._feed(chunk, turn, hide_capture=self._may_be_a_tone(chunk))

    async def feed_sent(self, chunk: AudioChunk, turn: TurnContext | None) -> None:
        """Feed a chunk that was just sent, unless the transport reports played audio."""
        if self._enable_aec() and not self._failed and not self._transport_reports_played_audio:
            self._report_degraded_once()
            await self._feed(chunk, turn)

    async def feed_sent_tone(self, chunk: AudioChunk, *, hide_capture: bool) -> None:
        """Feed a DTMF tone that was just sent, at the sample rate of the microphone.

        Skipped until that rate is known: some cancellers keep the first rate they see,
        and would then fail on every microphone frame.
        """
        if self.mic_rate is None or not self._enable_aec():
            return
        if self._failed or self._transport_reports_played_audio:
            return
        if self.mic_rate != chunk.format.sample_rate:
            chunk = resample_chunk(chunk, self.mic_rate)
        self._report_degraded_once()
        await self._feed(chunk, None, hide_capture=hide_capture)

    def discard_played(self) -> None:
        """Drop played audio that nobody had consented to capture yet."""
        if self._transport_reports_played_audio:
            drain_aec_reference_frames(self._transport)

    async def stop(self) -> None:
        await self._runtime_scope.cancel_and_drain(_DEGRADED_EMIT_TASK_NAME)

    async def _feed(
        self, chunk: AudioChunk, turn: TurnContext | None, *, hide_capture: bool = False
    ) -> None:
        """Feed one frame. A failure ends the feeding for this session, not the call."""
        if self._failed:
            return
        try:
            self._echo_canceller.feed_reference(chunk)
        except Exception:
            self._failed = True
            logger.warning(
                "AEC reference disabled for this session: feed_reference failed "
                "(commonly a near/far sample-rate mismatch). Echo cancellation will "
                "not subtract bot playback. Align the TTS/transport output rate with "
                "the mic rate or resample before AEC.",
                exc_info=True,
            )
            return
        if (
            self._capture
            and self._run_ctx.artifact_store is not None
            and (
                self._run_ctx.audio_capture_enabled is None
                or self._run_ctx.audio_capture_enabled()
            )
        ):
            captured = AudioChunk(bytes(len(chunk.data)), chunk.format) if hide_capture else chunk
            await self._record(captured, turn)

    async def _record(self, chunk: AudioChunk, turn: TurnContext | None) -> None:
        """Journal every ``_CAPTURE_EVERY_N_FRAMES``th frame, as the debugger's third track."""
        index = self._captured_frame_index
        self._captured_frame_index += 1
        if index % _CAPTURE_EVERY_N_FRAMES != 0:
            return
        try:
            await self._audio_stage.record_reference(chunk, self._run_ctx, turn or self._no_turn)
        except Exception:
            logger.debug("Failed to record AEC reference frame", exc_info=True)

    def _report_degraded_once(self) -> None:
        """Say in the log and the journal that the reference is only an estimate."""
        if self._degraded_reported:
            return
        self._degraded_reported = True
        provider = str(getattr(self._transport, "transport_kind", "unknown"))
        detail = (
            "server-side AEC reference is fed at transport send time and has no "
            "playout-clocked silence frames; prefer endpoint echo cancellation "
            "or a transport with drain_aec_reference_frames()"
        )
        logger.warning("%s AEC reference degraded: %s", provider, detail)
        event = TransportDegraded(
            provider=provider,
            reason="aec_reference_degraded",
            detail=detail,
        )

        async def _emit_degraded() -> None:
            await self._emit(event)

        # A task of its own, so that a slow handler does not hold up the audio.
        task: asyncio.Task[None] = self._runtime_scope.create_task(
            _DEGRADED_EMIT_TASK_NAME, _emit_degraded()
        )
        task.add_done_callback(self._runtime_scope.log_task_exception)

    # ── DTMF tones, which spell out the digits, in the captured frames ──

    @contextmanager
    def tone_burst(self) -> Iterator[None]:
        """Hide the captures while a burst of tones is being sent."""
        self._tone_bursts_sending += 1
        try:
            yield
        finally:
            self._tone_bursts_sending -= 1
            self.tone_sent(0.0)

    def tone_sent(self, playout_s: float) -> None:
        """Hide the captures until a tone of ``playout_s`` has certainly been played."""
        ends_at = asyncio.get_running_loop().time() + playout_s + _TONE_MASK_TAIL_S
        self._tones_audible_until = max(self._tones_audible_until, ends_at)

    def _may_be_a_tone(self, chunk: AudioChunk) -> bool:
        """Whether a played frame has to be captured as silence."""
        if self._journal_sink.redaction != "pii":
            return False
        return (
            chunk._easycat_dtmf_tone
            or self._tone_bursts_sending > 0
            or asyncio.get_running_loop().time() < self._tones_audible_until
        )


__all__ = ["EchoReference"]
