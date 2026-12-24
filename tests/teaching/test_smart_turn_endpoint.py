from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "08-smart-turn"


def _load_chapter(monkeypatch):
    monkeypatch.setitem(sys.modules, "openai", types.SimpleNamespace(AsyncOpenAI=object))
    spec = importlib.util.spec_from_file_location("teaching_08_smart_turn", CHAPTER / "main.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeJournal:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    def append(self, **row) -> None:
        self.rows.append(row)


async def _audio(*chunks):
    for chunk in chunks:
        yield chunk


async def test_vad_baseline_reports_configured_endpoint_wait(monkeypatch) -> None:
    chapter = _load_chapter(monkeypatch)
    clock = {"now": 0.0}
    journal = FakeJournal()

    class FakeVAD:
        def __init__(self) -> None:
            self.calls = 0

        async def process(self, _chunk):
            self.calls += 1
            if self.calls == 1:
                yield chapter.VADStartSpeaking()
            else:
                clock["now"] = 1.8
                yield chapter.VADStopSpeaking()

    monkeypatch.setattr(chapter.time, "monotonic", lambda: clock["now"])
    detector = chapter.MiniTurnDetector(FakeVAD(), silence_wait_ms=800, journal=journal)

    events = [event async for event in detector.frames(_audio("speech", "silence"))]

    assert events[-1][0] == "speech_ended"
    assert events[-1][1] == pytest.approx(1.0)
    endpoint = next(row["data"] for row in journal.rows if row["name"] == "turn.endpoint_commit")
    assert endpoint["mode"] == "vad"
    assert endpoint["reason"] == "vad_timeout"
    assert endpoint["classification_inference_ms"] is None
    assert endpoint["pending_wait_ms"] == 0.0
    assert endpoint["endpoint_wait_ms"] == pytest.approx(800.0)


async def test_smart_turn_endpoint_wait_includes_classifier_time(monkeypatch) -> None:
    chapter = _load_chapter(monkeypatch)
    clock = {"now": 0.0}
    journal = FakeJournal()

    class FakeVAD:
        def __init__(self) -> None:
            self.calls = 0

        async def process(self, _chunk):
            self.calls += 1
            if self.calls == 1:
                yield chapter.VADStartSpeaking()
            else:
                clock["now"] = 1.2
                yield chapter.VADStopSpeaking()

    class FakeSmartTurn:
        async def detect(self, _audio):
            clock["now"] = 1.24
            return types.SimpleNamespace(probability=0.9, prediction="complete")

    monkeypatch.setattr(chapter.time, "monotonic", lambda: clock["now"])
    detector = chapter.MiniTurnDetector(
        FakeVAD(),
        smart_turn=FakeSmartTurn(),
        silence_wait_ms=200,
        journal=journal,
    )

    events = [event async for event in detector.frames(_audio("speech", "silence"))]

    assert events[-1][1] == pytest.approx(1.0)
    endpoint = next(row["data"] for row in journal.rows if row["name"] == "turn.endpoint_commit")
    assert endpoint["mode"] == "smart"
    assert endpoint["reason"] == "smart_turn"
    assert endpoint["classification_inference_ms"] == pytest.approx(40.0)
    assert endpoint["pending_wait_ms"] == 0.0
    assert endpoint["endpoint_wait_ms"] == pytest.approx(240.0)


async def test_smart_turn_chapter_uses_runtime_strict_threshold(monkeypatch) -> None:
    chapter = _load_chapter(monkeypatch)
    journal = FakeJournal()

    class FakeSmartTurn:
        async def detect(self, _audio):
            return types.SimpleNamespace(probability=0.5, prediction="complete")

    detector = chapter.MiniTurnDetector(
        object(),
        smart_turn=FakeSmartTurn(),
        threshold=0.5,
        journal=journal,
    )
    detector._turn_audio.append("frame")

    assert await detector._classify() is False
    classified = next(row["data"] for row in journal.rows if row["name"] == "smart_turn.classify")
    assert classified["confirmed"] is False


async def test_turn_gap_keeps_post_stt_and_endpoint_intervals_separate(
    monkeypatch, capsys
) -> None:
    chapter = _load_chapter(monkeypatch)
    clock = {"now": 1.0}
    journal = FakeJournal()

    class FakeSTT:
        async def events(self):
            clock["now"] = 1.4
            yield types.SimpleNamespace(type=chapter.STTEventType.FINAL, text="hello")

    async def fake_agent(_client, _text: str, _queue, _journal) -> None:
        return None

    async def fake_drain(_tts, _transport, _queue, _journal) -> tuple[float, int, int]:
        clock["now"] = 2.5
        return 2.0, 1, 0

    monkeypatch.setattr(chapter.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(chapter, "stream_sentences_to_tts", fake_agent)
    monkeypatch.setattr(chapter, "drain_sentences_to_speaker", fake_drain)

    await chapter.run_turn(None, FakeSTT(), None, None, journal, 1.0)

    gap = next(row["data"] for row in journal.rows if row["name"] == "turn.gap")
    assert gap["total_gap_ms"] == pytest.approx(600.0)
    assert gap["tts_accepted_chunks"] == 1
    assert gap["tts_rejected_chunks"] == 0
    assert gap["estimated_speech_end_to_stt_final_ms"] == pytest.approx(400.0)
    assert gap["estimated_speech_end_to_first_audio_ms"] == pytest.approx(1_000.0)
    assert gap["reply_enqueue_gap_ms"] == pytest.approx(1_100.0)
    assert "voice-to-voice gap: 1000 ms" in capsys.readouterr().out


async def test_turn_gap_keeps_nullable_audio_intervals_when_no_audio_is_accepted(
    monkeypatch, capsys
) -> None:
    chapter = _load_chapter(monkeypatch)
    clock = {"now": 1.0}
    journal = FakeJournal()

    class FakeSTT:
        async def events(self):
            clock["now"] = 1.4
            yield types.SimpleNamespace(type=chapter.STTEventType.FINAL, text="hello")

    async def fake_agent(_client, _text: str, _queue, _journal) -> None:
        return None

    async def fake_drain(_tts, _transport, _queue, _journal) -> tuple[None, int, int]:
        clock["now"] = 2.5
        return None, 0, 0

    monkeypatch.setattr(chapter.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(chapter, "stream_sentences_to_tts", fake_agent)
    monkeypatch.setattr(chapter, "drain_sentences_to_speaker", fake_drain)

    await chapter.run_turn(None, FakeSTT(), None, None, journal, 1.0)

    gap = next(row["data"] for row in journal.rows if row["name"] == "turn.gap")
    assert gap["total_gap_ms"] is None
    assert gap["estimated_speech_end_to_first_audio_ms"] is None
    assert gap["estimated_speech_end_to_stt_final_ms"] == pytest.approx(400.0)
    assert gap["reply_enqueue_gap_ms"] == pytest.approx(1_100.0)
    assert gap["tts_accepted_chunks"] == 0
    assert gap["tts_rejected_chunks"] == 0
    assert "turn gap unavailable — TTS produced no audio" in capsys.readouterr().out


async def test_speech_during_pending_continues_the_same_turn(monkeypatch) -> None:
    """A "not done" verdict followed by more speech must not open a second turn."""
    chapter = _load_chapter(monkeypatch)
    clock = {"now": 0.0}
    script = iter(
        [chapter.VADStartSpeaking, chapter.VADStopSpeaking, chapter.VADStartSpeaking]
        + [chapter.VADStopSpeaking]
    )
    heard_by_model: list[list[str]] = []

    class FakeVAD:
        async def process(self, _chunk):
            clock["now"] += 0.3
            yield next(script)()

    class FakeSmartTurn:
        async def detect(self, audio):
            heard_by_model.append(list(audio))
            probability = 0.1 if len(heard_by_model) == 1 else 0.9
            return types.SimpleNamespace(probability=probability, prediction="scripted")

    monkeypatch.setattr(chapter.time, "monotonic", lambda: clock["now"])
    detector = chapter.MiniTurnDetector(
        FakeVAD(), silence_wait_ms=200, smart_turn=FakeSmartTurn(), journal=FakeJournal()
    )

    tags = [tag async for tag, _ in detector.frames(_audio("a", "b", "c", "d"))]

    assert tags.count("speech_started") == 1
    assert tags.count("speech_ended") == 1
    # The second question is about the whole turn, not only what followed the pause.
    assert heard_by_model == [["a"], ["a", "b", "c"]]


async def test_model_is_warmed_up_before_it_is_used(monkeypatch) -> None:
    chapter = _load_chapter(monkeypatch)
    calls: list[str] = []

    class FakeSmartTurn:
        async def warmup(self) -> None:
            calls.append("warmup")

    model = FakeSmartTurn()
    monkeypatch.setattr(chapter, "create_smart_turn", lambda _config: model)

    assert await chapter.load_smart_turn() is model
    assert calls == ["warmup"]
