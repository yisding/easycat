"""Takes the caller's audio from the transport to the STT provider, one frame at a time.

Each frame passes echo cancellation and noise reduction, then the VAD, and then goes to the
turn manager and the STT stream. :meth:`AudioInput._process_chunk` is that path.
"""

from __future__ import annotations

import asyncio
import logging
import struct
from typing import TYPE_CHECKING, Any

from easycat._internal import telemetry
from easycat._internal.log_context import bind_turn
from easycat.audio.format import AudioChunk
from easycat.events import (
    AudioIn,
    CallAnswered,
    CallEnded,
    Error,
    ErrorStage,
    VADStartSpeaking,
    VADStopSpeaking,
)
from easycat.session._stages.capture import audio_capture_allowed
from easycat.session.turn_manager import TurnManager, TurnManagerState

if TYPE_CHECKING:
    from easycat._internal.task_scope import RuntimeScope
    from easycat.providers import Transport
    from easycat.session._echo_reference import EchoReference
    from easycat.session._journal_sink import SessionJournalSink
    from easycat.session._run_context import RunContext
    from easycat.session._stages.audio import AudioStage
    from easycat.session._stages.stt import STTStage
    from easycat.session._stages.vad import VADStage
    from easycat.session._turn_context import TurnContext
    from easycat.session._wiring import SessionWiringContext

logger = logging.getLogger(__name__)

# One bad frame costs that frame. So many in a row mean that a provider is broken.
_MAX_CONSECUTIVE_CHUNK_ERRORS = 10

_TASK_NAME = "audio_ingress_pipeline"


class _PipelineTornDown(Exception):
    """Ends the receive loop after too many failures, which were all reported already."""


