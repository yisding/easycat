"""Keep the first manual STT chapters aligned with provider ownership."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path

import pytest

from easycat.runtime import InMemoryRingBuffer
from tests.teaching._source_guards import assert_sources_match

ROOT = Path(__file__).resolve().parents[2]
TEACHING = ROOT / "docs" / "teaching"
CHAPTER_4 = TEACHING / "04-vad-preroll"
CHAPTER_6 = TEACHING / "06-streaming-agent"


class _FakeSTT:
    def __init__(self) -> None:
        self.started = self.ended = self.closed = 0

    async def start_stream(self) -> None:
        self.started += 1

    async def send_audio(self, _chunk) -> None:
        pass

    async def end_stream(self) -> None:
        self.ended += 1

    async def events(self):
        if False:
            yield None

    async def close(self) -> None:
        self.closed += 1


class _FakeTransport:
    async def receive_audio(self):
        if False:
            yield None


class _FakeDetector:
    def __init__(self, *, cancelled: bool) -> None:
        self.cancelled = cancelled

    async def frames(self, _audio):
        yield "speech_started", None
        yield "frame", object()
        if self.cancelled:
            raise asyncio.CancelledError
        yield "speech_ended", None


@pytest.mark.parametrize("cancelled", [False, True])
async def test_chapter_4_closes_stt_on_normal_and_cancelled_turns(cancelled: bool) -> None:
    spec = importlib.util.spec_from_file_location(
        "teaching_04_vad_preroll_cleanup", CHAPTER_4 / "main.py"
    )
    assert spec is not None and spec.loader is not None
    chapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(chapter)
    stt = _FakeSTT()

    operation = chapter.parrot(
        _FakeTransport(),
        lambda: stt,
        _FakeDetector(cancelled=cancelled),
        InMemoryRingBuffer(capacity=10),
        "cleanup-test",
    )
    if cancelled:
        with pytest.raises(asyncio.CancelledError):
            await operation
    else:
        await operation

    assert (stt.started, stt.ended, stt.closed) == (1, 1, 1)


def test_chapters_2_through_6_close_manually_created_stt() -> None:
    assert_sources_match(
        (
            TEACHING / "02-transcribe" / "streaming.py",
            TEACHING / "03-parrot-naive" / "main.py",
        ),
        required=(
            "from easycat.runtime.capabilities import close_if_supported",
            "resources.push_async_callback(close_if_supported, stt)",
        ),
        label="Scoped STT cleanup copies",
    )
    assert_sources_match(
        (
            TEACHING / "04-vad-preroll" / "main.py",
            TEACHING / "05-blocking-agent" / "main.py",
            CHAPTER_6 / "main.py",
        ),
        required=(
            "from easycat.runtime.capabilities import close_if_supported",
            "await close_if_supported(",
        ),
        label="Direct STT cleanup copies",
    )


def _load_chapter_6(monkeypatch):
    monkeypatch.setitem(sys.modules, "openai", types.SimpleNamespace(AsyncOpenAI=object))
    spec = importlib.util.spec_from_file_location(
        "teaching_06_streaming_agent_cleanup", CHAPTER_6 / "main.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_chapter_6_closes_stt_on_normal_and_cancelled_turns(
    monkeypatch, cancelled: bool
) -> None:
    chapter = _load_chapter_6(monkeypatch)
    stt = _FakeSTT()

    async def fake_run_turn(*_args, estimated_speech_end_t: float) -> None:
        pass

    monkeypatch.setattr(chapter, "run_turn", fake_run_turn)
    operation = chapter.collect_turns(
        _FakeTransport(), _FakeDetector(cancelled=cancelled), lambda: stt, None, None, None
    )

    if cancelled:
        with pytest.raises(asyncio.CancelledError):
            await operation
    else:
        await operation

    assert (stt.started, stt.ended, stt.closed) == (1, 1, 1)
