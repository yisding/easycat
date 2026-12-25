"""End-to-end smoke test with stub providers.

Runs a full session lifecycle:
  start -> feed audio -> stub VAD triggers -> stub STT returns text ->
  stub agent returns text -> stub TTS returns audio -> audio out -> stop

Verifies:
  - All expected events fire in correct order
  - Session state transitions are correct
  - Provider-scoped events (STTEvent, TTSEvent) are consumed by Session
    and mapped to EasyCat-level events
"""

import asyncio
from collections.abc import AsyncIterator

import pytest

from easycat.audio.format import PCM16_MONO_16K, AudioChunk
from easycat.events import (
    Event,
    STTEvent,
    STTEventType,
    TTSEvent,
    TTSEventType,
    VADStartSpeaking,
    VADStopSpeaking,
)
from easycat.session._session import Session
from easycat.session._types import SessionParts
from easycat.session.turn_manager import TurnTakingConfig
from easycat.tts.input import TTSInput

_FAST_TURN = TurnTakingConfig(end_of_turn_silence_ms=1)

# ── Stub providers for smoke test ──────────────────────────────────


def _chunk(n: int = 320) -> AudioChunk:
    return AudioChunk(data=bytes(n), format=PCM16_MONO_16K)


class SmokeTransport:
    """Yields 3 audio chunks then stops."""

    def __init__(self) -> None:
        self.sent: list[AudioChunk] = []

    async def connect(self) -> None:
        pass

    async def disconnect(self) -> None:
        pass

    async def receive_audio(self) -> AsyncIterator[AudioChunk]:
        for _ in range(3):
            yield _chunk()

    async def send_audio(self, chunk: AudioChunk) -> None:
        self.sent.append(chunk)


class SmokeVAD:
    """Emits start on chunk 1, nothing on chunk 2, stop on chunk 3."""

    def __init__(self) -> None:
        self._n = 0

    async def process(self, chunk: AudioChunk) -> AsyncIterator[Event]:
        self._n += 1
        if self._n == 1:
            yield VADStartSpeaking()
        elif self._n == 3:
            yield VADStopSpeaking()

    def configure(self, **kwargs: object) -> None:
        pass


class SmokeSTT:
    """STT using provider-scoped STTEvent via events() iterator."""

    def __init__(self) -> None:
        self._queue: asyncio.Queue[STTEvent | None] = asyncio.Queue()

    async def start_stream(self) -> None:
        pass

    async def send_audio(self, chunk: AudioChunk) -> None:
        pass

    async def end_stream(self) -> None:
        await self._queue.put(STTEvent(type=STTEventType.FINAL, text="good morning"))
        await self._queue.put(None)

    async def events(self) -> AsyncIterator[STTEvent]:
        while True:
            event = await self._queue.get()
            if event is None:
                break
            yield event


class SmokeAgent:
    async def run(self, text: str) -> str:
        return f"Reply to: {text}"


class SmokeTTS:
    """TTS using provider-scoped TTSEvent."""

    async def synthesize(self, payload: TTSInput) -> AsyncIterator[TTSEvent]:
        yield TTSEvent(type=TTSEventType.AUDIO, audio=_chunk())
        yield TTSEvent(type=TTSEventType.AUDIO, audio=_chunk())

    async def stop(self) -> None:
        pass

    async def cancel(self) -> None:
        pass


class SmokeNoiseReducer:
    async def process(self, chunk: AudioChunk) -> AudioChunk:
        return chunk


def test_session_requires_an_explicit_config() -> None:
    """The constructor must not advertise a default that immediately fails validation."""
    with pytest.raises(TypeError, match="config"):
        Session()  # type: ignore[call-arg]


def test_session_from_providers_builds_raw_provider_session():
    """Advanced callers can wire provider instances without SessionParts."""
    transport = SmokeTransport()

    session = Session.from_providers(
        stt=SmokeSTT(),
        tts=SmokeTTS(),
        vad=SmokeVAD(),
        transport=transport,
        agent=SmokeAgent(),
        noise_reducer=SmokeNoiseReducer(),
        turn_taking=_FAST_TURN,
        session_id="raw-session",
    )

    assert session.session_id == "raw-session"
    assert session.transport is transport
    assert session._config.turn_taking is _FAST_TURN


def test_audio_session_requires_real_agent_when_pipeline_is_real():
    """Missing-agent validation survives the default NoopAgent bridge wrapper."""
    with pytest.raises(ValueError, match="agent"):
        Session(
            SessionParts(
                transport=SmokeTransport(),
                vad=SmokeVAD(),
                stt=SmokeSTT(),
                tts=SmokeTTS(),
            )
        )


# ── Smoke test ─────────────────────────────────────────────────────