class AudioInput:
    """The receive loop of a session, and what it knows about the caller's connection."""

    def __init__(
        self,
        *,
        wiring: SessionWiringContext,
        transport: Transport,
        audio_stage: AudioStage,
        vad_stage: VADStage,
        stt_stage: STTStage,
        turn_manager: TurnManager,
        echo: EchoReference,
        journal_sink: SessionJournalSink,
        runtime_scope: RuntimeScope,
        run_ctx: RunContext,
        no_turn: TurnContext,
    ) -> None:
        self._transport = transport
        self._audio_stage = audio_stage
        self._vad_stage = vad_stage
        self._stt_stage = stt_stage
        self._turn_manager = turn_manager
        self._echo = echo
        self._journal_sink = journal_sink
        self._runtime_scope = runtime_scope
        self._run_ctx = run_ctx
        self._no_turn = no_turn

        self._enable_noise_reduction = wiring.enable_noise_reduction
        self._enable_aec = wiring.enable_aec
        self._enable_vad = wiring.enable_vad
        self._auto_turn_from_stt_final = wiring.auto_turn_from_stt_final
        self._emit = wiring.emit
        self._is_running = wiring.is_running
        self._report_input_ended = wiring.input_ended
        self._current_turn = wiring.current_turn
        self._is_stt_active = wiring.is_stt_active
        self._with_correlation = wiring.with_correlation

        self._task: asyncio.Task[None] | None = None
        self._ignored = False
        # From the end of a call until the start of the next one.
        self.call_has_ended = False

        # Loud frames in a row while idle, for a session whose STT ends the turns.
        self._auto_turn_speech_frames: int = 0
        # Failures in a row of a VAD that only serves barge-in.
        self._barge_in_vad_failures: int = 0

    # ── Start and stop ─────────────────────────────────────────

    @property
    def task(self) -> asyncio.Task[None] | None:
        """The running receive loop."""
        return self._task

    def start(self) -> asyncio.Task[None]:
        self.call_has_ended = False
        self._ignored = False
        self._task = self._runtime_scope.create_journaled_task(
            self._run_pipeline(),
            name=_TASK_NAME,
            journal_sink=self._journal_sink,
        )
        self._task.add_done_callback(self._runtime_scope.log_task_exception)
        return self._task

    def ignore(self) -> None:
        """Discard received audio unprocessed until the next :meth:`start`.

        For a graceful stop that lets the last reply finish: nothing would answer
        the caller any more, and a session that lags behind its microphone would
        notice a hang-up only after working through the backlog.
        """
        self._ignored = True

    async def stop(self) -> None:
        """Cancel the receive loop and wait for it to exit."""
        task = self._task
        current = asyncio.current_task()
        if current is not None and task is current:
            self._runtime_scope.discard(task)
        else:
            await self._runtime_scope.cancel_and_drain(_TASK_NAME)
        self._task = None

    # ── What is known about the caller ─────────────────────────

    @property
    def caller_has_left(self) -> bool:
        """Whether the connection or the call has ended, so nobody hears the bot."""
        return self.call_has_ended or (self._task is not None and self._task.done())

    def on_call_boundary(self, event: CallAnswered | CallEnded) -> None:
        """Track whether a phone call is up.

        A transport reports the end of a call before its audio stream ends, and
        waits for the application's ``CallEnded`` handlers in between.
        """
        self.call_has_ended = isinstance(event, CallEnded)

    @property
    def hears_caller_during_playback(self) -> bool:
        """Whether speech over the bot is noticed while a reply plays out.

        Only a VAD can tell it from noise and echo. A session whose STT ends the
        turns may run without one, and then starts its next turn from idle.
        """
        return not self._auto_turn_from_stt_final() or (
            self._enable_vad() and self._barge_in_vad_failures < _MAX_CONSECUTIVE_CHUNK_ERRORS
        )

    def disable_barge_in_vad(self, error: Exception) -> None:
        """Run the session without the VAD that only notices barge-in."""
        self._barge_in_vad_failures = _MAX_CONSECUTIVE_CHUNK_ERRORS
        logger.warning(
            "The VAD did not start, so the caller cannot interrupt the bot while it "
            "thinks or speaks. The STT provider still ends the caller's turns. Cause: %s",
            error,
        )

    def reset_speech_detection(self) -> None:
        """Forget the loud frames seen so far, so that a cancel starts no turn."""
        self._auto_turn_speech_frames = 0

    # ── The receive loop ───────────────────────────────────────

    async def _run_pipeline(self) -> None:
        consecutive_errors = 0
        try:
            async for chunk in self._transport.receive_audio():
                if not self._is_running():
                    break
                if self._ignored:
                    continue
                try:
                    await self._process_chunk(chunk)
                except Exception as exc:
                    consecutive_errors += 1
                    logger.warning(
                        "Pipeline chunk failed (%d/%d consecutive); skipping frame",
                        consecutive_errors,
                        _MAX_CONSECUTIVE_CHUNK_ERRORS,
                        exc_info=True,
                    )
                    await self._emit(Error(exception=exc, stage=ErrorStage.PIPELINE))
                    if consecutive_errors >= _MAX_CONSECUTIVE_CHUNK_ERRORS:
                        logger.error(
                            "Pipeline exceeded %d consecutive chunk errors; tearing down",
                            _MAX_CONSECUTIVE_CHUNK_ERRORS,
                        )
                        raise _PipelineTornDown from exc
                else:
                    consecutive_errors = 0
        except (asyncio.CancelledError, _PipelineTornDown):
            pass
        except Exception as exc:
            logger.exception("Pipeline error")
            await self._emit(Error(exception=exc, stage=ErrorStage.PIPELINE))
        finally:
            # The outbound queue stays open: a turn may still be producing audio.
            if self._is_running():
                logger.debug("Pipeline exited while session was running; marking session stopped")
                self._report_input_ended()

    async def _process_chunk(self, chunk: AudioChunk) -> None:
        """Run one received frame through the stages. Raises when a stage fails."""
        # The consent for this frame is decided now. The pre-roll and smart-turn buffers
        # keep the frame, and consent given later must not cover it.
        audio_capture_allowed(self._run_ctx, chunk)
        self._echo.mic_rate = chunk.format.sample_rate

        # One look at the active turn, so that all stages work on the same one.
        turn = self._current_turn() or self._no_turn
        # This task is older than any turn, so its log records do not inherit a turn id.
        bind_turn(None if turn is self._no_turn else turn.id)

        with telemetry.span(
            "easycat.transport.receive",
            {"easycat.surface": "stt"},
        ):
            telemetry.increment_counter(
                "easycat.audio.bytes.total",
                value=len(chunk.data),
                attributes={"easycat.surface": "stt"},
            )
            telemetry.increment_counter(
                "easycat.audio.frames.total",
                attributes={"easycat.surface": "stt"},
            )
            await self._emit(AudioIn(chunk=chunk))

        if self._enable_noise_reduction() or self._enable_aec():
            await self._echo.feed_played(turn)
            chunk = await self._audio_stage.execute(chunk, self._run_ctx, turn)

        deferred_vad_events: list[Any] = []
        if self._enable_vad():
            vad_events = await self._detect_vad_events(chunk, turn)
            deferred_vad_events = await self._route_vad_events_before_stt(vad_events)

        # The turn manager keeps the last frames, as the start of the next turn.
        self._turn_manager.on_audio_frame(chunk)

        try:
            await self._send_chunk_to_stt(chunk)
        finally:
            # Also when STT refused the frame: the VAD has changed its state already.
            for vad_event in deferred_vad_events:
                # The STT committer schedules a commit when it sees VADStopSpeaking, and
                # needs the pause that the turn manager opens for the same event.
                if isinstance(vad_event, VADStopSpeaking):
                    await self._apply_vad_event(vad_event)
                await self._emit(vad_event)
                if not isinstance(vad_event, VADStopSpeaking):
                    await self._apply_vad_event(vad_event)

    async def _detect_vad_events(self, chunk: AudioChunk, turn: TurnContext) -> list[Any]:
        """Run the VAD stage, containing its failures when it only serves barge-in.

        STT needs no VAD when its finals end the turns, so a failing VAD must
        not cost it the frame or, after a run of failures, the call.
        """
        if not self._auto_turn_from_stt_final():
            return await self._vad_stage.execute(chunk, self._run_ctx, turn)
        if self._barge_in_vad_failures >= _MAX_CONSECUTIVE_CHUNK_ERRORS:
            return []
        try:
            vad_events = await self._vad_stage.execute(chunk, self._run_ctx, turn)
        except Exception as exc:
            self._barge_in_vad_failures += 1
            if self._barge_in_vad_failures >= _MAX_CONSECUTIVE_CHUNK_ERRORS:
                logger.warning(
                    "VAD failed on %d frames in a row and is off for the rest of this "
                    "session; the caller can no longer interrupt the bot",
                    self._barge_in_vad_failures,
                    exc_info=True,
                )
            await self._emit(Error(exception=exc, stage=ErrorStage.PIPELINE))
            return []
        self._barge_in_vad_failures = 0
        return vad_events

    async def _route_vad_events_before_stt(self, vad_events: list[Any]) -> list[Any]:
        """Publish the events before the first stop, and return the rest for later.

        A stop can commit the STT segment at once, and the frame that caused the stop
        has to reach STT before that.
        """
        deferred_events: list[Any] = []
        deferring = False
        for vad_event in vad_events:
            vad_event = self._with_correlation(vad_event)
            if deferring or isinstance(vad_event, VADStopSpeaking):
                deferring = True
                deferred_events.append(vad_event)
                continue
            await self._emit(vad_event)
            await self._apply_vad_event(vad_event)
        return deferred_events

    async def _apply_vad_event(self, vad_event: Any) -> None:
        """Let a VAD event drive the turn, or only barge-in when STT ends turns.

        Two endpointers would end the same turn twice, so when STT finals own
        that decision the VAD may only report speech over a busy bot. Every
        other event still reaches the bus, but changes no turn state.
        """
        if self._auto_turn_from_stt_final() and not (
            isinstance(vad_event, VADStartSpeaking)
            and self._turn_manager.state
            in (TurnManagerState.PROCESSING, TurnManagerState.BOT_SPEAKING)
        ):
            return
        await self._turn_manager.on_vad_event(vad_event)

    async def _send_chunk_to_stt(self, chunk: AudioChunk) -> None:
        """Send a frame of the active turn, after starting one if STT ends the turns."""
        started_turn_from_chunk = False
        if self._auto_turn_from_stt_final() and not self._is_stt_active():
            if self._turn_manager.state == TurnManagerState.IDLE:
                if _chunk_has_speech_energy(chunk):
                    self._auto_turn_speech_frames += 1
                else:
                    self._auto_turn_speech_frames = 0

                if self._auto_turn_speech_frames >= 2:
                    await self._turn_manager.start_turn()
                    self._auto_turn_speech_frames = 0
                    started_turn_from_chunk = self._is_stt_active()
            else:
                self._auto_turn_speech_frames = 0

        if self._is_stt_active() and not started_turn_from_chunk:
            active_turn = self._current_turn()
            if active_turn is not None:
                active_turn.stt_has_uncommitted_audio = True
            await self._stt_stage.execute(
                chunk,
                self._run_ctx,
                active_turn or self._no_turn,
            )


def _chunk_has_speech_energy(chunk: AudioChunk, *, threshold: int = 500) -> bool:
    """Whether the loudest 16-bit sample reaches ``threshold``.

    Keeps the silence of an open phone line from starting a turn.
    """
    if chunk.format.sample_width != 2:
        return bool(chunk.data)

    # Drop an odd trailing byte that would otherwise split a 16-bit sample.
    data = chunk.data
    data = data[: len(data) // 2 * 2]
    if not data:
        return False

    try:
        import numpy as np

        # Widen to int32 before abs so abs(-32768) does not overflow int16.
        samples = np.frombuffer(data, dtype="<i2").astype(np.int32)
        return bool(np.abs(samples).max() >= threshold)
    except ImportError:
        decoded = struct.unpack(f"<{len(data) // 2}h", data)
        return max(abs(s) for s in decoded) >= threshold


__all__ = ["AudioInput"]
