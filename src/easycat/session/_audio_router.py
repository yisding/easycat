"""Owns transport ingress and outbound audio drain for a Session.

Responsibilities:

- **Ingress.** The transport -> audio-stage -> vad-stage -> stt-stage
  receive loop. Handles auto-turn speech-energy detection (the
  "start a turn from raw audio" path used when STT finals end the
  turns) and limits VAD to barge-in for those sessions.
- **Outbound.** Drains the outbound queue to ``transport.send_audio``,
  stamps each chunk with the current turn's byte counters, emits
  playback marks at fixed byte intervals, and observes playback acks
  from transports that report them.
- **Gated replay.** Replays buffered audio events through the
  pipeline after a gated transport unblocks.

The router holds the single outbound queue, the playback-mark
accounting (``bytes_interval``, ``seq``, ``mark_to_bytes``), and the
auto-turn speech-frame counter.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import time
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, Final

from easycat import _observability as observability
from easycat._audio_utils import resample_chunk
from easycat._bounded_queue import BoundedAudioQueue
from easycat._concurrency import SurvivorCapacityError
from easycat._dtmf_tones import DTMFPlaybackCancelled, DTMFPlaybackOutcome, DTMFTonePlayback
from easycat._env import is_truthy
from easycat._log_context import bind_turn
from easycat._transport_pacing import StallWatch, TransportPacer
from easycat.audio_format import AudioChunk
from easycat.events import (
    AudioIn,
    AudioOut,
    CallAnswered,
    CallEnded,
    Error,
    ErrorStage,
    EventBus,
    PlaybackMarkAck,
    TransportAudioDelivered,
    TransportDegraded,
    VADStartSpeaking,
    VADStopSpeaking,
)
from easycat.providers import Transport
from easycat.runtime.capabilities import (
    PROTECTED_PLAYBACK_CHUNK_ATTR,
    PlaybackAcknowledgements,
    ProtectedPlayback,
    drain_aec_reference_frames,
    pending_playout_ms,
    playback_acknowledgements,
    protected_playback,
    transport_reports_audio_delivery,
)
from easycat.runtime.context import RunContext
from easycat.runtime.scope import (
    RuntimeMemberPolicy,
    RuntimeScope,
    RuntimeTaskAction,
    RuntimeTaskPolicy,
)
from easycat.session._journal_sink import SessionJournalSink
from easycat.session.text import _chunk_has_speech_energy
from easycat.stages._capture import audio_capture_allowed
from easycat.stages.audio import AudioStage
from easycat.stages.stt import STTStage
from easycat.stages.transport import REDACT_CAPTURE_CHUNK_ATTR, TransportStage
from easycat.stages.vad import VADStage
from easycat.teardown_budgets import (
    SESSION_AUDIO_DRAIN_TIMEOUT_S as _AUDIO_DRAIN_TIMEOUT_S,
)
from easycat.teardown_budgets import (
    SESSION_AUDIO_PLAYOUT_MARGIN_S as _AUDIO_PLAYOUT_MARGIN_S,
)
from easycat.teardown_budgets import (
    SESSION_INLINE_SEND_CANCEL_GRACE_TIMEOUT_S,
    SESSION_INLINE_SEND_TIMEOUT_S,
)
from easycat.turn_manager import TurnManager, TurnManagerState

if TYPE_CHECKING:
    from easycat._turn_context import TurnContext
    from easycat.session._wiring import SessionWiringContext

logger = logging.getLogger(__name__)

# AEC reference capture is decimated to roughly one journaled frame per second
# even when opted in, so a debug session keeps the three-track alignment the
# debugger needs without the ~50 writes/sec/session fsync + journal pressure of
# capturing every outbound frame. At 16 kHz / 16-bit / 20 ms frames the
# pipeline produces ~50 frames/sec, so 1-in-50 lands close to 1 Hz; the exact
# rate is approximate because real frames vary in size.
_AEC_REFERENCE_CAPTURE_EVERY_N_FRAMES = 50

# How often the playout waits look again: one audio frame.
_PLAYOUT_POLL_S = 0.02
# Playback that has not moved for this long is not going to finish.
_PLAYOUT_STALL_S = 2.0

DTMF_TONE_CHUNK_ATTR = "_easycat_dtmf_tone"
"""Chunk attribute marking an in-band DTMF tone frame (set by ``Session``).

Tone frames are never turn audio: they skip turn byte/mark accounting, and
under ``journal_redaction="pii"`` their AudioOut and capture copies are
replaced with equal-length silence because the tones encode the digits.
"""

DTMF_BURST_END_CHUNK_ATTR = "_easycat_dtmf_burst_end"
"""Chunk attribute marking the last frame of an in-band DTMF burst.

