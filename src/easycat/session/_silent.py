"""Stand-ins for the parts a session does not have.

A text session has no transport, VAD, STT or TTS, and a session built by hand
may leave any of them out. These fill the gap: they accept every call, produce
nothing, and mark themselves as passthrough so the pipeline skips their work.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

from easycat.audio.format import AudioChunk
from easycat.events import Event, STTEvent, TTSEvent
from easycat.tts.input import TTSInput, coerce_tts_input

_NOOP_VERSION = {
    "provider": "noop",
    "model": "unknown",
    "api_version": "unknown",
    "sdk_version": "unknown",
}


class NoopSTT:
    """STT provider that does nothing — used as default."""

    is_passthrough_provider = True

    async def start_stream(self) -> None:
        pass

    async def send_audio(self, chunk: AudioChunk) -> None:
        pass

    async def commit_segment(self) -> bool:
        return False

    async def end_stream(self) -> None:
        pass

    async def events(self) -> AsyncIterator[STTEvent]:
        return
        yield  # make this an async generator

    def version_info(self) -> dict[str, str]:
        return {**_NOOP_VERSION, "provider": "noop-stt"}


class NoopTTS:
    """TTS provider that does nothing — used as default."""

    is_passthrough_provider = True

    async def synthesize(self, payload: TTSInput | str) -> AsyncIterator[TTSEvent]:
        _ = coerce_tts_input(payload)
        return
        yield  # make this an async generator

    async def stop(self) -> None:
        pass

    async def cancel(self) -> None:
        pass

    def version_info(self) -> dict[str, str]:
        return {**_NOOP_VERSION, "provider": "noop-tts"}


class NoopVAD:
    """VAD provider that does nothing — used as default."""

    is_passthrough_provider = True

    async def process(self, chunk: AudioChunk) -> AsyncIterator[Event]:
        return
        yield  # make this an async generator

    def configure(
        self,
        *,
        min_speech_duration_ms: int = 250,
        min_silence_duration_ms: int = 150,
        sensitivity: float = 0.5,
    ) -> None:
        pass

    def version_info(self) -> dict[str, str]:
        return {**_NOOP_VERSION, "provider": "noop-vad"}


class NoopTransport:
    """Transport that produces no audio — used as default."""

    transport_kind = "noop"
    is_passthrough_provider = True

    async def connect(self) -> None:
        pass

    async def disconnect(self) -> None:
        pass

    async def receive_audio(self) -> AsyncIterator[AudioChunk]:
        return
        yield  # make this an async generator

    async def send_audio(self, chunk: AudioChunk) -> bool:
        return True

    async def clear_audio(self) -> None:
        pass

    def version_info(self) -> dict[str, str]:
        return {**_NOOP_VERSION, "provider": "noop-transport"}


class NoopAgent:
    """Agent that echoes input text — used as default for pipeline testing."""

    is_passthrough_provider = True

    async def run(self, text: str) -> str:
        return text
