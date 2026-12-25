"""``transcribe_file`` and ``speak``."""

from __future__ import annotations

import wave
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from easycat import recipes
from easycat.audio.format import PCM16_MONO_24K, AudioChunk
from easycat.events import STTEvent, STTEventType, TTSEvent, TTSEventType
from easycat.recipes import speak, transcribe_file
from easycat.tts.input import TTSInput


class _FakeSTT:
    def __init__(self) -> None:
        self.closed = self.ended = False
        self.chunks: list[AudioChunk] = []

    async def start_stream(self) -> None:
        pass

    async def send_audio(self, chunk: AudioChunk) -> None:
        self.chunks.append(chunk)

    async def commit_segment(self) -> bool:
        return True

    async def end_stream(self) -> None:
        self.ended = True

    async def events(self) -> AsyncIterator[STTEvent]:
        yield STTEvent(type=STTEventType.FINAL, text="hello")

    async def close(self) -> None:
        self.closed = True


class _FakeTTS:
    def __init__(self) -> None:
        self.closed = False

    async def synthesize(self, _input: TTSInput) -> AsyncIterator[TTSEvent]:
        yield TTSEvent(
            type=TTSEventType.AUDIO, audio=AudioChunk(data=b"\x00\x00", format=PCM16_MONO_24K)
        )

    async def stop(self) -> None:
        pass

    async def cancel(self) -> None:
        pass

    async def close(self) -> None:
        self.closed = True


class _FakeTransport:
    """Answers each piece of audio with *result*, or raises it."""

    def __init__(self, result: object) -> None:
        self.result = result

    async def send_audio(self, _audio: AudioChunk) -> object:
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


@pytest.fixture
def stt(monkeypatch: pytest.MonkeyPatch) -> _FakeSTT:
    """The provider that ``transcribe_file`` builds."""
    fake = _FakeSTT()
    monkeypatch.setattr(recipes, "create_stt", lambda spec: fake if spec == "openai" else spec)
    return fake


@pytest.fixture
def tts(monkeypatch: pytest.MonkeyPatch) -> _FakeTTS:
    """The provider that ``speak`` builds."""
    fake = _FakeTTS()
    monkeypatch.setattr(recipes, "create_tts", lambda spec: fake if spec == "openai" else spec)
    return fake


def _wav(folder: Path, *, sample_width: int = 2) -> Path:
    path = folder / "audio.wav"
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(sample_width)
        wav.setframerate(16_000)
        wav.writeframes(b"\x00" * (4800 * sample_width))
    return path


async def test_a_file_is_transcribed_and_the_provider_closed(
    stt: _FakeSTT, tmp_path: Path
) -> None:
    assert await transcribe_file(_wav(tmp_path)) == "hello"

    assert [chunk.duration_ms for chunk in stt.chunks] == [100, 100, 100]
    assert stt.ended
    assert stt.closed


async def test_a_file_that_is_not_16_bit_is_refused(stt: _FakeSTT, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="16-bit PCM"):
        await transcribe_file(_wav(tmp_path, sample_width=1))

    assert stt.closed


@pytest.mark.parametrize(
    ("result", "counts"),
    # A transport that returns nothing took the audio.
    [(True, (1, 0)), (None, (1, 0)), (False, (0, 1))],
)
async def test_speak_counts_what_the_transport_took(
    result: bool | None, counts: tuple[int, int], tts: _FakeTTS
) -> None:
    assert await speak(_FakeTransport(result), "hello") == counts
    assert tts.closed


async def test_speak_closes_the_provider_when_the_transport_fails(tts: _FakeTTS) -> None:
    with pytest.raises(RuntimeError, match="boom"):
        await speak(_FakeTransport(RuntimeError("boom")), "hello")

    assert tts.closed


async def test_a_provider_of_the_caller_stays_open(tmp_path: Path) -> None:
    stt, tts = _FakeSTT(), _FakeTTS()

    assert await transcribe_file(_wav(tmp_path), stt=stt) == "hello"
    assert await speak(_FakeTransport(True), "hello", tts=tts) == (1, 0)

    assert stt.ended
    assert not stt.closed
    assert not tts.closed
