"""Keep Chapter 3 aligned with transport acceptance semantics."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

from easycat.audio.format import PCM16_MONO_24K, AudioChunk
from easycat.events import TTSEvent, TTSEventType
from easycat.journal import InMemoryRingBuffer
from easycat.recipes import speak
from easycat.tts.input import TTSInput

ROOT = Path(__file__).resolve().parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "03-parrot-naive"


def _load_main():
    path = CHAPTER / "main.py"
    spec = importlib.util.spec_from_file_location("teaching_ch03_delivery", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class ThreeChunkTTS:
    async def synthesize(self, _input: TTSInput):
        for _ in range(3):
            yield TTSEvent(
                type=TTSEventType.AUDIO,
                audio=AudioChunk(data=b"\x00\x00" * 480, format=PCM16_MONO_24K),
            )

    async def stop(self) -> None:
        pass

    async def cancel(self) -> None:
        pass


class PickyTransport:
    """Accepts the first and third chunk, rejects the second."""

    def __init__(self) -> None:
        self._answers = iter((True, False, True))

    async def send_audio(self, _chunk: AudioChunk) -> bool:
        return next(self._answers)


async def test_speak_counts_accepted_and_rejected_chunks() -> None:
    assert await speak(PickyTransport(), "hello", tts=ThreeChunkTTS()) == (2, 1)


def test_parrot_delivery_record_preserves_rejections(capsys) -> None:
    chapter = _load_main()
    journal = InMemoryRingBuffer(capacity=10)

    chapter.record_delivery(
        journal,
        text="hello",
        accepted_chunks=2,
        rejected_chunks=1,
        offset_ms=750.0,
    )

    record = journal.read()[0]
    assert record.name == "parrot.delivery"
    assert record.data == {
        "stage": "parrot",
        "committed_text": "hello",
        "accepted_chunks": 2,
        "rejected_chunks": 1,
        "offset_ms": 750.0,
    }
    assert "transport rejected 1/3 audio chunks" in capsys.readouterr().out
