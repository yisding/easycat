"""The audio input and output of a session, built without the session."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import NamedTuple

from easycat._internal.concurrency import RuntimeSupervisor
from easycat._internal.task_scope import RuntimeScope
from easycat.audio.format import PCM16_MONO_16K, AudioChunk
from easycat.audio.queue import BoundedAudioQueue
from easycat.cancel import CancelToken
from easycat.events import (
    EventBus,
)
from easycat.journal import InMemoryRingBuffer
from easycat.session._audio_input import AudioInput
from easycat.session._audio_output import AudioOutput
from easycat.session._echo_reference import EchoReference
from easycat.session._journal_sink import SessionJournalSink
from easycat.session._run_context import RunContext
from easycat.session._stages.audio import AudioStage
from easycat.session._stages.stt import STTStage
from easycat.session._stages.transport import TransportStage
from easycat.session._stages.vad import VADStage
from easycat.session._turn_context import TurnContext
from easycat.session.turn_manager import TurnManager, TurnTakingConfig
from tests.session._wiring_helpers import make_wiring


class _FakeTransport:
    def __init__(self, chunks: list[AudioChunk] | None = None) -> None:
        self.chunks = chunks or []
        self.sent: list[AudioChunk] = []

    async def connect(self) -> None:
        pass

    async def disconnect(self) -> None:
        pass

    async def receive_audio(self) -> AsyncIterator[AudioChunk]:
        for chunk in self.chunks:
            yield chunk

    async def send_audio(self, chunk: AudioChunk) -> bool:
        self.sent.append(chunk)
        return True

    async def clear_audio(self) -> None:
        pass


class _AckTransport(_FakeTransport):
    """Transport that supports playback marks."""

    def __init__(self, chunks: list[AudioChunk] | None = None) -> None:
        super().__init__(chunks=chunks)
        self.marks: list[str] = []

    async def send_playback_mark(self, name: str | None = None) -> str:
        mark_name = name or f"mark_{len(self.marks) + 1}"
        self.marks.append(mark_name)
        return mark_name


class _PassthroughNR:
    async def process(self, chunk: AudioChunk) -> AudioChunk:
        return chunk

    def configure(self, **kwargs) -> None:
        pass


class _PassthroughAEC:
    async def process(self, chunk: AudioChunk) -> AudioChunk:
        return chunk

    def feed_reference(self, chunk: AudioChunk) -> None:
        pass

    def configure(self, **kwargs) -> None:
        pass


class _RecordingVAD:
    def __init__(self) -> None:
        self.calls: list[AudioChunk] = []

    async def process(self, chunk: AudioChunk) -> AsyncIterator:
        self.calls.append(chunk)
        if False:
            yield None

    def configure(self, **kwargs) -> None:
        pass


class _RecordingSTT:
    def __init__(self) -> None:
        self.received: list[AudioChunk] = []

    async def start_stream(self) -> None:
        pass

    async def send_audio(self, chunk: AudioChunk) -> None:
        self.received.append(chunk)

    async def end_stream(self) -> None:
        pass

    async def events(self) -> AsyncIterator:
        if False:
            yield None


def _make_chunk(n_samples: int = 160, byte_value: int = 1) -> AudioChunk:
    return AudioChunk(data=bytes([byte_value]) * (n_samples * 2), format=PCM16_MONO_16K)


def _make_loud_chunk(n_samples: int = 160, amplitude: int = 6000) -> AudioChunk:
    sample = int(amplitude).to_bytes(2, "little", signed=True)
    return AudioChunk(data=sample * n_samples, format=PCM16_MONO_16K)


class AudioParts(NamedTuple):
    input: AudioInput
    output: AudioOutput
    echo: EchoReference


def make_audio(
    *,
    transport: _FakeTransport | None = None,
    is_stt_active: bool = False,
    auto_turn_from_stt_final: bool = False,
    enable_vad: bool = False,
    enable_aec: bool = False,
    enable_noise_reduction: bool = False,
    current_turn: TurnContext | None = None,
    outbound_queue: BoundedAudioQueue | None = None,
    turn_manager: TurnManager | None = None,
    stt: object | None = None,
    journal: InMemoryRingBuffer | None = None,
) -> tuple[AudioParts, dict]:
    """Build the parts without a session. ``state`` holds their collaborators."""
    transport = transport or _FakeTransport()
    bus = EventBus()
    emitted: list = []
    journal = journal if journal is not None else InMemoryRingBuffer(capacity=64)
    runtime_supervisor = RuntimeSupervisor(capacity=1)
    runtime_scope = RuntimeScope.create_root(
        name="session",
        root_id="test-audio-session",
        supervisor=runtime_supervisor,
        survivor_capacity=1,
    )

    async def _emit(event):
        emitted.append(event)
        await bus.emit(event)

    nr = _PassthroughNR()
    aec = _PassthroughAEC()
    vad = _RecordingVAD()
    stt = stt or _RecordingSTT()

    audio_stage = AudioStage(nr, echo_canceller=aec if enable_aec else None)
    vad_stage = VADStage(vad)
    stt_stage = STTStage(stt)
    transport_stage = TransportStage(transport)

    tm = turn_manager or TurnManager(bus, config=TurnTakingConfig())
    no_turn = TurnContext(turn_id="no-turn", cancel_token=CancelToken())
    journal_sink = SessionJournalSink(
        event_bus=bus,
        journal=journal,
        session_id="s",
        current_turn_id=lambda turn_id=None: turn_id,
    )
    run_ctx = RunContext(run_id="s", session_id="s", runtime_mode="chained_pipeline")
    queue = outbound_queue or BoundedAudioQueue(name="test_outbound")

    state: dict = {
        "running": True,
        "stt_active": is_stt_active,
        "current_turn": current_turn,
        "emitted": emitted,
        "transport": transport,
        "queue": queue,
        "stt": stt,
        "vad": vad,
        "audio_stage": audio_stage,
        "vad_stage": vad_stage,
        "stt_stage": stt_stage,
        "tm": tm,
        "bus": bus,
        "journal": journal,
        "runtime_scope": runtime_scope,
        "runtime_supervisor": runtime_supervisor,
    }

    wiring = make_wiring(
        enable_noise_reduction=lambda: enable_noise_reduction,
        enable_aec=lambda: enable_aec,
        enable_vad=lambda: enable_vad,
        auto_turn_from_stt_final=lambda: auto_turn_from_stt_final,
        emit=_emit,
        is_running=lambda: state["running"],
        input_ended=lambda: state.update(running=False),
        current_turn=lambda: state["current_turn"],
        is_stt_active=lambda: state["stt_active"],
    )
    echo = EchoReference(
        wiring=wiring,
        transport=transport,
        echo_canceller=aec,
        audio_stage=audio_stage,
        run_ctx=run_ctx,
        no_turn=no_turn,
        journal_sink=journal_sink,
        runtime_scope=runtime_scope,
    )
    audio_input = AudioInput(
        wiring=wiring,
        transport=transport,
        audio_stage=audio_stage,
        vad_stage=vad_stage,
        stt_stage=stt_stage,
        turn_manager=tm,
        echo=echo,
        journal_sink=journal_sink,
        runtime_scope=runtime_scope,
        run_ctx=run_ctx,
        no_turn=no_turn,
    )
    audio_output = AudioOutput(
        wiring=wiring,
        transport=transport,
        transport_stage=transport_stage,
        audio_input=audio_input,
        turn_manager=tm,
        event_bus=bus,
        echo=echo,
        journal_sink=journal_sink,
        runtime_scope=runtime_scope,
        run_ctx=run_ctx,
        no_turn=no_turn,
        outbound_queue=queue,
    )
    return AudioParts(audio_input, audio_output, echo), state
