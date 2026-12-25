"""Constructs the parts of a session, and connects them to its events and turn manager.

:func:`build_components` reads from top to bottom in the order of construction. Who
handles which event is decided here too.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from easycat.audio.queue import BoundedAudioQueue, DropPolicy
from easycat.cancel import CancelToken
from easycat.events import (
    CallAnswered,
    CallEnded,
    PlaybackMarkAck,
    STTFinal,
    TransportAudioDelivered,
    TurnEnded,
    TurnStarted,
    VADStartSpeaking,
    VADStopSpeaking,
)
from easycat.journal.records import NO_TURN_ID
from easycat.providers import reports_call_answered
from easycat.session._application_turns import ApplicationTurns
from easycat.session._audio_input import AudioInput
from easycat.session._audio_output import AudioOutput
from easycat.session._echo_reference import EchoReference
from easycat.session._greeting import GreetingController
from easycat.session._journal_sink import SessionJournalSink
from easycat.session._preemptive import PreemptiveReply
from easycat.session._run_context import RunContext
from easycat.session._spoken_reply import SpokenReply
from easycat.session._stages.agent import AgentStage
from easycat.session._stages.audio import AudioStage
from easycat.session._stages.stt import STTStage
from easycat.session._stages.transport import TransportStage
from easycat.session._stages.tts import TTSStage
from easycat.session._stages.turn import TurnStage
from easycat.session._stages.vad import VADStage
from easycat.session._stt_committer import STTCommitter
from easycat.session._tts_scheduler import TTSScheduler
from easycat.session._turn_context import TurnContext
from easycat.session._turn_parts import TurnParts
from easycat.session._turn_runner import TurnRunner
from easycat.session._turn_start import TurnStart
from easycat.session._warmup import AudioResamplingWarmup, WarmupRunner
from easycat.session._wiring import _SessionTurnHandle, build_wiring

if TYPE_CHECKING:
    from easycat.session._session import Session
    from easycat.session._types import SessionParts

# Holds a long reply that TTS finished well ahead of playback: two minutes of
# 20 ms chunks. The transport itself is only sent a few seconds at a time.
_OUTBOUND_QUEUE_MAX_SIZE = 6000
_OUTBOUND_QUEUE_POLICY = DropPolicy.DROP_NEWEST
_OUTBOUND_QUEUE_NAME = "outbound_audio"


@dataclass(frozen=True)
class SessionComponents:
    """The assembled collaborator bundle handed back to ``Session.__init__``.

    Session unpacks these onto its private fields of the same names.
    """

    run_ctx: RunContext
    no_turn: TurnContext
    journal_sink: SessionJournalSink
    warmup: WarmupRunner
    outbound_queue: BoundedAudioQueue

    agent_stage: AgentStage

    echo_reference: EchoReference
    audio_input: AudioInput
    audio_output: AudioOutput
    stt_committer: STTCommitter
    tts_scheduler: TTSScheduler
    preemptive: PreemptiveReply
    spoken_reply: SpokenReply
    application_turns: ApplicationTurns
    turn_start: TurnStart
    turn_runner: TurnRunner

    greeting: GreetingController


def build_components(session: Session, cfg: SessionParts) -> SessionComponents:
    """Construct every Session collaborator and wire its subscriptions.

    Expects ``session`` to already have its primitive fields assigned
    (providers, flags, event bus, turn manager, caller-id state, journal
    handles, runtime scope, outbound-queue config, session actions, turn
    pointers).  Returns the assembled bundle; the caller unpacks it.
    """
    journal = session._journal
    event_bus = session.event_bus

    # ── Shared context + leaf objects ────────────────────────────
    run_ctx = RunContext(
        run_id=session.session_id,
        session_id=session.session_id,
        runtime_mode=cfg.runtime_mode,
        journal=journal,
        artifact_store=session._artifact_store,
        journal_detail=cfg.journal_detail,
        audio_capture_enabled=session._capture_consent.is_given,
        audio_capture_epoch=lambda: session._capture_consent.epoch,
    )
    no_turn = TurnContext(turn_id=NO_TURN_ID, cancel_token=CancelToken())

    journal_sink = SessionJournalSink(
        event_bus=event_bus,
        journal=journal,
        session_id=session.session_id,
        current_turn_id=session._journal_turn_id,
        redaction=cfg.journal_redaction,
        subscribe_event=session._subscribe_owned,
    )
    journal_sink.subscribe()
    session._turn_manager.bind_journal_hook(journal_sink.record_turn_state)
    warmup = WarmupRunner(
        enabled=cfg.warmup,
        journal_sink=journal_sink,
        components=(
            ("stt", session.stt),
            ("tts", session.tts),
            ("vad", session.vad),
            ("noise_reducer", session.noise_reducer),
            ("echo_canceller", session.echo_canceller),
            ("audio_resampling", AudioResamplingWarmup()),
            ("transport", session.transport),
            ("agent", session.agent),
            ("turn_detector", session._turn_manager.endpoint_detector),
        ),
        # A VAD that only notices barge-in is best effort: the call works without.
        optional=(
            {"vad": lambda error: session._audio_input.disable_barge_in_vad(error)}
            if session._auto_turn_from_stt_final
            else {}
        ),
    )

    # The TTS synthesizer fills it and AudioOutput empties it. When it is full, the end
    # of the reply is lost: without its beginning, the reply would jump ahead.
    outbound_queue = cfg.outbound_queue or BoundedAudioQueue(
        max_size=_OUTBOUND_QUEUE_MAX_SIZE,
        policy=_OUTBOUND_QUEUE_POLICY,
        name=_OUTBOUND_QUEUE_NAME,
        on_drop=journal_sink.record_queue_drop,
    )

    # ── Stages: one provider call plus its journal records ───────
    stt_stage = STTStage(session.stt)
    tts_stage = TTSStage(session.tts)
    vad_stage = VADStage(session.vad)
    audio_stage = AudioStage(
        session.noise_reducer,
        echo_canceller=session.echo_canceller if session._enable_aec else None,
    )
    transport_stage = TransportStage(session.transport)
    agent_stage = AgentStage(session.agent, mcp_servers=tuple(cfg.mcp_servers))

    # ── Typed late-binding wiring ────────────────────────────────
    wiring = build_wiring(session)

    tm_config = getattr(session._turn_manager, "_config", None)
    stt_segment_silence_ms = max(0, getattr(tm_config, "stt_segment_silence_ms", 0))

    # ── The audio, in and out ────────────────────────────────────
    echo_reference = EchoReference(
        wiring=wiring,
        transport=session.transport,
        echo_canceller=session.echo_canceller,
        audio_stage=audio_stage,
        run_ctx=run_ctx,
        no_turn=no_turn,
        journal_sink=journal_sink,
        runtime_scope=session._runtime_scope,
        capture=cfg.capture_aec_reference,
    )
    audio_input = AudioInput(
        wiring=wiring,
        transport=session.transport,
        audio_stage=audio_stage,
        vad_stage=vad_stage,
        stt_stage=stt_stage,
        turn_manager=session._turn_manager,
        echo=echo_reference,
        journal_sink=journal_sink,
        runtime_scope=session._runtime_scope,
        run_ctx=run_ctx,
        no_turn=no_turn,
    )
    audio_output = AudioOutput(
        wiring=wiring,
        transport=session.transport,
        transport_stage=transport_stage,
        audio_input=audio_input,
        turn_manager=session._turn_manager,
        event_bus=event_bus,
        echo=echo_reference,
        journal_sink=journal_sink,
        runtime_scope=session._runtime_scope,
        run_ctx=run_ctx,
        no_turn=no_turn,
        outbound_queue=outbound_queue,
    )
    session._subscribe_owned(PlaybackMarkAck, audio_output.on_playback_ack)
    session._subscribe_owned(CallAnswered, audio_input.on_call_boundary)
    session._subscribe_owned(CallEnded, audio_input.on_call_boundary)
    session._subscribe_owned(TransportAudioDelivered, audio_output.on_audio_delivered)

    # ── STTCommitter ─────────────────────────────────────────────
    stt_committer = STTCommitter(
        wiring=wiring,
        journal_sink=journal_sink,
        runtime_scope=session._runtime_scope,
        timeout_config=session._timeout_config,
        segment_silence_ms=stt_segment_silence_ms,
        no_turn=no_turn,
        turn_manager=session._turn_manager,
        on_speech_detection_reset=audio_input.reset_speech_detection,
    )
    session._subscribe_owned(VADStopSpeaking, stt_committer.schedule)
    session._subscribe_owned(VADStartSpeaking, lambda _event: stt_committer.cancel_scheduled())

    # ── TTSScheduler ─────────────────────────────────────────────
    tts_scheduler = TTSScheduler(
        wiring=wiring,
        tts_stage=tts_stage,
        turn_manager=session._turn_manager,
        event_bus=event_bus,
        journal_sink=journal_sink,
        run_ctx=run_ctx,
        no_turn=no_turn,
        audio_input=audio_input,
        audio_output=audio_output,
        outbound_queue=outbound_queue,
        timeout_config=session._timeout_config,
        audio_gate=cfg.audio_gate,
        output_processors=list(cfg.output_processors),
        strip_markdown_enabled=cfg.strip_markdown,
    )

    session._turn_manager.set_cancel_callback(session._cancellation.begin_barge_in)

    # ── The turn itself ──────────────────────────────────────────
    parts = TurnParts(
        wiring=wiring,
        config=cfg,
        session_id=session.session_id,
        turn=_SessionTurnHandle(session),
        turn_manager=session._turn_manager,
        stt=stt_committer,
        stt_stage=stt_stage,
        agent_stage=agent_stage,
        tts=tts_scheduler,
        audio_input=audio_input,
        event_bus=event_bus,
        run_ctx=run_ctx,
        runtime_scope=session._runtime_scope,
        timeout_config=session._timeout_config,
        journal_sink=journal_sink,
        journal_enabled=journal is not None,
    )
    preemptive = PreemptiveReply(parts)
    spoken_reply = SpokenReply(parts)
    application_turns = ApplicationTurns(parts, spoken_reply=spoken_reply)
    turn_start = TurnStart(parts, preemptive=preemptive, application_turns=application_turns)
    turn_runner = TurnRunner(
        parts,
        preemptive=preemptive,
        spoken_reply=spoken_reply,
        application_turns=application_turns,
    )
    session._turn_manager.bind_turn_publication(turn_start.on_turn_publication)
    session._subscribe_owned_reserved(TurnStarted, turn_start.on_turn_started)
    session._subscribe_owned(STTFinal, preemptive.on_stt_final)
    session._subscribe_owned(TurnEnded, turn_runner.schedule_turn_ended)

    # Journal every smart-turn decision.
    if session._turn_manager.endpoint_detector is not None:
        turn_stage = TurnStage(session._turn_manager.endpoint_detector)
        session._turn_manager.bind_endpoint_detection(
            lambda window: turn_stage.execute(window, run_ctx, session._turn or no_turn)
        )

    # ── Greeting collaborator ────────────────────────────────────
    greeting = GreetingController(
        greeting=cfg.greeting,
        greet_on_start=cfg.greet_on_start,
        wait_for_listener=getattr(cfg.transport, "wait_for_client", None),
        transport_reports_answer=reports_call_answered(cfg.transport),
        synthesize=lambda text: session.synthesize_bypass(text),
        await_playout=lambda: audio_output.await_playout(None, still_wanted=lambda: True),
        runtime_scope=session._runtime_scope,
        journal_sink=journal_sink,
        subscribe=session._subscribe_owned,
    )
    session._subscribe_owned(
        VADStartSpeaking if session._auto_turn_from_stt_final else TurnStarted,
        session._cancellation.cut_off_greeting,
    )

    return SessionComponents(
        run_ctx=run_ctx,
        no_turn=no_turn,
        journal_sink=journal_sink,
        warmup=warmup,
        outbound_queue=outbound_queue,
        agent_stage=agent_stage,
        echo_reference=echo_reference,
        audio_input=audio_input,
        audio_output=audio_output,
        stt_committer=stt_committer,
        tts_scheduler=tts_scheduler,
        preemptive=preemptive,
        spoken_reply=spoken_reply,
        application_turns=application_turns,
        turn_start=turn_start,
        turn_runner=turn_runner,
        greeting=greeting,
    )


__all__ = ["SessionComponents", "build_components"]
