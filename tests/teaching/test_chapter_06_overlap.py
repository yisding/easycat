"""Keep Chapter 6's overlap comparison exact and its failure handling honest."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import textwrap
import types
from pathlib import Path

import pytest

from easycat.events import STTEvent, STTEventType
from easycat.journal import InMemoryRingBuffer
from tests.teaching import _script_runner as script_runner

ROOT = Path(__file__).resolve().parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "06-streaming-agent"
PROBE = CHAPTER / "overlap_probe.py"


def _run(*args: str) -> str:
    return script_runner.run(
        [sys.executable, str(PROBE), *args],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def test_overlap_probe_shows_when_streaming_helps_and_when_it_does_not() -> None:
    rows = {row["reply"]: row for row in json.loads(_run())}

    # One sentence has nothing to overlap with: both ways wait for its last word.
    assert rows["one short sentence"]["saved_ms"] == 0
    assert rows["one long sentence"]["saved_ms"] == 0
    # Several sentences: the voice starts while the model is still writing.
    assert rows["five sentences"]["first_audio_whole_reply_ms"] == 1630
    assert rows["five sentences"]["first_audio_by_sentence_ms"] == 870
    assert rows["five sentences"]["silent_holes_ms"] == []
    # A one-word opener runs out before the next sentence has any audio.
    assert rows["tiny opener"]["saved_ms"] == 480
    assert rows["tiny opener"]["silent_holes_ms"] == [147]


def test_overlap_probe_draws_the_hole() -> None:
    drawing = _run("--draw")

    assert "you hear             111__2222" in drawing
    assert max(len(line) for line in drawing.splitlines()) <= 80


def test_chapter_shows_the_timelines_the_probe_draws() -> None:
    drawing = _run("--draw")
    readme = (CHAPTER / "README.md").read_text(encoding="utf-8")

    rainbow = drawing.split("five sentences: ")[1].split("tiny opener: ")[0].split("\n\n")
    sure = drawing.split("tiny opener: ")[1].split("one long sentence: ")[0].split("\n\n")
    for timeline in (rainbow[1], rainbow[2], sure[2]):
        assert textwrap.dedent(timeline).strip() in readme


async def test_failed_model_stream_ends_the_turn_and_the_drain(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "openai", types.SimpleNamespace(AsyncOpenAI=object))
    spec = importlib.util.spec_from_file_location("teaching_06_failure", CHAPTER / "main.py")
    assert spec and spec.loader
    chapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(chapter)

    class STT:
        async def events(self):
            yield STTEvent(type=STTEventType.FINAL, text="hello")

    class BrokenModel:
        def __init__(self) -> None:
            self.chat = types.SimpleNamespace(completions=self)

        async def create(self, **_request):
            raise ConnectionError("model unreachable")

    before = asyncio.all_tasks()
    with pytest.raises(ExceptionGroup) as caught:
        await asyncio.wait_for(
            chapter.run_turn(None, STT(), BrokenModel(), None, InMemoryRingBuffer(capacity=10)),
            timeout=2,
        )

    assert caught.group_contains(ConnectionError)
    assert asyncio.all_tasks() == before


async def test_turn_gap_reports_the_wait_since_the_last_sound(monkeypatch, capsys) -> None:
    monkeypatch.setitem(sys.modules, "openai", types.SimpleNamespace(AsyncOpenAI=object))
    spec = importlib.util.spec_from_file_location("teaching_06_v2v", CHAPTER / "main.py")
    assert spec and spec.loader
    chapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(chapter)
    monkeypatch.setattr(chapter, "time", types.SimpleNamespace(monotonic=lambda: 5.0))

    class STT:
        async def events(self):
            yield STTEvent(type=STTEventType.FINAL, text="hello")

    class TTS:
        async def synthesize(self, _payload):
            yield types.SimpleNamespace(type=chapter.TTSEventType.AUDIO, audio="chunk")

    class Transport:
        async def send_audio(self, _chunk) -> bool:
            return True

    async def agent(_client, _text, queue, _journal) -> None:
        await queue.put("sentence")
        await queue.put(None)

    monkeypatch.setattr(chapter, "stream_sentences_to_tts", agent)
    journal = InMemoryRingBuffer(capacity=10)
    await chapter.run_turn(Transport(), STT(), None, TTS(), journal, estimated_speech_end_t=3.5)

    gap = next(row.data for row in journal.read() if row.name == "turn.gap")
    assert gap["total_gap_ms"] == 0
    assert gap["estimated_speech_end_to_first_audio_ms"] == 1_500
    assert "voice-to-voice gap: 1500 ms" in capsys.readouterr().out
