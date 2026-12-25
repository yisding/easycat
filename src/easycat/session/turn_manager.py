"""Turn-taking state machine for managing conversation turns.

The TurnManager consumes both VAD events and raw audio frames to manage
turn state transitions. It maintains a rolling pre-roll buffer so that
audio before the VAD trigger can be prepended to the STT capture stream.

States:
  - Idle: waiting for speech
  - UserSpeaking: VAD detected speech, capturing audio
  - UserPaused: silence detected, waiting for end-of-turn timeout
  - Processing: user turn complete, waiting for agent + TTS
  - BotSpeaking: TTS audio playing back

Supports two modes:
  - VAD mode (default): automatic turn detection via VAD events
  - Push-to-talk mode: manual turn start/end via end_turn()
"""

from __future__ import annotations

import asyncio
import enum
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from numbers import Integral
from typing import Any, Literal
from uuid import uuid4

from easycat._internal.epoch import Epoch, Lease
from easycat._internal.numeric import is_finite_real, require_probability
from easycat._internal.task_scope import RuntimeScope
from easycat.audio.format import AudioChunk
from easycat.cancel import CancelToken
from easycat.events import (
    BotStartedSpeaking,
    BotStoppedSpeaking,
    EventBus,
    TurnEnded,
    TurnStarted,
    VADStartSpeaking,
    VADStopSpeaking,
    _mark_turn_started_observation,
)
from easycat.session._turn_context import TurnContext
from easycat.smart_turn import SmartTurnProvider, SmartTurnResult

logger = logging.getLogger(__name__)

_DetectEndpoint = Callable[[list[AudioChunk]], Awaitable[SmartTurnResult]]


def _validate_non_negative_finite_number(name: str, value: object) -> None:
    if not is_finite_real(value) or value < 0:
        raise ValueError(f"{name} must be a finite non-negative number")


def _validate_positive_integer(name: str, value: object) -> None:
    if isinstance(value, bool) or not isinstance(value, Integral) or value < 1:
        raise ValueError(f"{name} must be a positive integer")


class TurnManagerState(enum.Enum):
    """Turn-taking state machine states."""

    IDLE = "idle"
    USER_SPEAKING = "user_speaking"
    USER_PAUSED = "user_paused"
    PROCESSING = "processing"
    BOT_SPEAKING = "bot_speaking"


@dataclass(frozen=True, slots=True)
class TurnPublication:
    """Private handoff from a turn producer to Session lifecycle ownership."""

    source: Literal["voice", "application", "text", "hand_built"]
    session_id: str | None
    turn_id: str
    cancel_token: CancelToken | None
    activity: Lease[TurnManagerState] | None
    identity: Lease[TurnContext | None] | None = None
    admission_rejected: bool = False

    def owns(self, turn: TurnContext) -> bool:
        """Whether ``turn`` is still the current one, and still in the same state."""
        return bool(
            self.identity is not None
            and self.identity.holds(turn)
            and self.activity is not None
            and self.activity.guard()
        )


class TurnMode(enum.Enum):
    """Turn detection mode."""

    VAD = "vad"
    PUSH_TO_TALK = "push_to_talk"


def _normalize_turn_mode(mode: object) -> TurnMode:
    """Normalize serialized enum values and reject unknown turn policies."""
    if isinstance(mode, TurnMode):
        return mode
    if isinstance(mode, str):
        try:
            return TurnMode(mode)
        except ValueError:
            pass
    allowed = sorted(candidate.value for candidate in TurnMode)
    raise ValueError(f"Invalid mode={mode!r}. Must be a TurnMode or one of {allowed}.")


