from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

from easycat.events import TTSEventType

ROOT = Path(__file__).resolve().parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "05-blocking-agent"


def _load_chapter(monkeypatch):
    monkeypatch.setitem(sys.modules, "openai", types.SimpleNamespace(AsyncOpenAI=object))
    spec = importlib.util.spec_from_file_location(
        "teaching_05_blocking_agent", CHAPTER / "main.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_turn_gap_ends_at_first_accepted_audio_not_full_enqueue(monkeypatch, capsys) -> None:
    chapter = _load_chapter(monkeypatch)
    clock = {"now": 1.0}
    rows: list[dict] = []

    class FakeJournal:
        def append(self, **row) -> None:
            rows.append(row)

    class FakeSTT:
        async def events(self):
            yield types.SimpleNamespace(type=chapter.STTEventType.FINAL, text="hello")

    class FakeTransport:
        async def send_audio(self, _chunk) -> bool:
            return True

    async def fake_agent(_client, _text: str) -> str:
        clock["now"] = 3.0
        return "reply"

    async def fake_speak(transport, _text: str, *, tts=None) -> tuple[int, int]:
        clock["now"] = 3.5
        await transport.send_audio("first chunk")
        clock["now"] = 4.0
        return 1, 0

    monkeypatch.setattr(chapter.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(chapter, "blocking_agent", fake_agent)
    monkeypatch.setattr(chapter, "speak", fake_speak)

    await chapter.run_turn(
        FakeTransport(), FakeSTT(), None, None, FakeJournal(), estimated_speech_end_t=0.25
    )

    gap = next(row["data"] for row in rows if row["name"] == "turn.gap")
    assert gap["tts_ms"] == 500.0
    assert gap["tts_enqueue_ms"] == 1_000.0
    assert gap["tts_accepted_chunks"] == 1
    assert gap["tts_rejected_chunks"] == 0
    assert gap["total_gap_ms"] == 2_500.0
    assert gap["estimated_speech_end_to_stt_final_ms"] == 750.0
    assert gap["estimated_speech_end_to_first_audio_ms"] == 3_250.0
    output = capsys.readouterr().out
    assert "STT final → first audio accepted" in output
    assert "voice-to-voice gap: 3250 ms — your last sound → first audio" in output
    waterfall = [line for line in output.splitlines() if "█" in line]
    assert [line.split()[-2] for line in waterfall] == ["750", "2000", "500"]
    assert "bot done speaking" not in output


async def test_first_audio_probe_normalizes_legacy_none(monkeypatch) -> None:
    chapter = _load_chapter(monkeypatch)
    clock = {"now": 3.5}

    class LegacyTransport:
        async def send_audio(self, _chunk) -> None:
            return None

    monkeypatch.setattr(chapter.time, "monotonic", lambda: clock["now"])
    probe = chapter.FirstAudioProbe(LegacyTransport())

    assert await probe.send_audio("chunk") is True
    assert probe.first_audio_at == 3.5


async def test_long_reply_survives_the_first_audio_probe(monkeypatch) -> None:
    chapter = _load_chapter(monkeypatch)

    class Speaker:
        """Holds ten chunks of one second. Two are played whenever the sender waits."""

        queued = 0

        def pending_playout_ms(self) -> float:
            pending = self.queued
            if pending >= 5:
                self.queued -= 2
            return pending * 1000

        async def send_audio(self, _chunk) -> bool:
            if self.queued >= 10:
                return False
            self.queued += 1
            return True

    class FastVoice:
        async def synthesize(self, _payload):
            for _ in range(30):
                yield types.SimpleNamespace(type=TTSEventType.AUDIO, audio="one second")

        async def stop(self):
            pass

        async def cancel(self):
            pass

    probe = chapter.FirstAudioProbe(Speaker())

    assert await chapter.speak(probe, "a long story", tts=FastVoice()) == (30, 0)


async def test_turn_gap_is_unavailable_when_transport_rejects_audio(monkeypatch, capsys) -> None:
    chapter = _load_chapter(monkeypatch)
    clock = {"now": 1.0}
    rows: list[dict] = []

    class FakeJournal:
        def append(self, **row) -> None:
            rows.append(row)

    class FakeSTT:
        async def events(self):
            yield types.SimpleNamespace(type=chapter.STTEventType.FINAL, text="hello")

    class FakeTransport:
        async def send_audio(self, _chunk) -> bool:
            return False

    async def fake_agent(_client, _text: str) -> str:
        clock["now"] = 3.0
        return "reply"

    async def fake_speak(transport, _text: str, *, tts=None) -> tuple[int, int]:
        clock["now"] = 3.5
        await transport.send_audio("rejected chunk")
        clock["now"] = 4.0
        return 0, 1

    monkeypatch.setattr(chapter.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(chapter, "blocking_agent", fake_agent)
    monkeypatch.setattr(chapter, "speak", fake_speak)

    await chapter.run_turn(FakeTransport(), FakeSTT(), None, None, FakeJournal())

    gap = next(row["data"] for row in rows if row["name"] == "turn.gap")
    assert gap["tts_ms"] is None
    assert gap["tts_enqueue_ms"] == 1_000.0
    assert gap["tts_accepted_chunks"] == 0
    assert gap["tts_rejected_chunks"] == 1
    assert gap["total_gap_ms"] is None
    assert gap["estimated_speech_end_to_first_audio_ms"] is None
    assert "turn gap unavailable — transport rejected all 1 TTS chunks" in capsys.readouterr().out