Buffering transports (``LocalTransport``) start playout on it even below their
jitter-buffer pre-roll, so a burst shorter than the pre-roll still plays.
"""

_DTMF_MARK_PREFIX = "easycat_dtmf_"
# A burst on a transport that cannot name its active stream is not bound to one.
_NO_STREAM_BINDING: Final = object()
# The transport's stream-identity hook raised: the stream is unknown, so a
# burst bound to (or checked against) it is called off rather than left unbound.
_STREAM_PROBE_FAILED: Final = object()
# ``send_protected_sequence`` binds to the stream active at submission unless
# the caller captured the binding earlier.
_BIND_AT_SUBMISSION: Final = object()
# How long after a tone frame's nominal playout drained AEC reference captures
# stay masked under "pii" redaction: covers device/playout buffering between
# the delivery report and the frame reaching the reference queue.
_TONE_CAPTURE_MASK_TAIL_S = 1.0
# Delivery-reporting transports: keep at most this much tone audio queued
# ahead of playout, and stop waiting for playout progress after this long.
_TONE_PACING_AHEAD_MS = 500.0
_TONE_PACING_STALL_S = 2.0


def _aec_reference_env_override() -> bool | None:
    """Resolve the ``EASYCAT_CAPTURE_AEC_REFERENCE`` env override.

    Returns ``True``/``False`` when the env var is set to an explicit truthy or
    falsy value, or ``None`` when it is unset so the config-derived default
    wins. The env var lets a developer flip per-frame AEC reference capture on
    (or force it off) without touching code or config — mirroring the
    ``EASYCAT_DEBUGGER_AUTOLAUNCH`` escape hatch.
    """
    raw = os.getenv("EASYCAT_CAPTURE_AEC_REFERENCE")
    if raw is None:
        return None
    return is_truthy(raw)


class _PipelineTornDown(Exception):
    """Sentinel raised by the per-chunk handler once consecutive failures hit
    the fatal threshold.

    The per-chunk handler has *already* emitted the terminating
    :class:`Error` for the offending exception, so this sentinel exists only
    to break out of the receive loop and trigger teardown.  The outer
    ``except`` recognizes it and suppresses the second emit, so the fatal
    frame surfaces exactly one ``Error`` like every other frame.
    """


class _PlayoutClock:
    """Estimates when the listener finishes hearing the audio sent so far.

    Assumes each chunk plays right after the previous one. Kept per connection
    rather than per turn, because a reply sent behind a greeting plays after it.
    """

    __slots__ = ("_ends_at",)

    def __init__(self) -> None:
        self._ends_at = 0.0

    def add(self, seconds: float) -> None:
        self._ends_at = max(self._ends_at, time.monotonic()) + seconds

    def clear(self) -> None:
        self._ends_at = 0.0

    def remaining_s(self) -> float:
        return max(0.0, self._ends_at - time.monotonic())


class AudioRouter:
    """Routes audio between the transport and the pipeline stages.

    Owns the receive loop (transport -> audio/vad/stt stages) and the
    outbound drain loop (queue -> transport.send_audio).  Owns the
    playback-mark accounting, the auto-turn speech-energy counter, and
    the gated-replay book-keeping used when the classification gate
    flushes buffered TTS audio.

    Consecutive per-chunk pipeline errors above
    :attr:`_MAX_CONSECUTIVE_CHUNK_ERRORS` are treated as a genuinely
    broken pipeline and tear the session down; below that threshold a
    single bad frame is logged, surfaced as an :class:`Error`, and
    skipped so one transient backend hiccup never drops a live call.

    Outbound-queue ownership: the single :class:`BoundedAudioQueue`
    lives on :class:`Session`; the router and the
    :class:`TTSSynthesizer` both hold the same reference (drain side
    and write side).  ``Session.start`` is the only place it is
    rebuilt (after a prior teardown) and pushes the new instance to
    both via ``replace_outbound_queue``.  Transport reconnect does
    *not* affect this: e.g. the WebRTC transport resets only its own
    transport-internal outbound source on reconnect — the router
    interacts with the transport solely via ``send_audio`` and never
    holds that internal queue.
    """

    # Number of *consecutive* per-chunk pipeline failures tolerated before
    # the loop gives up and lets the session tear down.  A single bad
    # frame (malformed audio, momentary ONNX/Krisp/VAD glitch, one STT
    # send failure) must not drop the call; a sustained run of failures
    # signals a genuinely broken backend.
    _MAX_CONSECUTIVE_CHUNK_ERRORS = 10
    _INGRESS_TASK_NAME = "audio_ingress_pipeline"
    _OUTBOUND_TASK_NAME = "audio_outbound_drain"
    _INLINE_SEND_TASK_NAME = "audio_inline_send"
    _AEC_DEGRADED_EMIT_TASK_NAME = "aec_reference_degraded_emit"
    _DTMF_SEND_TASK_NAME = "dtmf_tone_playback"
    _REPLAY_PLAYOUT_TASK_NAME = "gated_replay_playout"
    # The first-frame fast path preserves an in-progress transport write across
    # caller cancellation so a frame is never half-submitted. Keep that shield
    # bounded: a half-open transport must not make barge-in or force-stop
    # permanently uncancellable.
    _INLINE_SEND_TIMEOUT_S = SESSION_INLINE_SEND_TIMEOUT_S
    _INLINE_SEND_CANCEL_GRACE_S = SESSION_INLINE_SEND_CANCEL_GRACE_TIMEOUT_S

    def __init__(
        self,
        *,
        wiring: SessionWiringContext,
        transport: Transport,
        audio_stage: AudioStage,
        vad_stage: VADStage,
        stt_stage: STTStage,
        transport_stage: TransportStage,
        turn_manager: TurnManager,
        event_bus: EventBus,
        journal_sink: SessionJournalSink,
        runtime_scope: RuntimeScope,
        run_ctx: RunContext,
        no_turn: TurnContext,
        echo_canceller: Any,
        # Outbound queue is constructed by the builder; the router receives
        # the same instance so external supplies and the TTSSynthesizer
        # keep their references valid.
        outbound_queue: BoundedAudioQueue,
        capture_aec_reference: bool = False,
    ) -> None:
        self._transport = transport
        self._transport_send_audio_is_nonblocking = bool(
            getattr(transport, "send_audio_is_nonblocking", False)
        )
        self._audio_stage = audio_stage
        self._vad_stage = vad_stage
        self._stt_stage = stt_stage
        self._transport_stage = transport_stage
        self._turn_manager = turn_manager
        self._event_bus = event_bus
        self._journal_sink = journal_sink
        self._runtime_scope = runtime_scope
        self._inline_send_scope = runtime_scope.create_child("audio-router-inline-send")
        self._inline_send_policy = RuntimeTaskPolicy(
            graceful=RuntimeMemberPolicy(
                cohort="audio-inline-send",
                signal_token=False,
                task_action=RuntimeTaskAction.FINISH,
            ),
            force=RuntimeMemberPolicy(
                cohort="audio-inline-send",
                signal_token=False,
                task_action=RuntimeTaskAction.CANCEL,
                hard_deadline=(self._INLINE_SEND_TIMEOUT_S + 2 * self._INLINE_SEND_CANCEL_GRACE_S),
            ),
        )
        self._run_ctx = run_ctx
        self._no_turn = no_turn
        self._echo_canceller = echo_canceller
        # Latches once the AEC reference feed has raised (e.g. a near/far
        # sample-rate mismatch) so we log the actionable cause exactly once
        # and stop re-attempting a feed that will keep failing for the rest
        # of the session, rather than spamming the log per outbound chunk.
        self._aec_reference_failed: bool = False
        # Latches the observability warning for transports that can only feed
        # AEC at socket-write time. Explicit server-side AEC remains supported
        # for these transports, but operators need one durable signal that the
        # reference is not tied to the remote playout clock.
        self._aec_reference_degraded_reported: bool = False

        # Whether the transport exposes ``drain_aec_reference_frames()`` — a
        # thread-safe queue populated by the output callback at actual playback
        # time.  When True, _process_chunk drains and feeds reference before
        # AudioStage.execute() so AEC3 always sees the far-end signal before the
        # near-end mic frame for the same time window.  _handle_audio_delivery
        # skips feed_reference for these transports to avoid double-feeding.
        self._transport_has_aec_drain: bool = callable(
            getattr(transport, "drain_aec_reference_frames", None)
        )

        # Per-frame AEC reference *journaling* is strictly opt-in (config knob
        # ``capture_aec_reference`` or the
        # ``EASYCAT_CAPTURE_AEC_REFERENCE`` env override). ``debug="full"`` keeps
        # a durable journal but must NOT add ~50 artifact writes/sec/session of
        # fsync + journal pressure to the live audio loop on its own. Feeding
        # the reference into the canceller (which makes AEC work) is unaffected;
        # only the optional debugger-track journaling is gated here.
        env_override = _aec_reference_env_override()
        self._capture_aec_reference: bool = (
            env_override if env_override is not None else bool(capture_aec_reference)
        )
        # Frame counter used to decimate journaled reference frames to ~1/sec
        # even when capture is enabled.
        self._aec_reference_frame_index: int = 0

        # Session-derived late-bound accessors.  The loop body reads live
        # values even when Session mutates the enable_* knobs / turn
        # pointer after construction.
        self._enable_noise_reduction = wiring.enable_noise_reduction
        self._enable_aec = wiring.enable_aec
        self._enable_vad = wiring.enable_vad
        self._auto_turn_from_stt_final = wiring.auto_turn_from_stt_final

        self._emit = wiring.emit
        self._is_running = wiring.is_running
        self._set_running = wiring.set_running
        self._current_turn = wiring.current_turn
        self._correlation_ids = wiring.correlation_ids
        self._is_stt_active = wiring.is_stt_active
        self._with_correlation = wiring.with_correlation

        # Auto-turn speech-energy detector state
        self._auto_turn_speech_frames: int = 0
        # Consecutive failures of a VAD that only serves barge-in.
        self._barge_in_vad_failures: int = 0

        # Gated replay
        self._replay_chunks_pending: int = 0
        # Depth of in-progress ``gated_replay`` enqueues. While non-zero the
        # tally counts chunks that have not reached the outbound queue yet, so
        # the "tally > 0 and queue empty" reconciliation must not fire.
        self._replay_enqueue_depth: int = 0

        # Outbound send-failure streak.  A transient ``send_audio`` failure
        # is expected to be swallowed (a turn must still complete after one
        # bad send — see test_failure_paths), so we surface a single
        # bus-level ``Error`` at the *start* of a failure streak rather than
        # one per dropped chunk.  Reset to 0 after any successful send so a
        # later failure surfaces a fresh ``Error``.
        self._outbound_send_failures: int = 0

        # Playback mark accounting
        self._playback_mark_bytes_interval: int = 4_000  # ~125ms at 16kHz/16-bit
        self._playback_mark_seq: int = 0  # session-scoped: never collide across turns
        self._playback_ack_transport: PlaybackAcknowledgements | None = playback_acknowledgements(
            transport
        )
        self._transport_reports_audio_delivery = transport_reports_audio_delivery(transport)

        # Outbound queue (single instance shared with TTS synthesizer)
        self._outbound_queue = outbound_queue

        # Tasks
        self._outbound_task: asyncio.Task[None] | None = None
        self._pipeline_task: asyncio.Task[None] | None = None

        self._init_outbound_progress()
        self._init_dtmf_state()

    def _init_outbound_progress(self) -> None:
        """Initialise what tells the drain waits how far playback has got."""
        # ``_outbound_in_flight`` counts chunks that have been dequeued but
        # whose ``transport.send_audio`` has not yet returned.
        # ``_outbound_idle`` is set whenever the queue is empty *and* no send
        # is in flight, so ``await_drain`` can wait on a real event instead of
        # busy-polling, and never returns while the final chunk is still inside
        # the transport.
        self._outbound_in_flight: int = 0
        self._playout_clock = _PlayoutClock()
        # Tones belong to no turn, so no turn's acknowledgement covers them.
        self._tones_sent_last = False
        self._pacer = TransportPacer()
        # Set between a call's end and the start of the next one.
        self._call_has_ended = False
        self._input_ignored = False
        self._outbound_idle: asyncio.Event = asyncio.Event()
        self._outbound_idle.set()
        self._outbound_send_lock = asyncio.Lock()
        # Task currently inside ``_send_outbound_chunk`` (it holds the send
        # lock there).  ``stop_outbound`` uses it to avoid joining a DTMF burst
        # that waits for the lock its own caller holds.
        self._outbound_send_owner: asyncio.Task[Any] | None = None

    def _init_dtmf_state(self) -> None:
        """Initialise in-band DTMF (``send_protected_sequence``) state.

        One burst at a time per session; the router-local waiters resolve
        completion marks on transports that only offer ``send_playback_mark``
        (no clear guard), and the pending map lets teardown settle every
        outstanding handle.
        """
        self._dtmf_lock = asyncio.Lock()
        # Burst task currently holding ``_dtmf_lock`` (and the outbound send
        # lock).  Its ``AudioOut`` handlers run on it, so a stop() or a nested
        # burst issued from them must not wait for the locks it holds.
        self._dtmf_lock_owner: asyncio.Task[Any] | None = None
        self._dtmf_mark_seq: int = 0
        self._dtmf_mark_waiters: dict[str, asyncio.Future[DTMFPlaybackOutcome]] = {}
        self._dtmf_pending: dict[
            asyncio.Future[DTMFPlaybackOutcome], asyncio.TimerHandle | None
        ] = {}
        # Upper bound (seconds) on how long each queued burst task may run;
        # a graceful ``stop_outbound`` joins bursts only within these budgets.
        self._dtmf_task_budgets: dict[asyncio.Task[Any], float] = {}
        # Under ``"pii"`` redaction, drained AEC reference frames journaled
        # while a burst is sending, or until this loop time (extended per
        # delivered tone frame), are captured as silence.  The local
        # transport reslices playout into bare bytes, so its drained frames
        # cannot carry the per-frame tone flag.
        self._dtmf_bursts_sending: int = 0
        # Tone audio submitted to a delivery-reporting (locally buffered)
        # transport but not yet reported played, across bursts.  Bursts are
        # paced against it so a long sequence never overruns a bounded
        # playback queue; a session clear or a pacing stall drops it.
        self._tone_ms_in_flight: float = 0.0
        self._tone_progress = asyncio.Event()
        self._tone_capture_mask_until: float = 0.0
        # Raw inbound PCM rate (the AEC near-end rate).  Tone frames are 8 kHz;
        # their AEC reference copy is resampled to this rate so a rate mismatch
        # cannot latch the canceller off for the rest of the call.  ``None``
        # until the first mic frame; tone references are skipped until then.
        self._aec_near_rate: int | None = None

    def _update_outbound_idle(self) -> None:
        """Set/clear the idle event based on queue depth and in-flight sends."""
        if self._outbound_in_flight == 0 and self._outbound_queue.empty():
            self._outbound_idle.set()
        else:
            self._outbound_idle.clear()

    # ── Public API ──────────────────────────────────────────────

    @property
    def outbound_queue(self) -> BoundedAudioQueue:
        return self._outbound_queue

    def replace_outbound_queue(self, queue: BoundedAudioQueue) -> None:
        """Swap the outbound queue (used by Session.start when re-creating it)."""
        self._outbound_queue = queue

    @property
    def pipeline_task(self) -> asyncio.Task[None] | None:
        return self._pipeline_task

    @property
    def outbound_task(self) -> asyncio.Task[None] | None:
        return self._outbound_task

    def start_ingress(self) -> asyncio.Task[None]:
        """Start the transport receive loop."""
        self._call_has_ended = False
        self._input_ignored = False
        self._pipeline_task = self._runtime_scope.create_journaled_task(
            self._run_pipeline(),
            name=self._INGRESS_TASK_NAME,
            journal_sink=self._journal_sink,
        )
        self._pipeline_task.add_done_callback(self._runtime_scope.log_task_exception)
        return self._pipeline_task

    def ignore_input(self) -> None:
        """Discard received audio unprocessed until the next ``start_ingress``.

        For a graceful stop that lets the last reply finish: nothing would answer
        the caller any more, and a session that lags behind its microphone would
        notice a hang-up only after working through the backlog.
        """
        self._input_ignored = True

    def start_outbound(self) -> asyncio.Task[None]:
        """Start the outbound audio drain task."""
        self._outbound_task = self._runtime_scope.create_journaled_task(
            self._drain_outbound_audio(),
            name=self._OUTBOUND_TASK_NAME,
            journal_sink=self._journal_sink,
        )
        self._outbound_task.add_done_callback(self._runtime_scope.log_task_exception)
        return self._outbound_task

    async def stop_ingress(self) -> None:
        """Cancel the ingress task and wait for it to exit."""
        task = self._pipeline_task
        current = asyncio.current_task()
        if current is not None and task is current:
            self._runtime_scope.discard(task)
        else:
            await self._runtime_scope.cancel_and_drain(self._INGRESS_TASK_NAME)
        self._pipeline_task = None

    async def stop_outbound(self, *, force: bool = False) -> None:
        """Cancel the outbound drain task and wait for it to exit.

        In-band DTMF: a graceful stop lets an in-progress tone burst finish
        sending within its time budget (drain wait + fence timeout + tone
        duration + guard margin); a forced stop first releases every
        transport clear guard, so a send held behind a deferred ``clear``
        cannot pin the send lock until the guard deadline, then cancels the
        burst.  A stop issued from a task that holds the outbound send lock
        (an ``AudioOut``/``Error`` handler on the drain task, or a tone's
        ``AudioOut`` handler on the burst task itself) cancels pending bursts
        instead of joining them: they wait for that very lock.
        Outstanding playback handles resolve ``"disconnected"``.
        """
        task = self._outbound_task
        current = asyncio.current_task()
        if force:
            self._abort_protected_playback()
            await self._runtime_scope.cancel_and_drain(self._DTMF_SEND_TASK_NAME)
        elif current is not None and (current is task or self._holds_outbound_send(current)):
            await self._runtime_scope.cancel_and_drain(self._DTMF_SEND_TASK_NAME)
        else:
            await self._drain_dtmf_sends()
        if current is not None and task is current:
            self._runtime_scope.discard(task)
        else:
            await self._runtime_scope.cancel_and_drain(self._OUTBOUND_TASK_NAME)
        self._settle_pending_dtmf("disconnected")
        await self._runtime_scope.cancel_and_drain(self._AEC_DEGRADED_EMIT_TASK_NAME)
        await self._runtime_scope.cancel_and_drain(self._REPLAY_PLAYOUT_TASK_NAME)
        # Graceful shutdown joins the transport write before reporting idle.
        # Force shutdown uses the owned task's hard deadline and leaves a
        # cancellation-resistant write parked; never re-await that survivor
        # through the raw, unbounded drain API after its cohort has parked it.
        if force:
            registry = self._inline_send_scope.survivor_registry
            parked = bool(
                registry is not None and registry.survivors(self._inline_send_scope.owner_id)
            )
            if not parked:
                await self._inline_send_scope.drain_cohort(
                    "audio-inline-send",
                    force=True,
                )
        else:
            await self._inline_send_scope.cancel_and_drain()
        self._outbound_task = None

    async def _drain_dtmf_sends(self) -> None:
        """Join pending DTMF bursts within their budget, then cancel stragglers."""
        current = asyncio.current_task()
        pending = [
            burst
            for burst in self._runtime_scope.tasks(self._DTMF_SEND_TASK_NAME)
            if burst is not current and not burst.done()
        ]
        if pending:
            # Bursts are serialized, so the budget for the whole batch is the
            # sum of their individual budgets.
            budget = sum(self._dtmf_task_budgets.get(burst, 0.0) for burst in pending)
            _done, still_pending = await asyncio.wait(pending, timeout=budget + 1.0)
            if still_pending:
                logger.warning("In-band DTMF burst did not finish during stop; cancelling it")
                self._abort_protected_playback()
                await self._runtime_scope.cancel_and_drain(self._DTMF_SEND_TASK_NAME)
                return
        await self._runtime_scope.drain(self._DTMF_SEND_TASK_NAME, suppress_errors=True)

    async def await_drain(self, timeout: float = _AUDIO_DRAIN_TIMEOUT_S) -> None:
        """Wait for outbound audio to fully drain, with a timeout.

        "Drained" means the outbound queue is empty *and* no chunk is
        still in flight inside ``transport.send_audio`` — otherwise turn
        cleanup could clear the turn pointer and emit
        ``bot_stopped_speaking`` while the final chunk is still being
        delivered, truncating the tail of the bot's last utterance.

        The wait is event-driven (``_outbound_idle``) rather than a
        busy-poll on ``sleep(0)``, so a backpressured/slow transport does
        not spin the event loop and compete with the drain task for loop
        time.  A queue that has not moved for ``timeout`` seconds (network
        backpressure, stalled connection) ends the wait, so cleanup never
        hangs indefinitely; a long reply that is still playing does not.

        Transports with a local speaker buffer (duck-typed
        ``pending_playout_ms``) are additionally waited on so the queue
        going idle does not report drained while playout is still in
        progress.  Because the local output queue can buffer far more than
        ``timeout`` seconds of audio, the playout wait uses a deadline
        derived from the transport's queued ``pending_playout_ms`` (plus a
        small margin) instead of the fixed ``timeout``, so teardown waits
        for *actual* speaker playout rather than truncating the tail.  The
        local output queue is bounded, so this deadline stays finite.
        Strict no-op for transports lacking the hook.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        if not await self._await_outbound_idle_while_moving(lambda: True, stall_timeout=timeout):
            return
        # The queue is drained, but a local speaker buffer may still hold
        # seconds of audio.  Extend the playout deadline to cover the
        # transport's reported queued playout (with a ~0.5s margin) so the
        # tail is not cut off; keep at least the original ``timeout``.
        playout_deadline = deadline
        remaining_ms = pending_playout_ms(self._transport)
        if remaining_ms is not None and remaining_ms > 0:
            playout_deadline = max(
                deadline,
                loop.time() + remaining_ms / 1000.0 + _AUDIO_PLAYOUT_MARGIN_S,
            )
        await self._await_playout_drain(playout_deadline)

    async def _await_playout_drain(self, deadline: float) -> None:
        """Wait until the transport's local playout buffer empties or time runs out.

        No-op for transports that do not expose ``pending_playout_ms``.
        """
        loop = asyncio.get_running_loop()
        while True:
            remaining = pending_playout_ms(self._transport)
            if remaining is None or remaining <= 0:
                return
            if loop.time() >= deadline:
                logger.warning("Transport playout drain timed out")
                return
            await asyncio.sleep(0.01)

    async def await_playout(
        self,
        turn: TurnContext | None,
        *,
        still_wanted: Callable[[], bool],
        confirm: bool = False,
    ) -> None:
        """Wait until the listener has heard the audio queued for ``turn``.

        Synthesis usually finishes long before playback does: TTS services
        produce speech faster than it is spoken, and the transport, the browser
        or the phone provider buffers the difference. The bot is still talking
        until that buffer runs out.

        A transport with a ``pending_playout_ms`` hook reports its own buffer.
        For the rest the end is estimated from when each chunk was sent and how
        long it lasts, and playback acknowledgements end the wait early.
        ``confirm=True`` additionally gives a transport that acknowledges
        playback a short margin to acknowledge the last byte, for callers about
        to do something that would discard unheard audio.

        Returns early once ``still_wanted()`` is false or nobody is listening any
        more. Unlike :meth:`await_drain`, the wait has no fixed limit, because a
        long reply takes long to play; it gives up only when playback stops.
        """
        if not await self._await_outbound_idle_while_moving(
            lambda: still_wanted() and not self._call_has_ended,
            stall_timeout=_AUDIO_DRAIN_TIMEOUT_S,
        ):
            return
        await self.flush_trailing_playback_mark(turn)
        ack_deadline = time.monotonic() + self._remaining_playout_s(turn) + _AUDIO_PLAYOUT_MARGIN_S
        playback = StallWatch(_PLAYOUT_STALL_S)
        while still_wanted() and not self.listener_has_left:
            remaining = self._remaining_playout_s(turn)
            if remaining <= 0:
                acknowledged = not (confirm and self._playback_ack_outstanding(turn))
                if acknowledged or time.monotonic() >= ack_deadline:
                    return
            elif playback.stalled(remaining):
                logger.warning("Transport playback stopped with %.1fs unheard", remaining)
                return
            await asyncio.sleep(min(remaining, _PLAYOUT_POLL_S) or _PLAYOUT_POLL_S)

    @property
    def listener_has_left(self) -> bool:
        """Whether the connection or the call has ended, so nobody hears the bot."""
        ingress_ended = self._pipeline_task is not None and self._pipeline_task.done()
        return ingress_ended or self._call_has_ended

    def on_call_boundary(self, event: CallAnswered | CallEnded) -> None:
        """Track whether a phone call is up.

        A transport reports the end of a call before its audio stream ends, and
        waits for the application's ``CallEnded`` handlers in between.
        """
        self._call_has_ended = isinstance(event, CallEnded)

    @property
    def hears_caller_during_playback(self) -> bool:
        """Whether speech over the bot is noticed while a reply plays out.

        Only a VAD can tell it from noise and echo. A session whose STT ends the
        turns may run without one, and then starts its next turn from idle.
        """
        return not self._auto_turn_from_stt_final() or (
            self._enable_vad() and self._barge_in_vad_failures < self._MAX_CONSECUTIVE_CHUNK_ERRORS
        )

    def disable_barge_in_vad(self, error: Exception) -> None:
        """Run the session without the VAD that only notices barge-in."""
        self._barge_in_vad_failures = self._MAX_CONSECUTIVE_CHUNK_ERRORS
        logger.warning(
            "The VAD did not start, so the caller cannot interrupt the bot while it "
            "thinks or speaks. The STT provider still ends the caller's turns. Cause: %s",
            error,
        )

    def _playback_ack_outstanding(self, turn: TurnContext | None) -> bool:
        """Whether an acknowledging transport has yet to confirm all of ``turn``."""
        return (
            turn is not None
            and self._playback_ack_transport is not None
            and turn.audio_bytes_sent > 0
            and not turn.all_sent_audio_acknowledged
        )

    async def _await_outbound_idle_while_moving(
        self,
        still_wanted: Callable[[], bool],
        *,
        stall_timeout: float,
    ) -> bool:
        """Wait for the outbound queue to empty; return ``False`` if it stalls.

        Synthesis is over by now, so the queue only gets shorter, and while the
        next chunk waits for room in the transport, the transport's buffer does.
        """
        unsent = StallWatch(stall_timeout)
        while still_wanted():
            if self._outbound_task is None or self._outbound_task.done():
                return True
            self._update_outbound_idle()
            if self._outbound_idle.is_set():
                return True
            transport_ms = pending_playout_ms(self._transport) or 0.0
            if unsent.stalled((self._outbound_queue.qsize(), transport_ms)):
                logger.warning("Outbound queue drain timed out after %.1fs", stall_timeout)
                return False
            try:
                await asyncio.wait_for(self._outbound_idle.wait(), timeout=_PLAYOUT_POLL_S)
            except TimeoutError:
                pass
        return False

    def _remaining_playout_s(self, turn: TurnContext | None) -> float:
        """Seconds of sent audio the listener has yet to hear."""
        reported_ms = pending_playout_ms(self._transport)
        if reported_ms is not None:
            return max(0.0, reported_ms / 1000.0)
        if turn is not None and turn.all_sent_audio_acknowledged and not self._tones_sent_last:
            return 0.0
        return self._playout_clock.remaining_s()

    async def queue_outbound(self, chunk: AudioChunk) -> None:
        """Enqueue a TTS chunk for the outbound drain loop."""
        await self._outbound_queue.put(chunk)

    async def try_send_first_audio_inline(self, chunk: AudioChunk) -> bool:
        """Send an uncontended first TTS frame without a queue/task handoff."""
        outbound_task = self._outbound_task
        if (
            not self._is_running()
            or outbound_task is None
            or outbound_task.done()
            or self._outbound_in_flight != 0
            or self._outbound_send_lock.locked()
            or not self._outbound_queue.empty()
        ):
            return False
        if self._transport_send_audio_is_nonblocking and self._transport_reports_audio_delivery:
            self._claim_outbound_send()
            try:
                async with self._outbound_send_lock:
                    if not self._can_send_first_audio_inline(outbound_task):
                        return False
                    await self._send_outbound_chunk(chunk, self._current_turn())
                return True
            finally:
                await self._finish_outbound_send(replayed_chunk=False)

        self._claim_outbound_send()
        turn = self._current_turn()
        ownership_started = asyncio.Event()
        try:
            send_task = await self._inline_send_scope.start_owned_task(
                self._INLINE_SEND_TASK_NAME,
                lambda: self._send_first_audio_inline_owned(
                    chunk,
                    outbound_task,
                    turn,
                    ownership_started=ownership_started,
                ),
                policy=self._inline_send_policy,
            )
        except SurvivorCapacityError:
            await self._finish_outbound_send(replayed_chunk=False)
            return False
        except BaseException:
            # Reservation is asynchronous. If cancellation or quota rejection
            # wins before the child starts, the caller still owns the in-flight
            # claim; once the child starts, its ``finally`` owns that release.
            if not ownership_started.is_set():
                await self._finish_outbound_send(replayed_chunk=False)
            raise
        return await self._await_non_cancellable_send(
            send_task,
            timeout=self._INLINE_SEND_TIMEOUT_S,
        )

    def _can_send_first_audio_inline(self, outbound_task: asyncio.Task[None]) -> bool:
        """Recheck first-frame eligibility after acquiring the send lock."""
        return (
            self._is_running()
            and self._outbound_task is outbound_task
            and not outbound_task.done()
            and self._outbound_queue.empty()
        )

    async def _send_first_audio_inline_owned(
        self,
        chunk: AudioChunk,
        outbound_task: asyncio.Task[None],
        turn: TurnContext | None,
        *,
        ownership_started: asyncio.Event,
    ) -> bool:
        """Own the send lock and in-flight count for a cancellable inline write."""
        ownership_started.set()
        try:
            async with self._outbound_send_lock:
                if not self._can_send_first_audio_inline(outbound_task):
                    return False
                await self._send_outbound_chunk(chunk, turn)
                return True
        finally:
            await self._finish_outbound_send(replayed_chunk=False)

    async def _await_non_cancellable_send(
        self,
        task: asyncio.Task[bool],
        *,
        timeout: float,
    ) -> bool:
        """Let a healthy send run normally; bound only caller cancellation.

        Before the caller is cancelled there is no router-imposed send
        deadline: ordinary transport backpressure remains healthy. Once
        cancellation arrives, the owned write gets a bounded completion window.
        A write that ignores cancellation triggers transport termination and
        remains scope-owned, locked, and in-flight until it actually exits.
        """
        cancellation: asyncio.CancelledError | None = None
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError as exc:
                current = asyncio.current_task()
                if current is None or not current.cancelling():
                    raise
                cancellation = cancellation or exc
                break

        if cancellation is None:
            return task.result()

        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except TimeoutError:
            task.cancel()
            done, _ = await asyncio.wait(
                {task},
                timeout=self._INLINE_SEND_CANCEL_GRACE_S,
            )
            if not done:
                await self._terminate_stalled_inline_send()
                done, _ = await asyncio.wait(
                    {task},
                    timeout=self._INLINE_SEND_CANCEL_GRACE_S,
                )
            if not done:
                logger.warning("Cancelled inline transport audio send remains lifecycle-owned")

        raise cancellation

    async def _terminate_stalled_inline_send(self) -> None:
        """Bound transport termination used to unblock a cancelled write."""
        try:
            async with asyncio.timeout(self._INLINE_SEND_CANCEL_GRACE_S):
                await self._transport.disconnect()
        except TimeoutError:
            logger.warning("Transport disconnect timed out while cancelling inline audio")
        except Exception:
            logger.exception("Transport disconnect failed while cancelling inline audio")

    # ── In-band DTMF (protected sequences) ─────────────────────

    def _holds_outbound_send(self, task: asyncio.Task[Any]) -> bool:
        """Whether *task* holds the outbound send lock (its handlers run on it)."""
        return task is self._outbound_send_owner or task is self._dtmf_lock_owner

    def reject_reentrant_protected_sequence(self) -> None:
        """Raise when the caller runs on the outbound send path.

        ``AudioOut`` and ``Error`` handlers run on the task that holds the
        outbound send lock (the drain task, or a tone burst).  A burst awaited
        there would wait for that lock while the lock holder waits for the
        handler, so it is rejected instead of deadlocking.
        """
        current = asyncio.current_task()
        if current is not None and self._holds_outbound_send(current):
            raise RuntimeError(
                "play_dtmf_tones() cannot be awaited from a handler on the outbound "
                "audio send path (AudioOut/Error); schedule it with asyncio.create_task()"
            )

    async def send_protected_sequence(
        self,
        chunks: Sequence[AudioChunk],
        *,
        key_count: int,
        duration_ms: int,
        fence_timeout_s: float,
        guard_margin_s: float = 5.0,
        should_continue: Callable[[], bool] | None = None,
        bound_stream: object = _BIND_AT_SUBMISSION,
    ) -> DTMFTonePlayback:
        """Send a contiguous in-band DTMF burst that a barge-in must not split.

        The burst runs as a runtime-scope task awaited through
        :func:`asyncio.shield`: cancelling the caller (a barge-in cancelling
        the turn that asked for the tones) never truncates the key sequence on
        the wire, while ``stop(force=True)`` still cancels the scope.  Bursts
        are serialized per session.  Steps:

        1. wait for queued TTS to drain, so the tones follow it;
        2. take the outbound send lock, so no other audio interleaves;
        3. on a :class:`~easycat.runtime.capabilities.ProtectedPlayback`
           transport, send a playout fence (bounded by *fence_timeout_s*;
           a clear during the fence still passes through) and arm the clear
           guard with no await in between, tagging every frame with its token;
        4. send every frame (a rejected frame aborts the guard and raises
           :class:`RuntimeError`), feeding the AEC reference and emitting
           ``AudioOut(turn_id=None)``;
        5. finish with the guard's completion mark, a router-local
           ``easycat_dtmf_N`` playback mark, or (with neither) an estimated
           completion after *duration_ms*.

        Returns once the frames were accepted; the handle's ``wait()``
        reports whether the far end played them.  Digits are never logged or
        journaled here.

        *should_continue*, when given, is checked after the drain wait and
        again after the playout fence (with no await between that check and
        arming the guard).  If it returns ``False`` no frame is sent, no guard
        is armed and :class:`~easycat._dtmf_tones.DTMFPlaybackCancelled` is
        raised.  Once the first frame is sent the predicate is ignored, so a
        started burst keeps its protection.

        The burst is bound to the stream active when this method is called,
        or to *bound_stream* when the caller captured it earlier with
        :meth:`protected_playback_stream` (``Session.play_dtmf_tones`` does,
        before rendering), when the transport names it
        (``protected_playback_stream_id()``): if a replacement stream is
        active at the checks above, or after the outbound send lock is taken,
        the burst is called off the same way, before any fence or frame
        reaches it. A hook that raises leaves the stream unknown, which calls
        the burst off too.
        """
        if not chunks:
            raise ValueError("A protected sequence needs at least one audio chunk")
        self.reject_reentrant_protected_sequence()
        if not math.isfinite(fence_timeout_s) or fence_timeout_s <= 0:
            raise ValueError("fence_timeout_s must be a positive finite number")
        if not math.isfinite(guard_margin_s) or guard_margin_s < 0:
            raise ValueError("guard_margin_s must be a non-negative finite number")
        # Bind the burst to the stream active now (unless the caller bound it
        # earlier): it may wait behind an earlier burst or queued speech while
        # the transport accepts a replacement.
        if bound_stream is _BIND_AT_SUBMISSION:
            bound_stream = self.protected_playback_stream()
        task: asyncio.Task[DTMFTonePlayback] = self._runtime_scope.create_task(
            self._DTMF_SEND_TASK_NAME,
            self._send_protected_sequence_owned(
                tuple(chunks),
                key_count=key_count,
                duration_ms=duration_ms,
                fence_timeout_s=fence_timeout_s,
                guard_margin_s=guard_margin_s,
                should_continue=should_continue,
                bound_stream=bound_stream,
            ),
        )
        self._dtmf_task_budgets[task] = (
            _AUDIO_DRAIN_TIMEOUT_S + fence_timeout_s + duration_ms / 1000 + guard_margin_s
        )
        task.add_done_callback(_consume_dtmf_task_result)
        task.add_done_callback(self._forget_dtmf_task)
        return await asyncio.shield(task)

    def protected_playback_stream(self) -> object:
        """Identity of the protected-playback transport's active stream.

        Read through the optional ``protected_playback_stream_id()`` hook of a
        :class:`~easycat.runtime.capabilities.ProtectedPlayback` transport.
        Returns :data:`_NO_STREAM_BINDING` only when the transport has no such
        hook (the burst is then not bound to a stream), and
        :data:`_STREAM_PROBE_FAILED` when the hook raises. The value is opaque:
        pass it to :meth:`send_protected_sequence` as *bound_stream*.
        """
        probe = getattr(self._transport, "protected_playback_stream_id", None)
        if protected_playback(self._transport) is None or not callable(probe):
            return _NO_STREAM_BINDING
        try:
            return probe()
        except Exception:
            logger.debug("Failed to read the protected-playback stream", exc_info=True)
            return _STREAM_PROBE_FAILED

    def _raise_if_protected_stream_changed(self, bound_stream: object) -> None:
        """Call a burst off when its stream was replaced before the first frame.

        A burst waits for earlier bursts and queued speech before it sends a
        fence or a tone; if the transport accepted a replacement stream
        meanwhile, the key sequence must not be pressed on that stream.
        """
        if bound_stream is _NO_STREAM_BINDING:
            return
        current = self.protected_playback_stream()
        if (
            bound_stream is _STREAM_PROBE_FAILED
            or current is _STREAM_PROBE_FAILED
            or current != bound_stream
        ):
            raise DTMFPlaybackCancelled(
                "In-band DTMF burst cancelled: the media stream changed or could not be "
                "identified before any tone was sent"
            )

    def _forget_dtmf_task(self, task: asyncio.Task[Any]) -> None:
        """Drop a finished burst's stop budget."""
        self._dtmf_task_budgets.pop(task, None)

    async def _send_protected_sequence_owned(
        self,
        chunks: tuple[AudioChunk, ...],
        *,
        key_count: int,
        duration_ms: int,
        fence_timeout_s: float,
        guard_margin_s: float,
        should_continue: Callable[[], bool] | None = None,
        bound_stream: object = _NO_STREAM_BINDING,
    ) -> DTMFTonePlayback:
        """Scope-owned body of :meth:`send_protected_sequence`."""
        async with self._dtmf_lock:
            self._dtmf_lock_owner = asyncio.current_task()
            try:
                await self.await_drain()
                _raise_if_dtmf_cancelled(should_continue)
                self._raise_if_protected_stream_changed(bound_stream)
                async with self._outbound_send_lock:
                    # Speech may have held the lock past a timed-out drain;
                    # recheck before a fence mark reaches a replacement stream.
                    self._raise_if_protected_stream_changed(bound_stream)
                    guard = protected_playback(self._transport)
                    fenced = False
                    token: object | None = None
                    if guard is not None:
                        fenced = await guard.wait_playout_fence(timeout_s=fence_timeout_s)
                        if not fenced:
                            logger.debug("DTMF playout fence not confirmed; sending tones anyway")
                    # Last chance to call the burst off: nothing is sent and no
                    # guard is armed yet, and no await follows before arming.
                    _raise_if_dtmf_cancelled(should_continue)
                    self._raise_if_protected_stream_changed(bound_stream)
                    if guard is not None:
                        # No await between arming the guard and the first frame:
                        # a clear issued from here on is deferred past the tones.
                        token = guard.begin_protected_playback(
                            max_duration_s=duration_ms / 1000 + guard_margin_s
                        )
                    completed = False
                    self._dtmf_bursts_sending += 1
                    try:
                        mask = self._journal_sink.redaction == "pii"
                        for index, chunk in enumerate(chunks, start=1):
                            self._tag_tone_chunk(
                                chunk, token=token, mask=mask, last=index == len(chunks)
                            )
                        # No reset here: an earlier burst's frames may still be
                        # queued, and their delivery reports release them.
                        for chunk in chunks:
                            await self._pace_tone_submission()
                            await self._send_tone_chunk(chunk)
                        mark_name, done = await self._complete_protected_sequence(
                            guard,
                            token,
                            duration_ms=duration_ms,
                            guard_margin_s=guard_margin_s,
                        )
                        completed = True
                    finally:
                        self._dtmf_bursts_sending -= 1
                        self._extend_tone_capture_mask(0.0)
                        if not completed and guard is not None and token is not None:
                            guard.abort_protected_playback(token)
            finally:
                self._dtmf_lock_owner = None
        try:
            self._journal_sink.append_record(
                name="dtmf_tones_sent",
                data={
                    "tone_count": key_count,
                    "duration_ms": duration_ms,
                    "mark_name": mark_name,
                    "transport_kind": str(getattr(self._transport, "transport_kind", "unknown")),
                    "fence": fenced,
                },
                turn_id=None,
                inherit_turn_id=False,
            )
        except Exception:
            logger.debug("Failed to journal dtmf_tones_sent", exc_info=True)
        done.add_done_callback(lambda fut: self._on_dtmf_done(fut, mark_name))
        return DTMFTonePlayback(
            key_count=key_count,
            duration_ms=duration_ms,
            mark_name=mark_name,
            _done=done,
        )

    def _tag_tone_chunk(
        self, chunk: AudioChunk, *, token: object | None, mask: bool, last: bool
    ) -> None:
        """Stamp a tone frame with its guard token, capture-mask and burst-end flags."""
        try:
            setattr(chunk, DTMF_TONE_CHUNK_ATTR, True)
            if last:
                setattr(chunk, DTMF_BURST_END_CHUNK_ATTR, True)
            if token is not None:
                setattr(chunk, PROTECTED_PLAYBACK_CHUNK_ATTR, token)
            if mask:
                setattr(chunk, REDACT_CAPTURE_CHUNK_ATTR, True)
        except Exception as exc:
            # The tag is load-bearing: an untagged tone frame would be held
            # behind a deferred clear like ordinary TTS.
            raise RuntimeError("DTMF tone frame could not be tagged") from exc

    async def _send_tone_chunk(self, chunk: AudioChunk) -> None:
        """Deliver one tone frame (caller holds the outbound send lock)."""
        self._claim_outbound_send()
        reporting = self._transport_reports_audio_delivery
        # Book the frame before the transport sees it: a reporting transport
        # may report it delivered before ``send_audio`` returns, and that
        # report must find the frame already counted as in flight.
        if reporting:
            self._tone_ms_in_flight += chunk.duration_ms
        accepted = False
        try:
            bind_turn(None)
            self._stamp_outbound_chunk(chunk, None)
            delivered = await self._transport_stage.execute(chunk, self._run_ctx, self._no_turn)
            if not delivered:
                raise RuntimeError("transport rejected DTMF audio")
            accepted = True
            if not reporting:
                await self._deliver_tone_chunk(chunk)
        finally:
            if reporting and not accepted:
                # Return only this frame's booking; earlier frames stay queued.
                self._tone_ms_in_flight = max(0.0, self._tone_ms_in_flight - chunk.duration_ms)
            await self._finish_outbound_send(replayed_chunk=False)

    async def _pace_tone_submission(self) -> None:
        """Hold the next tone frame while too much tone audio awaits playout.

        Delivery-reporting transports (local, WebRTC) buffer outbound audio in
        bounded queues and report each frame when it plays.  Submitting a long
        burst at once would overrun those queues and reject its tail after
        part of the key sequence was already queued.  The count spans bursts:
        a burst starts with the earlier bursts' unplayed frames still booked.
        Without delivery progress for ``_TONE_PACING_STALL_S`` the burst is
        stopped with ``RuntimeError`` instead of submitting more frames: a
        stall does not prove the queued frames were discarded, so their
        bookings are kept (only a transport clear, through
        :meth:`forget_unplayed_audio`, releases them).  A stalled transport
        therefore surfaces as an error rather than a hang or an overrun.
        """
        if not self._transport_reports_audio_delivery:
            return
        while self._tone_ms_in_flight >= _TONE_PACING_AHEAD_MS:
            self._tone_progress.clear()
            try:
                await asyncio.wait_for(self._tone_progress.wait(), _TONE_PACING_STALL_S)
            except TimeoutError:
                raise RuntimeError(
                    "transport playout stalled; in-band DTMF burst stopped"
                ) from None

    def forget_unplayed_audio(self) -> None:
        """Drop playout bookkeeping after the transport discarded queued audio.

        Nothing is left to wait for, and cleared tone frames are never reported
        played, so their bookings would otherwise shrink every later burst's
        pacing window.
        """
        self._playout_clock.clear()
        self._tone_ms_in_flight = 0.0
        self._tone_progress.set()

    async def _deliver_tone_chunk(self, chunk: AudioChunk) -> None:
        """AEC reference + ``AudioOut`` for a delivered tone frame (no turn)."""
        # Decided from the sink as well as the frame flag: a reporting
        # transport's delivered chunk need not carry the capture flag.
        mask = (
            getattr(chunk, REDACT_CAPTURE_CHUNK_ATTR, False)
            or self._journal_sink.redaction == "pii"
        )
        masked = AudioChunk(data=bytes(len(chunk.data)), format=chunk.format) if mask else None
        self._playout_clock.add(chunk.duration_ms / 1000.0)
        self._tones_sent_last = True
        self._extend_tone_capture_mask(chunk.duration_ms / 1000)
        if self._transport_reports_audio_delivery:
            self._tone_ms_in_flight = max(0.0, self._tone_ms_in_flight - chunk.duration_ms)
            self._tone_progress.set()
        # Until the first mic frame reveals the near-end rate the reference is
        # skipped: an 8 kHz tone fed first would pin a rate-latching canceller
        # (LiveKitAEC) to 8 kHz and make every later 16 kHz mic frame fail.
        near_rate = self._aec_near_rate
        skip_feed = self._aec_reference_failed or self._transport_has_aec_drain
        if self._enable_aec() and not skip_feed and near_rate is not None:
            reference = chunk
            if near_rate != chunk.format.sample_rate:
                reference = resample_chunk(chunk, near_rate)
            capture = (
                AudioChunk(data=bytes(len(reference.data)), format=reference.format)
                if masked is not None
                else None
            )
            await self._report_degraded_aec_reference_once()
            await self._feed_reference_or_disable(reference, None, capture_chunk=capture)
        # Bypass turn correlation: tone frames belong to the session, not to
        # whichever turn is active while they play.
        session_id, _ = self._correlation_ids()
        await self._event_bus.emit(
            AudioOut(chunk=masked or chunk, session_id=session_id, turn_id=None)
        )

    def _extend_tone_capture_mask(self, playout_s: float) -> None:
        """Keep drained AEC reference captures masked past a tone frame."""
        try:
            now = asyncio.get_running_loop().time()
        except RuntimeError:
            return
        self._tone_capture_mask_until = max(
            self._tone_capture_mask_until,
            now + playout_s + _TONE_CAPTURE_MASK_TAIL_S,
        )

    def _mask_drained_reference_capture(self, reference: AudioChunk) -> bool:
        """Whether a drained AEC reference frame must be journaled as silence."""
        if self._journal_sink.redaction != "pii":
            return False
        if getattr(reference, DTMF_TONE_CHUNK_ATTR, False) is True:
            return True
        if self._dtmf_bursts_sending > 0:
            return True
        return asyncio.get_running_loop().time() < self._tone_capture_mask_until

    async def _complete_protected_sequence(
        self,
        guard: ProtectedPlayback | None,
        token: object | None,
        *,
        duration_ms: int,
        guard_margin_s: float,
    ) -> tuple[str | None, asyncio.Future[DTMFPlaybackOutcome]]:
        """Send the completion mark and return ``(mark_name, outcome future)``."""
        loop = asyncio.get_running_loop()
        done: asyncio.Future[DTMFPlaybackOutcome] = loop.create_future()
        if guard is not None and token is not None:
            transport_future = await guard.end_protected_playback(token)
            mark_name = getattr(token, "mark_name", None)
            self._dtmf_pending[done] = None
            transport_future.add_done_callback(
                lambda fut: self._resolve_dtmf(done, _transport_outcome(fut))
            )
            return (mark_name if isinstance(mark_name, str) else None), done
        ack_transport = self._playback_ack_transport
        if ack_transport is not None:
            self._dtmf_mark_seq += 1
            requested = f"{_DTMF_MARK_PREFIX}{self._dtmf_mark_seq}"
            self._dtmf_mark_waiters[requested] = done
            self._dtmf_pending[done] = None
            try:
                mark_name = await ack_transport.send_playback_mark(name=requested)
            except Exception:
                logger.debug("Failed to send DTMF completion mark", exc_info=True)
                self._dtmf_mark_waiters.pop(requested, None)
                self._resolve_dtmf(done, "disconnected")
                return requested, done
            if done.done():
                # Acknowledged before ``send_playback_mark`` returned: the ack
                # already dropped the pending entry; do not re-register it.
                return mark_name, done
            if mark_name != requested and self._dtmf_mark_waiters.pop(requested, None) is not None:
                self._dtmf_mark_waiters[mark_name] = done
            self._dtmf_pending[done] = loop.call_later(
                duration_ms / 1000 + guard_margin_s,
                self._expire_dtmf_mark,
                mark_name,
            )
            return mark_name, done
        self._dtmf_pending[done] = loop.call_later(
            duration_ms / 1000,
            self._resolve_dtmf,
            done,
            "estimated",
        )
        return None, done

    def _expire_dtmf_mark(self, mark_name: str) -> None:
        """Resolve an unacknowledged router-local DTMF mark as ``"timeout"``."""
        waiter = self._dtmf_mark_waiters.pop(mark_name, None)
        if waiter is not None:
            self._resolve_dtmf(waiter, "timeout")

    def _resolve_dtmf(
        self,
        done: asyncio.Future[DTMFPlaybackOutcome],
        outcome: DTMFPlaybackOutcome,
    ) -> None:
        """Resolve one playback outcome once and drop its pending timer."""
        timer = self._dtmf_pending.pop(done, None)
        if timer is not None:
            timer.cancel()
        if not done.done():
            done.set_result(outcome)

    def _settle_pending_dtmf(self, outcome: DTMFPlaybackOutcome) -> None:
        """Resolve every outstanding DTMF playback handle (teardown)."""
        self._dtmf_mark_waiters.clear()
        for done in list(self._dtmf_pending):
            self._resolve_dtmf(done, outcome)

    def _abort_protected_playback(self) -> None:
        """Release every transport clear guard (force stop), best-effort."""
        guard = protected_playback(self._transport)
        if guard is None:
            return
        try:
            guard.abort_protected_playback(None)
        except Exception:
            logger.debug("Failed to abort protected playback", exc_info=True)

    def _on_dtmf_done(
        self,
        done: asyncio.Future[DTMFPlaybackOutcome],
        mark_name: str | None,
    ) -> None:
        """Journal the final outcome of one DTMF burst."""
        outcome: DTMFPlaybackOutcome = (
            "disconnected" if done.cancelled() else _transport_outcome(done)
        )
        try:
            self._journal_sink.append_record(
                name="dtmf_tones_completed",
                data={"mark_name": mark_name, "outcome": outcome},
                turn_id=None,
                inherit_turn_id=False,
            )
        except Exception:
            logger.debug("Failed to journal dtmf_tones_completed", exc_info=True)

    def reset_speech_detection(self) -> None:
        """Reset the auto-turn speech-energy counter.

        Plumbed into ``STTCommitter.cancel`` via
        ``on_speech_detection_reset`` so a cancellation while a partial
        speech-energy run was accruing does not start a turn next chunk.
        """
        self._auto_turn_speech_frames = 0

    def reset_replay_chunks(self) -> None:
        """Zero the gated-replay pending counter (Session calls this on turn reset)."""
        self._replay_chunks_pending = 0

    def discard_pending_capture_audio(self) -> None:
        """Discard raw far-end frames queued before capture became allowed."""
        if self._transport_has_aec_drain:
            drain_aec_reference_frames(self._transport)

    async def gated_replay(self, events: list[Any]) -> None:
        """Replay buffered TTS audio chunks through the outbound queue.

        Transitions through BOT_SPEAKING so that caller speech during
        replay is treated as barge-in and the corresponding events fire.
        Called by the classification gate flush callback.
        """
        from easycat.events import TTSAudio

        already_replaying = self._turn_manager.state == TurnManagerState.BOT_SPEAKING
        # Only flush the outbound queue on the first replay call.
        # A second call (for late gate frames) must not drop audio
        # that the first replay enqueued.
        if not already_replaying:
            self._outbound_queue.flush()
        chunks = [ev.chunk for ev in events if isinstance(ev, TTSAudio)]
        if chunks:
            # Hold off tally reconciliation until every counted chunk is
            # actually queued.  The tally is claimed up front so a chunk that
            # drains mid-loop still decrements it, which leaves a window where
            # it counts chunks the queue has never seen — and the
            # ``bot_started_speaking()`` await below suspends right inside it.
            # A concurrent ``_finish_outbound_send`` would otherwise read
            # "tally > 0 and queue empty", zero the tally, and fire a premature
            # ``bot_stopped_speaking``: the turn manager drops to IDLE while
            # replay audio is still to play, so caller speech during replay
            # takes the new-turn path instead of barge-in (gh 1007).
            self._replay_enqueue_depth += 1
            try:
                self._replay_chunks_pending += len(chunks)
                if not already_replaying:
                    await self._turn_manager.bot_started_speaking()
                for chunk in chunks:
                    # Tag each replay chunk so the drain loop only decrements
                    # ``_replay_chunks_pending`` (and only fires
                    # ``bot_stopped_speaking``) when an actual replay chunk
                    # drains.  Without the tag the bare counter would be
                    # decremented by *any* chunk sharing the outbound queue
                    # (e.g. interleaved synthesis or hold audio), which could
                    # leave BOT_SPEAKING early and truncate the replayed tail.
                    # Guarded: providers are duck-typed, so a foreign chunk
                    # class (slots/frozen/NamedTuple) may reject the tag; it
                    # then simply doesn't count against the replay tally.
                    try:
                        chunk._easycat_replay_chunk = True
                    except Exception:
                        logger.debug("Failed to tag replay chunk", exc_info=True)
                    await self._outbound_queue.put(chunk)
            finally:
                self._replay_enqueue_depth -= 1
                await self._reconcile_abandoned_replay()

    async def _reconcile_abandoned_replay(self) -> None:
        """Clear a replay tally whose chunks never reached the queue.

        The enqueue guard above suppresses the ``_finish_outbound_send``
        reconciliation, so an enqueue that is cancelled — or whose
        ``bot_started_speaking()`` raises — before any chunk is queued would
        leave a claimed tally with no queued chunk left to drain and clear it.
        The session would then sit in BOT_SPEAKING forever and treat the next
        caller utterance as barge-in.  Re-run the same empty-queue
        reconciliation once the outermost enqueue exits, on the exceptional
        path too.

        A no-op on the normal path: the chunks are queued by then, so the
        queue is not empty.
        """
        if self._replay_enqueue_depth != 0:
            return
        if self._replay_chunks_pending <= 0 or not self._outbound_queue.empty():
            return
        # Zero the tally before awaiting so the state stays consistent even if
        # a cancelled caller cuts the emit short.
        self._replay_chunks_pending = 0
        if self._turn_manager.state == TurnManagerState.BOT_SPEAKING:
            await self._turn_manager.bot_stopped_speaking()

    def on_playback_ack(self, event: PlaybackMarkAck) -> None:
        """Track acknowledged playout byte positions for the active turn."""
        waiter = self._dtmf_mark_waiters.pop(event.mark_name, None)
        if waiter is not None:
            # In-band DTMF completion mark on a mark-only transport: tone
            # marks never carry turn byte positions, so stop here.  A mark the
            # transport retired itself (a clear, stop or close discarded what
            # was queued before it) confirms nothing, so it is not "played".
            self._resolve_dtmf(waiter, "disconnected" if event.retired else "played")
            return
        turn = self._current_turn()
        if not turn:
            return
        acked_bytes = turn.playback_mark_to_bytes.pop(event.mark_name, None)
        if acked_bytes is None or event.retired:
            # A retired mark is settled, but it confirms no playout position.
            return
        if turn.playback_ack_log and acked_bytes < turn.playback_ack_log[-1][1]:
            acked_bytes = turn.playback_ack_log[-1][1]
        turn.playback_ack_log.append((event.timestamp, acked_bytes))

    async def on_audio_delivered(self, event: TransportAudioDelivered) -> None:
        """Finalize accounting for buffered transports at their no-clear point."""
        from easycat._turn_context import TurnContext as _TurnCtx

        session_id, _ = self._correlation_ids()
        if (
            event.session_id is not None
            and session_id is not None
            and event.session_id != session_id
        ):
            return

        if getattr(event.chunk, DTMF_TONE_CHUNK_ATTR, False):
            # Tone frames belong to the session, never to whichever turn is
            # active.  Ownership comes from the event's session stamp (or the
            # chunk's, when the transport forwards the original chunk).
            owner = event.session_id or getattr(event.chunk, "_easycat_session_id", None)
            if (owner is not None and owner == session_id) or (
                owner is None and self._accept_unscoped_audio_delivery()
            ):
                await self._deliver_tone_chunk(event.chunk)
            return

        active = self._current_turn()
        turn = None
        if isinstance(event.turn_ref, _TurnCtx):
            # A turn reference proves ownership only when the transport callback
            # is scoped to this session, or when it is literally this router's
            # current turn.  Shared EventBus deployments otherwise expose every
            # session to every buffered transport callback, and trusting an
            # unscoped foreign TurnContext can leak/re-label another session's
            # audio.
            if event.session_id == session_id or event.turn_ref is active:
                turn = event.turn_ref
            else:
                return
        elif event.session_id == session_id:
            if active is not None and (event.turn_id is None or active.id == event.turn_id):
                turn = active
        elif active is not None and event.turn_id is not None and active.id == event.turn_id:
            turn = active
        elif (
            active is not None
            and event.session_id is None
            and event.turn_id is None
            and event.turn_ref is None
            and self._accept_unscoped_audio_delivery()
        ):
            # Fully-unscoped callback: a custom reporting transport that
            # declares ``reports_audio_delivery = True`` and emits a bare
            # ``TransportAudioDelivered(chunk=...)`` with no ownership
            # metadata.  Only a private single-router bus can safely attribute
            # that callback to this session; shared buses must require stamped
            # session/turn metadata so one delivery cannot be relabeled by every
            # session router subscribed to the bus.
            turn = active
        else:
            return

        turn_id = event.turn_id or (turn.id if turn is not None else None)
        await self._handle_audio_delivery(event.chunk, turn)
        await self._emit(AudioOut(chunk=event.chunk, turn_id=turn_id))

    def _accept_unscoped_audio_delivery(self) -> bool:
        """Return whether a bare delivery callback is attributable to this router.

        ``TransportAudioDelivered`` is an internal bus event, and every Session
        installs one ``AudioRouter.on_audio_delivered`` handler.  A delivery
        event with no session id, turn id, or turn reference has no ownership
        proof, so it is safe to accept only when this router is the sole audio
        delivery router on the bus.  App-level observers do not affect this
        check; a second router means the bus is shared across sessions and bare
        delivery callbacks must be dropped instead of relabeled.
        """
        routers = []
        for handler in self._event_bus.subscribers(TransportAudioDelivered):
            target = getattr(handler, "__wrapped__", handler)
            if getattr(target, "__func__", None) is AudioRouter.on_audio_delivered and isinstance(
                getattr(target, "__self__", None), AudioRouter
            ):
                routers.append(target)
        return len(routers) == 1 and routers[0] == self.on_audio_delivered

    # ── Internal: ingress loop ─────────────────────────────────

    async def _run_pipeline(self) -> None:
        """Main audio receive loop: Transport -> AEC -> Noise Reduction -> VAD -> STT."""
        # Tracks consecutive per-chunk failures.  Reset to 0 after every
        # frame that processes cleanly so only a sustained run trips the
        # fatal threshold.
        consecutive_errors = 0
        try:
            async for chunk in self._transport.receive_audio():
                if not self._is_running():
                    break
                if self._input_ignored:
                    continue

                # A failure inside a single frame's stage pipeline (noise
                # reduction, VAD, or STT) must not kill the whole live
                # call — one malformed frame or a momentary backend glitch
                # is logged + surfaced as an Error and the frame is
                # skipped.  Only the outer handler (below) deals with
                # genuinely fatal conditions: transport iterator
                # exhaustion/cancellation, or a sustained run of failures.
                try:
                    await self._process_chunk(chunk)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    consecutive_errors += 1
                    logger.warning(
                        "Pipeline chunk failed (%d/%d consecutive); skipping frame",
                        consecutive_errors,
                        self._MAX_CONSECUTIVE_CHUNK_ERRORS,
                        exc_info=True,
                    )
                    await self._emit(Error(exception=exc, stage=ErrorStage.PIPELINE))
                    if consecutive_errors >= self._MAX_CONSECUTIVE_CHUNK_ERRORS:
                        logger.error(
                            "Pipeline exceeded %d consecutive chunk errors; tearing down",
                            self._MAX_CONSECUTIVE_CHUNK_ERRORS,
                        )
                        # Break out via a sentinel rather than re-raising
                        # ``exc``: the Error for ``exc`` was already emitted
                        # just above, so re-raising it would make the outer
                        # handler emit a duplicate Error for the same fatal
                        # frame.  The outer handler suppresses this sentinel.
                        raise _PipelineTornDown from exc
                    continue
                else:
                    consecutive_errors = 0

        except asyncio.CancelledError:
            pass
        except _PipelineTornDown:
            # Terminal teardown after sustained per-chunk failures.  The
            # Error was already emitted by the per-chunk handler; do not
            # emit a second one for the same fatal frame.
            pass
        except Exception as exc:
            logger.exception("Pipeline error")
            await self._emit(Error(exception=exc, stage=ErrorStage.PIPELINE))
        finally:
            # When the pipeline exits (transport disconnect, cancellation, or
            # error), the Session needs to know so callers polling
            # ``is_running`` can detect the transport is gone.
            #
            # We do NOT close the outbound queue here — an in-flight turn
            # (agent + TTS) may still be producing audio that needs to drain.
            # Session.stop() handles full cleanup.
            if self._is_running():
                logger.debug("Pipeline exited while session was running; marking session stopped")
                self._set_running(False)

    async def _feed_reference_or_disable(
        self,
        chunk: AudioChunk,
        turn: TurnContext | None,
        *,
        capture_chunk: AudioChunk | None = None,
    ) -> None:
        """Feed one far-end reference frame into AEC, latching off on failure.

        Single owner of the far-end feed, shared by both reference-feed
        paths: the drain path (``_feed_transport_aec_reference``, used by
        delivery-reporting transports that expose
        ``drain_aec_reference_frames()`` — local + webrtc) and the
        non-drain path (``_handle_audio_delivery``).  A feed failure (most
        commonly a near/far sample-rate mismatch, which LiveKitAEC rejects
        with a ValueError) latches ``_aec_reference_failed`` so the
        actionable cause is logged exactly once and no further feeds are
        attempted for the rest of the session.  On a successful feed it
        journals the decimated reference frame when capture is opted in and
        an artifact store is present — the far-end leg is the one AEC track
        the pipeline never journals on its own.  *capture_chunk* replaces the
        journaled copy (used to journal silence for PII-masked DTMF tones).
        """
        if self._aec_reference_failed:
            return
        try:
            self._echo_canceller.feed_reference(chunk)
        except Exception:
            self._aec_reference_failed = True
            logger.warning(
                "AEC reference disabled for this session: feed_reference failed "
                "(commonly a near/far sample-rate mismatch). Echo cancellation will "
                "not subtract bot playback. Align the TTS/transport output rate with "
                "the mic rate or resample before AEC.",
                exc_info=True,
            )
            return
        if (
            self._capture_aec_reference
            and self._run_ctx.artifact_store is not None
            and (
                self._run_ctx.audio_capture_enabled is None
                or self._run_ctx.audio_capture_enabled()
            )
        ):
            await self._maybe_record_aec_reference(capture_chunk or chunk, turn)

    async def _feed_transport_aec_reference(
        self, mic_chunk: AudioChunk, turn: TurnContext | None
    ) -> None:
        """Drain the transport's AEC reference queue and feed each frame.

        Called from _process_chunk before AudioStage.execute() so the AEC3
        adaptive filter always receives the far-end reference before the
        near-end mic frame for the same time window.  Applies to
        delivery-reporting transports that expose
        ``drain_aec_reference_frames()`` (local + webrtc).  Guards on
        _enable_aec(), _transport_has_aec_drain, and _aec_reference_failed
        so it is safe to call unconditionally when the audio stage runs.
        Each drained frame is fed (and journaled) through
        ``_feed_reference_or_disable``, which latches _aec_reference_failed
        on the first exception so future calls are skipped without log spam.
        """
        if (
            not self._enable_aec()
            or not self._transport_has_aec_drain
            or self._aec_reference_failed
        ):
            return
        frames = drain_aec_reference_frames(self._transport)
        if not frames:
            return
        for reference in frames:
            if self._aec_reference_failed:
                break
            # Typed reference frames preserve the actual far-end format.
            # Legacy third-party transports may still return raw bytes from
            # the original optional hook; retain the prior mic-format fallback
            # for compatibility, while built-in transports never need to guess.
            ref_chunk = (
                reference
                if isinstance(reference, AudioChunk)
                else AudioChunk(data=reference, format=mic_chunk.format)
            )
            # AEC always gets the real far-end audio; only the journaled copy
            # of an in-band DTMF frame is silenced under "pii" redaction.
            capture = (
                AudioChunk(data=bytes(len(ref_chunk.data)), format=ref_chunk.format)
                if self._mask_drained_reference_capture(ref_chunk)
                else None
            )
            await self._feed_reference_or_disable(ref_chunk, turn, capture_chunk=capture)

    async def _process_chunk(self, chunk: AudioChunk) -> None:
        """Run a single received frame through the stage pipeline.

        Raises on any stage failure so the caller can apply the
        per-chunk error policy (skip + surface) without conflating it
        with fatal transport-iterator conditions.
        """
        # Decide at ingress so pre-roll and smart-turn buffers cannot later
        # inherit a newly granted consent decision.
        audio_capture_allowed(self._run_ctx, chunk)
        self._aec_near_rate = chunk.format.sample_rate

        # Snapshot the active turn once so all stage calls operate on the
        # same context.
        turn = self._current_turn() or self._no_turn
        # This runs in the long-lived pipeline task (created at session start,
        # before any turn), so it cannot inherit the turn id from the context
        # that started the turn — bind it here so records emitted while
        # processing this frame (and the loop's error handlers) are correlated
        # (cleared to "-" while idle).
        bind_turn(None if turn is self._no_turn else turn.id)

        with observability.span(
            "easycat.transport.receive",
            {"easycat.surface": "stt"},
        ):
            chunk_bytes = getattr(chunk, "data", None)
            if isinstance(chunk_bytes, (bytes, bytearray)):
                observability.increment_counter(
                    "easycat.audio.bytes.total",
                    value=len(chunk_bytes),
                    attributes={"easycat.surface": "stt"},
                )
                observability.increment_counter(
                    "easycat.audio.frames.total",
                    attributes={"easycat.surface": "stt"},
                )
            await self._emit(AudioIn(chunk=chunk))

        # Stages 1-2: Echo cancellation + Noise reduction via AudioStage.
        # AudioStage wraps both so a single journal record covers the pair
        # as one replay stage.  For delivery-reporting transports that expose
        # a synchronous AEC reference drain queue via
        # drain_aec_reference_frames() (local + webrtc), feed all far-end
        # frames accumulated since the last mic callback *before*
        # AudioStage.execute() so AEC3 always receives the far-end signal
        # before the near-end echo.
        if self._enable_noise_reduction() or self._enable_aec():
            await self._feed_transport_aec_reference(chunk, turn)
            chunk = await self._audio_stage.execute(chunk, self._run_ctx, turn)

        # Stage 3: VAD (optional) via VADStage.
        deferred_vad_events: list[Any] = []
        if self._enable_vad():
            vad_events = await self._detect_vad_events(chunk, turn)
            deferred_vad_events = await self._route_vad_events_before_stt(vad_events)

        # TurnManager always sees raw audio frames for pre-roll buffering
        self._turn_manager.on_audio_frame(chunk)

        # Stage 4: Feed audio to STT (if listening)
        try:
            await self._send_chunk_to_stt(chunk)
        finally:
            # Apply the VAD provider's already-observed state transition even
            # when STT rejects the boundary frame. Once a stop is deferred,
            # replay every later event after the send attempt so the original
            # provider ordering is preserved.
            for vad_event in deferred_vad_events:
                # Open the pause epoch before publishing VADStopSpeaking.
                # STTCommitter subscribes to that event and must capture the
                # exact new pause lease when it creates the delayed commit.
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
        if self._barge_in_vad_failures >= self._MAX_CONSECUTIVE_CHUNK_ERRORS:
            return []
        try:
            vad_events = await self._vad_stage.execute(chunk, self._run_ctx, turn)
        except Exception as exc:
            self._barge_in_vad_failures += 1
            if self._barge_in_vad_failures >= self._MAX_CONSECUTIVE_CHUNK_ERRORS:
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
        """Start auto-turn STT when needed and send one active-turn frame."""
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

    async def _route_vad_events_before_stt(self, vad_events: list[Any]) -> list[Any]:
        """Emit events before the first stop, then defer the remaining suffix."""
        deferred_events: list[Any] = []
        deferring = False
        for vad_event in vad_events:
            vad_event = self._with_correlation(vad_event)
            # The stop-producing frame must reach STT before a pause can
            # schedule commit_segment() or end_stream(). Otherwise a
            # zero-delay commit/end command can overlap the provider's
            # send_audio() for that final frame.
            if deferring or isinstance(vad_event, VADStopSpeaking):
                deferring = True
                deferred_events.append(vad_event)
                continue
            await self._emit(vad_event)
            await self._apply_vad_event(vad_event)
        return deferred_events

    # ── Internal: outbound drain ───────────────────────────────

    async def _drain_outbound_audio(self) -> None:
        """Send queued outbound audio to the transport with backpressure."""
        while True:
            if not self._is_running() and self._outbound_queue.empty():
                break
            # Before the chunk leaves the queue, so a barge-in can flush it.
            await self._pacer.wait_for_room(self._transport, still_wanted=self._is_running)
            try:
                chunk = await self._outbound_queue.get()
            except asyncio.QueueEmpty:
                break
            # A chunk only counts against the replay tally if it was
            # actually tagged as a replay chunk in ``gated_replay`` — not
            # merely because replay chunks are pending.  This keeps the
            # tally correct even if a non-replay chunk shares the outbound
            # queue while replay audio is still draining.
            # ``getattr`` keeps foreign chunk objects (duck-typed providers,
            # app-injected hold audio) from killing the drain task here.
            replayed_chunk = self._replay_chunks_pending > 0 and getattr(
                chunk, "_easycat_replay_chunk", False
            )
            turn = self._current_turn()
            # Claim before waiting for the send lock. Otherwise a contended
            # dequeued chunk disappears from both queue depth and in-flight
            # accounting, allowing await_drain() to report a false idle gap.
            self._claim_outbound_send()
            try:
                async with self._outbound_send_lock:
                    await self._send_outbound_chunk(chunk, turn)
            finally:
                await self._finish_outbound_send(replayed_chunk=replayed_chunk)

        await self.flush_trailing_playback_mark()

    def _claim_outbound_send(self) -> None:
        """Count a dequeued or inline chunk before its first ownership await."""
        self._outbound_in_flight += 1
        self._update_outbound_idle()

    async def _send_outbound_chunk(
        self,
        chunk: AudioChunk,
        turn: TurnContext | None,
    ) -> None:
        """Deliver one claimed chunk and apply shared accounting/error policy."""
        bind_turn(turn.id if turn is not None else None)
        owner = asyncio.current_task()
        self._outbound_send_owner = owner
        try:
            self._stamp_outbound_chunk(chunk, turn)
            delivered = await self._transport_stage.execute(
                chunk, self._run_ctx, turn or self._no_turn
            )
            self._outbound_send_failures = 0
            if delivered and not self._transport_reports_audio_delivery:
                await self._handle_audio_delivery(chunk, turn)
                await self._emit(
                    AudioOut(chunk=chunk, turn_id=turn.id if turn is not None else None)
                )
        except Exception as exc:
            logger.exception("Failed to send audio to transport")
            self._outbound_send_failures += 1
            if self._outbound_send_failures == 1:
                try:
                    await self._emit(Error(exception=exc, stage=ErrorStage.TTS))
                except Exception:
                    logger.debug("Failed to emit outbound send Error", exc_info=True)
        finally:
            if self._outbound_send_owner is owner:
                self._outbound_send_owner = None

    async def _finish_outbound_send(self, *, replayed_chunk: bool) -> None:
        """Release one claimed chunk after send and delivery accounting finish."""
        self._outbound_in_flight = max(0, self._outbound_in_flight - 1)
        self._update_outbound_idle()
        replay_pending_finished = False
        if replayed_chunk:
            self._replay_chunks_pending = max(0, self._replay_chunks_pending - 1)
            replay_pending_finished = self._replay_chunks_pending == 0
        if (
            self._replay_chunks_pending > 0
            and self._replay_enqueue_depth == 0
            and self._outbound_queue.empty()
        ):
            # DROP_OLDEST can evict replay chunks before the drain sees
            # them; once the real queue empties, reconcile the tally.  Skipped
            # while ``gated_replay`` is still enqueuing: there the tally leads
            # the queue by design and an empty queue proves nothing (gh 1007).
            self._replay_chunks_pending = 0
            replay_pending_finished = True
        if replay_pending_finished and self._turn_manager.state == TurnManagerState.BOT_SPEAKING:
            self._finish_replay_after_playout()

    def _finish_replay_after_playout(self) -> None:
        """Leave BOT_SPEAKING once the replayed audio has been heard.

        Runs as its own task because the caller is the outbound drain loop,
        which has to keep sending while the far end plays what it buffered.
        """
        activity = self._turn_manager.capture_activity()
        turn = self._current_turn()

        def _still_replaying() -> bool:
            return (
                activity.guard()
                and self._turn_manager.state == TurnManagerState.BOT_SPEAKING
                and self._replay_chunks_pending == 0
            )

        async def _finish() -> None:
            await self.await_playout(turn, still_wanted=_still_replaying)
            if _still_replaying():
                await self._turn_manager.bot_stopped_speaking()

        task: asyncio.Task[None] = self._runtime_scope.create_task(
            self._REPLAY_PLAYOUT_TASK_NAME, _finish()
        )
        task.add_done_callback(self._runtime_scope.log_task_exception)

    async def flush_trailing_playback_mark(self, turn: TurnContext | None = None) -> None:
        """Emit a playback mark for queued tail bytes that missed the throttle interval."""
        turn = turn or self._current_turn()
        if turn and turn.bytes_since_last_mark > 0 and self._playback_ack_transport is not None:
            turn.bytes_since_last_mark = 0
            await self._send_playback_mark(turn)

    def _stamp_outbound_chunk(self, chunk: AudioChunk, turn: TurnContext | None) -> None:
        """Attach session/turn ownership so buffered transports can report later delivery."""
        session_id, _ = self._correlation_ids()
        # Guarded: a foreign chunk class that rejects the stamp must still be
        # sent (unstamped delivery loses attribution, not audio).
        try:
            chunk._easycat_session_id = session_id
            chunk._easycat_turn_id = turn.id if turn is not None else None
            chunk._easycat_turn_ref = turn
        except Exception:
            logger.debug("Failed to stamp outbound audio chunk metadata", exc_info=True)

    async def _handle_audio_delivery(
        self,
        chunk: AudioChunk,
        turn: TurnContext | None,
    ) -> None:
        # Feeding the far-end reference into AEC is a *side effect* of audio
        # delivery, not part of it.  A reference-feed failure (most commonly a
        # near/far sample-rate mismatch, which LiveKitAEC rejects with a
        # ValueError) must never be attributed to "Failed to send audio to
        # transport" nor suppress the downstream AudioOut emit / playback-mark
        # accounting.  Isolate it here: log the real cause once and continue
        # with the bot's audio still being delivered and tracked.
        #
        # Delivery-reporting transports that expose drain_aec_reference_frames()
        # (local + webrtc) feed the reference in _process_chunk (before the
        # near-end mic frame is processed) so AEC3 receives the far-end signal
        # before the near-end echo for every mic window.  Skip the feed here for
        # those transports to avoid double-feeding the same audio through the
        # adaptive filter; non-drain transports feed (and journal) it here via
        # the shared _feed_reference_or_disable owner.
        skip_feed = self._aec_reference_failed or self._transport_has_aec_drain
        if self._enable_aec() and not skip_feed:
            await self._report_degraded_aec_reference_once()
            await self._feed_reference_or_disable(chunk, turn)

        sent_size = len(chunk.data)
        self._playout_clock.add(chunk.duration_ms / 1000.0)
        self._tones_sent_last = False
        # Never accrue byte counters on the long-lived _no_turn singleton
        # (it is created once and never replaced).  Real callers always
        # pass current_turn() (real-or-None); this keeps _no_turn inert
        # and consistent with the guards in STTCommitter.
        if turn is None or turn is self._no_turn:
            return

        turn.record_audio_sent(sent_size, chunk.duration_ms)
        if sent_size <= 0 or self._playback_ack_transport is None:
            return

        if turn.bytes_since_last_mark >= self._playback_mark_bytes_interval or (
            turn.bytes_since_last_mark > 0
            and self._turn_manager.state != TurnManagerState.BOT_SPEAKING
            and self._outbound_queue.empty()
        ):
            turn.bytes_since_last_mark = 0
            await self._send_playback_mark(turn)

    async def _report_degraded_aec_reference_once(self) -> None:
        """Record that server-side AEC lacks a playback-timed reference.

        Transports without ``drain_aec_reference_frames`` can preserve the
        explicit AEC feature only by feeding audio at send time. That reference
        has gaps during silence and, for remote transports, precedes actual
        playout by an unknown buffer delay. Emit one durable event before the
        first such feed so bundle readers can distinguish this best-effort mode
        from playback-clocked AEC.
        """
        if self._aec_reference_degraded_reported:
            return
        self._aec_reference_degraded_reported = True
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

        task: asyncio.Task[None] = self._runtime_scope.create_task(
            self._AEC_DEGRADED_EMIT_TASK_NAME,
            _emit_degraded(),
        )
        task.add_done_callback(self._runtime_scope.log_task_exception)

    async def _maybe_record_aec_reference(
        self,
        chunk: AudioChunk,
        turn: TurnContext | None,
    ) -> None:
        """Journal one decimated AEC far-end reference frame, best-effort.

        Only invoked when capture is opted in and an artifact store is present.
        Decimates to roughly one journaled frame per second so the debugger
        keeps its three-track alignment without adding a per-frame artifact +
        journal write to the live audio loop.  A capture failure must never
        raise, never disable AEC, and never be attributed to the audio send.
        """
        index = self._aec_reference_frame_index
        self._aec_reference_frame_index += 1
        if index % _AEC_REFERENCE_CAPTURE_EVERY_N_FRAMES != 0:
            return
        try:
            await self._audio_stage.record_reference(
                chunk,
                self._run_ctx,
                turn or self._no_turn,
            )
        except Exception:
            logger.debug("Failed to record AEC reference frame", exc_info=True)

    async def _send_playback_mark(self, turn: TurnContext) -> None:
        if self._playback_ack_transport is None:
            return
        # on_playback_ack only ever clears the active turn's dict, never
        # the long-lived _no_turn singleton — marks recorded against it
        # would accumulate for the session's lifetime.
        if turn is self._no_turn:
            return

        self._playback_mark_seq += 1
        requested_mark_name = f"ec_playback_{self._playback_mark_seq}"
        turn.playback_mark_to_bytes[requested_mark_name] = turn.audio_bytes_sent
        try:
            mark_name = await self._playback_ack_transport.send_playback_mark(
                name=requested_mark_name
            )
            if mark_name != requested_mark_name:
                acked_bytes = turn.playback_mark_to_bytes.pop(requested_mark_name, None)
                if acked_bytes is not None:
                    turn.playback_mark_to_bytes[mark_name] = acked_bytes
        except Exception:
            turn.playback_mark_to_bytes.pop(requested_mark_name, None)
            logger.debug("Failed to send playback mark", exc_info=True)


def _transport_outcome(future: asyncio.Future[Any]) -> DTMFPlaybackOutcome:
    """Map a transport playback future to an outcome (failures = disconnected)."""
    if future.cancelled() or future.exception() is not None:
        return "disconnected"
    result = future.result()
    if result in ("played", "timeout", "disconnected", "estimated"):
        return result
    return "disconnected"


def _raise_if_dtmf_cancelled(should_continue: Callable[[], bool] | None) -> None:
    """Raise :class:`DTMFPlaybackCancelled` when the caller called the burst off."""
    if should_continue is not None and not should_continue():
        raise DTMFPlaybackCancelled("In-band DTMF burst cancelled before any tone was sent")


def _consume_dtmf_task_result(task: asyncio.Task[Any]) -> None:
    """Retrieve a DTMF burst failure whose caller was cancelled before it."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.debug("In-band DTMF burst failed: %s", type(exc).__name__)


__all__ = ["DTMF_BURST_END_CHUNK_ATTR", "DTMF_TONE_CHUNK_ATTR", "AudioRouter"]