@dataclass
class TurnTakingConfig:
    """When a turn ends, and when the caller may interrupt the bot."""

    # How long the caller must be silent before the turn ends. Keep it well
    # above ``VADConfig.min_speech_duration_ms``: a caller who goes on speaking
    # is noticed only after that long.
    end_of_turn_silence_ms: int = 500
    # The same, once the transcript ends a sentence. "..." does not, and a
    # smart-turn model that says "not done" has the last word. None turns it off.
    punctuated_end_of_turn_silence_ms: int | None = 200
    # How long after a pause begins the STT is told to finish the segment.
    # ``STTCommitter`` reads this one.
    stt_segment_silence_ms: int = 0
    # Audio from before the VAD noticed speech, for the STT. The default is the
    # 250 ms that the VAD needs and 200 ms more, to keep the first consonant.
    pre_roll_ms: int = 450
    mode: TurnMode = TurnMode.VAD
    # A model that says, when the caller pauses, whether the caller is done.
    endpoint_detector: SmartTurnProvider | None = None
    # How much audio of one turn is kept for that model.
    max_turn_audio_ms: int = 8000
    # The same two limits as a number of chunks, for clients that send tiny ones.
    max_pre_roll_chunks: int = 512
    max_turn_audio_chunks: int = 4096
    # The caller is done if the model's probability is above this. None leaves
    # the decision to the model, and ``VoiceApp`` then uses ``smart_turn.threshold``.
    endpoint_threshold: float | None = None

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Raise ``ValueError`` for a wrong value. ``mode`` may be the string of the enum."""
        self.mode = _normalize_turn_mode(self.mode)
        for name, value in (
            ("end_of_turn_silence_ms", self.end_of_turn_silence_ms),
            ("stt_segment_silence_ms", self.stt_segment_silence_ms),
            ("pre_roll_ms", self.pre_roll_ms),
            ("max_turn_audio_ms", self.max_turn_audio_ms),
        ):
            _validate_non_negative_finite_number(name, value)
        if self.punctuated_end_of_turn_silence_ms is not None:
            _validate_non_negative_finite_number(
                "punctuated_end_of_turn_silence_ms",
                self.punctuated_end_of_turn_silence_ms,
            )
        _validate_positive_integer("max_pre_roll_chunks", self.max_pre_roll_chunks)
        _validate_positive_integer("max_turn_audio_chunks", self.max_turn_audio_chunks)
        if self.endpoint_threshold is not None:
            require_probability("endpoint_threshold", self.endpoint_threshold)


class TurnManager:
    """Manages conversation turn state based on VAD events and raw audio frames.

    The TurnManager subscribes to VAD events (via on_vad_event) and receives
    raw audio frames (via on_audio_frame) to:
      - Maintain a rolling pre-roll buffer of recent audio
      - Track turn state transitions
      - Emit TurnStarted/TurnEnded events via the EventBus
      - Handle barge-in when speech is detected during bot playback
      - Support push-to-talk mode for manual turn control

    Responsibility boundary: TurnManager emits turn.ended, NOT stt.final.
    The Session handles calling end_stream() on the STT provider.
    """

    # Trailing audio window (ms) handed to the endpoint detector.  Smart-turn
    # models only consume the last few seconds of speech, so bounding the
    # window keeps detection latency constant regardless of turn length.
    _DETECTOR_WINDOW_MS: float = 8000.0

    def __init__(
        self,
        event_bus: EventBus,
        config: TurnTakingConfig | None = None,
        cancel_turn_callback: Any | None = None,
    ) -> None:
        self._event_bus = event_bus
        self._config = config or TurnTakingConfig()
        self._config.validate()

        self._cancel_turn_callback = cancel_turn_callback

        # Only ``_transition`` publishes, and it also publishes a reset while idle.
        self._activity: Epoch[TurnManagerState] = Epoch(TurnManagerState.IDLE)
        self._mode = self._config.mode

        self._pre_roll_buffer: deque[AudioChunk] = deque()
        self._pre_roll_duration_ms: float = 0.0

        # Includes the pre-roll.
        self._turn_audio: deque[AudioChunk] = deque()
        self._turn_audio_duration_ms: float = 0.0

        self._silence_start_time: float | None = None
        self._silence_timer_task: asyncio.Task[None] | None = None
        self._silence_timer_tasks: set[asyncio.Task[None]] = set()
        self._shutting_down = False
        self._punctuated_transcript_event = asyncio.Event()
        self._pause_epoch: Epoch[None] = Epoch(None)

        self._cancel_token: CancelToken | None = None
        # Taken before the wait for the cutoff, so that push-to-talk and the VAD,
        # which run in different tasks, cannot both start the next turn.
        self._barge_in_claim: object | None = None

        # Optional smart-turn model: is the user done, or only pausing?
        detector = self._config.endpoint_detector
        self._detect_endpoint: _DetectEndpoint | None = (
            None if detector is None else detector.detect
        )

        self._journal_state_change: Any = None
        self._turn_publication_callback: (
            Callable[[TurnPublication], Awaitable[TurnPublication]] | None
        ) = None

        self._session_id: str | None = None
        self._turn_counter = 0
        self._current_turn_id: str | None = None

    # ── Properties ──────────────────────────────────────────────

    @property
    def state(self) -> TurnManagerState:
        return self._activity.capture().value

    def capture_activity(self) -> Lease[TurnManagerState]:
        """Capture the manager activity generation and state atomically."""
        return self._activity.capture()

    @property
    def mode(self) -> TurnMode:
        return self._mode

    @property
    def cancel_token(self) -> CancelToken | None:
        return self._cancel_token

    def capture_pause(self) -> Lease[None]:
        """Capture the exact current pause identity."""
        return self._pause_epoch.capture()

    @property
    def turn_audio(self) -> list[AudioChunk]:
        """The audio of the current turn, with the pre-roll, as a copy."""
        return list(self._turn_audio)

    def discard_buffered_audio(self) -> None:
        """Drop the audio from before the caller allowed it to be kept."""
        self._turn_audio.clear()
        self._turn_audio_duration_ms = 0.0
        self._pre_roll_buffer.clear()
        self._pre_roll_duration_ms = 0.0

    @property
    def endpoint_detector(self) -> SmartTurnProvider | None:
        """The smart-turn endpoint detector this manager uses, if any."""
        return self._config.endpoint_detector

    def bind_session(self, session_id: str) -> None:
        """Bind a stable session identifier used for emitted events."""
        self._session_id = session_id

    def set_cancel_callback(self, callback: Any | None) -> None:
        """Set what silences the bot when the caller interrupts.

        It is awaited, it alone emits ``Interruption``, and it returns ``False``
        to let the bot go on.
        """
        self._cancel_turn_callback = callback

    def bind_journal_hook(
        self,
        hook: Any,
    ) -> None:
        """Call ``hook(from_state, to_state, reason, turn_id)`` at each state change."""
        self._journal_state_change = hook

    def bind_turn_publication(
        self,
        callback: Callable[[TurnPublication], Awaitable[TurnPublication]],
    ) -> None:
        """Bind the private lifecycle callback that precedes TurnStarted observation."""
        self._turn_publication_callback = callback

    def _transition(
        self,
        to_state: TurnManagerState,
        *,
        reason: str,
        observe: bool = True,
    ) -> Lease[TurnManagerState]:
        """Publish ``to_state`` and optionally log and journal the transition.

        This is the sole activity Epoch writer. Every call bumps the activity
        generation, including same-state IDLE resets. Ordinary lifecycle
        transitions emit a ``turn_state_changed`` record so bundles can answer
        "why did the turn end when it did" from the journal alone. ``reset()``
        passes ``observe=False``: it stays silent, and still invalidates
        outstanding activity leases.

        The debug log line is derived from the real ``from_state`` /
        ``to_state`` / ``reason`` so it can never disagree with the journal
        record.
        """
        from_state = self.state
        generation = self._activity.bump(to_state)
        lease = self._activity.capture()
        if __debug__:
            assert lease.generation == generation
            assert lease.value is to_state
            assert lease.is_current()
        if not observe:
            return lease
        logger.debug("Turn: %s -> %s (%s)", from_state.value, to_state.value, reason)
        hook = self._journal_state_change
        if hook is not None:
            try:
                hook(from_state, to_state, reason, self._current_turn_id)
            except Exception:
                logger.debug("journal state-change hook raised", exc_info=True)
        return lease

    def bind_endpoint_detection(self, detect: _DetectEndpoint) -> None:
        """Ask *detect* instead of the detector itself, so Session can journal each decision."""
        self._detect_endpoint = detect

    # ── Audio frame handling ────────────────────────────────────

    def on_audio_frame(self, chunk: AudioChunk) -> None:
        """Feed a raw audio frame to the TurnManager.

        Called for every incoming audio chunk so the TurnManager can:
          - Maintain the rolling pre-roll buffer
          - Capture audio during active speech
        """
        duration_ms = chunk.duration_ms
        if not chunk.data or duration_ms <= 0:
            return

        # Always maintain the pre-roll buffer
        self._pre_roll_buffer.append(chunk)
        self._pre_roll_duration_ms += duration_ms
        self._trim_pre_roll_buffer()

        # If user is speaking, capture the audio
        if self.state in (TurnManagerState.USER_SPEAKING, TurnManagerState.USER_PAUSED):
            self._append_turn_audio(chunk, duration_ms)

    def _trim_pre_roll_buffer(self) -> None:
        """Keep the pre-roll window bounded by duration and chunk count."""
        while (
            self._pre_roll_duration_ms > self._config.pre_roll_ms
            or len(self._pre_roll_buffer) > self._config.max_pre_roll_chunks
        ) and len(self._pre_roll_buffer) > 1:
            removed = self._pre_roll_buffer.popleft()
            self._pre_roll_duration_ms -= removed.duration_ms
        if self._pre_roll_duration_ms < 0:
            self._pre_roll_duration_ms = 0.0

    def _append_turn_audio(self, chunk: AudioChunk, duration_ms: float) -> None:
        """Append active-turn audio while bounding retained memory."""
        self._turn_audio.append(chunk)
        self._turn_audio_duration_ms += duration_ms
        self._trim_turn_audio()

    def _trim_turn_audio(self) -> None:
        """Keep retained active-turn audio bounded by duration and chunk count."""
        while (
            self._turn_audio_duration_ms > self._config.max_turn_audio_ms
            or len(self._turn_audio) > self._config.max_turn_audio_chunks
        ) and len(self._turn_audio) > 1:
            removed = self._turn_audio.popleft()
            self._turn_audio_duration_ms -= removed.duration_ms
        if self._turn_audio_duration_ms < 0:
            self._turn_audio_duration_ms = 0.0

    # ── VAD event handling ──────────────────────────────────────

    async def on_vad_event(self, event: VADStartSpeaking | VADStopSpeaking) -> None:
        """Handle a VAD event. Called by the pipeline when VAD emits events.

        In push-to-talk mode, VAD events are ignored.
        """
        if self._shutting_down or self._mode == TurnMode.PUSH_TO_TALK:
            return

        if isinstance(event, VADStartSpeaking):
            await self._handle_speech_start()
        elif isinstance(event, VADStopSpeaking):
            await self._handle_speech_stop()

    def on_stt_final(self, text: str, *, pause: Lease[None]) -> None:
        """End the turn sooner if the transcript of this pause ends a sentence.

        Two or more full stops or an ellipsis mean that the caller trails off,
        in Latin and in CJK punctuation ("..", "…", "．．", "。。").
        """
        if self.state != TurnManagerState.USER_PAUSED or not pause.guard():
            return
        normalized = text.rstrip().rstrip("\"'”’)]}")
        undotted = normalized.rstrip(".．。")
        if len(normalized) - len(undotted) >= 2 or undotted.endswith("…"):
            return
        if normalized.endswith((".", "!", "?", "。", "！", "？", "．")):
            self._punctuated_transcript_event.set()

    async def _handle_speech_start(self) -> None:
        """Handle VAD speech start."""
        if self.state in (TurnManagerState.PROCESSING, TurnManagerState.BOT_SPEAKING):
            await self._handle_barge_in()
            return

        if self.state == TurnManagerState.USER_PAUSED:
            self._cancel_silence_timer()
            self._transition(
                TurnManagerState.USER_SPEAKING,
                reason="speech_resumed",
            )
            return

        if self.state == TurnManagerState.IDLE:
            await self._begin_turn("vad_speech_start")

    def _flush_pre_roll_into_turn_audio(self) -> None:
        """Move the pre-roll buffer into the active turn's audio and trim it."""
        self._turn_audio = deque(self._pre_roll_buffer)
        self._turn_audio_duration_ms = self._pre_roll_duration_ms
        self._trim_turn_audio()
        self._pre_roll_buffer.clear()
        self._pre_roll_duration_ms = 0.0

    async def _begin_turn(self, reason: str, *, cancel_previous_token: bool = False) -> None:
        """Start a turn of the caller. Its audio is in place before anybody hears of it.

        ``cancel_previous_token`` stops the agent run that the caller interrupts.
        """
        if self._shutting_down:
            return
        if cancel_previous_token and self._cancel_token is not None:
            self._cancel_token.cancel()
        cancel_token = CancelToken()
        self._cancel_token = cancel_token
        self._flush_pre_roll_into_turn_audio()
        self._turn_counter += 1
        turn_id = f"turn-{self._turn_counter:04d}-{uuid4().hex[:8]}"
        self._current_turn_id = turn_id
        activity = self._transition(
            TurnManagerState.USER_SPEAKING,
            reason=reason,
        )
        publication = TurnPublication(
            source="voice",
            session_id=self._session_id,
            turn_id=turn_id,
            cancel_token=cancel_token,
            activity=activity,
        )
        callback = self._turn_publication_callback
        if callback is not None:
            publication = await callback(publication)
            if __debug__:
                assert publication.activity is activity
                assert publication.cancel_token is cancel_token
                if publication.identity is not None:
                    assert publication.identity.value is not None
                    assert publication.identity.value.id == turn_id
            if publication.admission_rejected:
                # The STT or TTS of the last turn did not let go in time, so no
                # stream stands behind this turn. Nobody may see it start.
                if activity.guard():
                    self.reset()
                return
        await self._event_bus.emit(
            _mark_turn_started_observation(
                TurnStarted(session_id=self._session_id, turn_id=turn_id)
            )
        )

    async def _complete_user_turn(self, reason: str) -> None:
        """Transition to processing and emit the correlated turn-end event."""
        if self._shutting_down:
            return
        # The STT has heard this audio. If the caller interrupts now, the next
        # turn must not begin with it.
        self._pre_roll_buffer.clear()
        self._pre_roll_duration_ms = 0.0
        self._transition(
            TurnManagerState.PROCESSING,
            reason=reason,
        )
        await self._event_bus.emit(
            TurnEnded(session_id=self._session_id, turn_id=self._current_turn_id)
        )

    async def _handle_speech_stop(self) -> None:
        """Handle VAD speech stop — transition to UserPaused and start timer."""
        if self.state != TurnManagerState.USER_SPEAKING:
            return

        self._cancel_silence_timer()
        self._silence_start_time = time.monotonic()
        self._pause_epoch.bump(None)
        pause = self._pause_epoch.capture()
        self._punctuated_transcript_event.clear()
        self._transition(
            TurnManagerState.USER_PAUSED,
            reason="vad_silence",
        )

        # Bind the timer to this exact pause. A detector is third-party code
        # and may suppress cancellation, so state alone cannot distinguish an
        # old timer from a newer pause after speech resumes.
        timer = asyncio.create_task(self._silence_timeout(pause))
        self._silence_timer_task = timer
        self._silence_timer_tasks.add(timer)
        timer.add_done_callback(self._silence_timer_tasks.discard)
        timer.add_done_callback(RuntimeScope.log_task_exception)

    def _detector_audio_window(self) -> list[AudioChunk]:
        """The end of the turn's audio. The models look at no more, and more takes longer."""
        chunks = self._turn_audio
        if not chunks:
            return []
        budget_ms = self._DETECTOR_WINDOW_MS
        window: deque[AudioChunk] = deque()
        acc = 0.0
        for chunk in reversed(chunks):
            window.appendleft(chunk)
            acc += chunk.duration_ms
            if acc >= budget_ms:
                break
        return list(window)

    async def _silence_timeout(self, pause: Lease[None]) -> None:
        """End the turn when the caller has been silent for long enough.

        If there is an endpoint detector and it says that the caller is done, the
        turn ends at once. If it says no, or fails, the usual wait follows.
        """
        try:
            punctuated_endpoint = False
            detect = self._detect_endpoint if self._turn_audio else None
            if detect is not None:
                try:
                    result = await detect(self._detector_audio_window())
                    logger.debug(
                        "Smart-turn prediction=%d probability=%.3f",
                        result.prediction,
                        result.probability,
                    )
                    if self._config.endpoint_threshold is not None:
                        is_complete = result.probability > self._config.endpoint_threshold
                    else:
                        is_complete = result.prediction == 1
                    if is_complete:
                        if self.state == TurnManagerState.USER_PAUSED and pause.guard():
                            await self._complete_user_turn("smart_turn_complete")
                        return
                    logger.debug(
                        "Smart-turn: incomplete (p=%.3f), falling back to silence timeout",
                        result.probability,
                    )
                except Exception:
                    logger.exception("Endpoint detection failed, falling back to silence timeout")

            if detect is not None:
                # The whole wait starts now, or a slow model would shorten it.
                await asyncio.sleep(self._config.end_of_turn_silence_ms / 1000.0)
            else:
                punctuated_endpoint = await self._wait_for_fixed_endpoint()

            if self.state == TurnManagerState.USER_PAUSED and pause.guard():
                await self._complete_user_turn(
                    "punctuated_silence_timeout" if punctuated_endpoint else "silence_timeout"
                )
        except asyncio.CancelledError:  # noqa: TRY203
            raise

    async def _wait_for_fixed_endpoint(self) -> bool:
        """Wait for the fixed timeout and report whether punctuation shortened it."""
        full_delay_s = self._config.end_of_turn_silence_ms / 1000.0
        punctuated_ms = self._config.punctuated_end_of_turn_silence_ms
        if punctuated_ms is None:
            await asyncio.sleep(full_delay_s)
            return False
        if punctuated_ms >= self._config.end_of_turn_silence_ms:
            logger.debug(
                "Punctuation endpoint shortening disabled: punctuated wait %dms "
                "is not below fixed wait %dms",
                punctuated_ms,
                self._config.end_of_turn_silence_ms,
            )
            await asyncio.sleep(full_delay_s)
            return False
        if full_delay_s <= 0:
            return False

        try:
            await asyncio.wait_for(
                self._punctuated_transcript_event.wait(),
                timeout=full_delay_s,
            )
        except TimeoutError:
            return False

        silence_started = self._silence_start_time
        elapsed_s = time.monotonic() - silence_started if silence_started is not None else 0.0
        remaining_s = punctuated_ms / 1000.0 - elapsed_s
        if remaining_s > 0:
            await asyncio.sleep(remaining_s)
        return True

    def _cancel_silence_timer(self) -> None:
        """Cancel the pending silence timeout task."""
        task = self._silence_timer_task
        if task and not task.done():
            try:
                current_task = asyncio.current_task()
            except RuntimeError:
                current_task = None
            if task is not current_task:
                task.cancel()
        self._silence_timer_task = None
        self._silence_start_time = None

    # ── Barge-in handling ───────────────────────────────────────

    async def _handle_barge_in(self) -> None:
        """Handle user speech during bot playback (barge-in).

        Triggers the cancel callback to cut off TTS and arrange old-turn
        cleanup, then starts a new user turn. The callback is responsible for
        emitting the ``Interruption`` event so it is emitted exactly once per
        barge-in.

        If the callback returns ``False``, barge-in is suppressed (e.g. a
        queued session action has ``no_interrupt=True``).  In that case we
        do **not** start a new turn — the current bot playback continues.
        """
        if self._barge_in_claim is not None:
            return

        expected_state = self.state
        expected_turn_id = self._current_turn_id
        expected_token = self._cancel_token
        claim = object()
        self._barge_in_claim = claim
        try:
            if self._cancel_turn_callback:
                result = await self._cancel_turn_callback()
                if result is False:
                    return

            # Another turn may have begun meanwhile, and this interruption is not
            # for it. IDLE is fine: cancelling a prompt that says nothing ends its
            # turn before the callback returns.
            if self.state is expected_state:
                if (
                    self._current_turn_id != expected_turn_id
                    or self._cancel_token is not expected_token
                ):
                    return
            elif self.state is not TurnManagerState.IDLE:
                return

            await self._begin_turn("barge_in", cancel_previous_token=True)
        finally:
            if self._barge_in_claim is claim:
                self._barge_in_claim = None

    # ── Push-to-talk mode ───────────────────────────────────────

    async def start_turn(self) -> None:
        """Manually start a turn (push-to-talk mode).

        Can also be used in VAD mode to force-start a turn.
        """
        if self._shutting_down:
            return
        if self.state == TurnManagerState.PROCESSING:
            # PTT press while the agent is processing — treat as a barge-in
            # to cancel the stale response and start a fresh turn (mirrors the
            # VAD path in _handle_speech_start).
            await self._handle_barge_in()
            return

        if self.state not in (TurnManagerState.IDLE, TurnManagerState.BOT_SPEAKING):
            return

        if self.state == TurnManagerState.BOT_SPEAKING:
            await self._handle_barge_in()
            return

        await self._begin_turn("manual_start")

    async def end_turn(self) -> None:
        """Manually signal end of user turn (push-to-talk mode).

        Bypasses VAD timeout and immediately transitions to Processing.
        """
        if self._shutting_down:
            return
        if self.state not in (
            TurnManagerState.USER_SPEAKING,
            TurnManagerState.USER_PAUSED,
        ):
            return

        self._cancel_silence_timer()
        await self._complete_user_turn("manual_end")

    def begin_application_turn(self, turn_id: str, cancel_token: CancelToken) -> None:
        """Bind an application-initiated turn directly in the processing state."""
        if self._shutting_down:
            raise RuntimeError("Turn manager is shutting down")
        if self.state != TurnManagerState.IDLE:
            raise RuntimeError(
                f"Cannot start an application turn while turn manager is {self.state.value}"
            )
        self._cancel_token = cancel_token
        self._current_turn_id = turn_id
        self._transition(
            TurnManagerState.PROCESSING,
            reason="application_prompt",
        )

    # ── Bot speaking lifecycle ──────────────────────────────────

    async def bot_started_speaking(self) -> Lease[TurnManagerState] | None:
        """Enter bot playback and return the exact published activity lease."""
        if self.state in (TurnManagerState.USER_SPEAKING, TurnManagerState.USER_PAUSED):
            logger.warning(
                "bot_started_speaking called in unexpected state %s, ignoring",
                self.state.value,
            )
            return None
        # Defensive cleanup: there should be no pending silence timer once a
        # turn is complete, but cancel any stale timer to avoid cross-turn
        # races in non-standard/manual integrations.
        self._cancel_silence_timer()
        activity = self._transition(
            TurnManagerState.BOT_SPEAKING,
            reason="bot_started",
        )
        await self._event_bus.emit(
            BotStartedSpeaking(session_id=self._session_id, turn_id=self._current_turn_id)
        )
        return activity

    async def bot_stopped_speaking(self) -> Lease[TurnManagerState] | None:
        """Leave bot playback and return the exact published activity lease."""
        if self.state == TurnManagerState.BOT_SPEAKING:
            activity = self._transition(
                TurnManagerState.IDLE,
                reason="bot_done",
            )
            await self._event_bus.emit(
                BotStoppedSpeaking(session_id=self._session_id, turn_id=self._current_turn_id)
            )
            return activity
        return None

    # ── State management ────────────────────────────────────────

    def reset(self, *, preserve_token: bool = False) -> None:
        """Reset turn manager to idle state.

        By default the active token is cancelled before being dropped,
        mirroring ``_handle_barge_in`` so any work bound to it is cooperatively
        stopped rather than left referencing an abandoned (uncancelled) token.

        Pass ``preserve_token=True`` when the current turn's token must stay
        live (e.g. the gated-replay keep-alive path, where a concurrently
        running agent stream still depends on it): the reference is still
        dropped, but the token is left uncancelled.
        """
        self._cancel_silence_timer()
        self._transition(
            TurnManagerState.IDLE,
            reason="reset",
            observe=False,
        )
        self._turn_audio.clear()
        self._turn_audio_duration_ms = 0.0
        self._pre_roll_buffer.clear()
        self._pre_roll_duration_ms = 0.0
        if not preserve_token and self._cancel_token is not None:
            self._cancel_token.cancel()
        self._cancel_token = None
        self._barge_in_claim = None
        self._silence_start_time = None
        self._current_turn_id = None

    def close_admission(self) -> None:
        """Prevent new voice, manual, or application turns during teardown."""
        self._shutting_down = True

    async def shutdown(self) -> None:
        """Clean up any pending tasks."""
        self.close_admission()
        current = asyncio.current_task()
        while True:
            timers = tuple(task for task in self._silence_timer_tasks if task is not current)
            if not timers:
                break
            completed = tuple(task for task in timers if task.done())
            if completed:
                # Waiting for a finished task can return without a turn of the
                # loop, so its done callback might never get to do this.
                self._silence_timer_tasks.difference_update(completed)
            pending = tuple(task for task in timers if not task.done())
            if not pending:
                continue
            for task in pending:
                task.cancel()
            # An endpoint detector may ignore its cancellation. The next
            # shutdown() waits for it again.
            try:
                await asyncio.wait_for(asyncio.wait(pending), timeout=1.0)
            except TimeoutError:
                still_pending = tuple(t for t in pending if not t.done())
                pending_done = tuple(t for t in pending if t.done())
                self._silence_timer_tasks.difference_update(pending_done)
                if still_pending:
                    logger.warning(
                        "TurnManager.shutdown: %d silence timer(s) resisted cancellation; "
                        "leaving for later retry",
                        len(still_pending),
                    )
                    break
                continue
            self._silence_timer_tasks.difference_update(pending)
        if current is not None:
            self._silence_timer_tasks.discard(current)
        self._silence_timer_task = None
        self.reset()
