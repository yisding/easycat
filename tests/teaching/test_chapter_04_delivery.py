"""One turn through Chapter 4's parrot, with scripted STT, TTS and transport."""

from __future__ import annotations

from pathlib import Path

from easycat.events import STTEvent, STTEventType
from easycat.journal import InMemoryRingBuffer
from tests.teaching._lessons import load_script

ROOT = Path(__file__).resolve().parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "04-vad-preroll"


class ScriptedTransport:
    def receive_audio(self):
        return object()


class OneTurnDetector:
    async def frames(self, _audio):
        yield "speech_started", None
        yield "frame", object()
        yield "speech_ended", 12.5


class TwoFinalsSTT:
    """One VAD turn, two FINAL segments, each with only its own words."""

    def __init__(self, log: list[str]) -> None:
        self.log = log

    async def start_stream(self) -> None:
        self.log.append("stt.start")

    async def send_audio(self, _chunk) -> None:
        self.log.append("stt.send")

    async def end_stream(self) -> None:
        self.log.append("stt.end")

    async def events(self):
        yield STTEvent(type=STTEventType.FINAL, text="hello from")
        yield STTEvent(type=STTEventType.FINAL, text=" vad ")

    async def close(self) -> None:
        self.log.append("stt.close")


async def test_parrot_joins_finals_and_says_them_once(monkeypatch) -> None:
    chapter = load_script(CHAPTER / "main.py")
    log: list[str] = []
    journal = InMemoryRingBuffer(capacity=10)

    async def scripted_speak(_transport, text: str) -> tuple[int, int]:
        log.append(f"tts.speak:{text}")
        return 2, 1

    monkeypatch.setattr(chapter, "speak", scripted_speak)
    await chapter.parrot(
        ScriptedTransport(), lambda: TwoFinalsSTT(log), OneTurnDetector(), journal, "ch04-test"
    )

    assert log == ["stt.start", "stt.send", "stt.end", "stt.close", "tts.speak:hello from vad"]
    records = journal.read()
    assert [record.name for record in records] == ["turn.started", "turn.ended", "parrot.delivery"]
    assert records[1].data["text"] == "hello from vad"
    delivery = {key: value for key, value in records[2].data.items() if key != "t_ms"}
    assert delivery == {
        "stage": "parrot",
        "committed_text": "hello from vad",
        "accepted_chunks": 2,
        "rejected_chunks": 1,
    }
