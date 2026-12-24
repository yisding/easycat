"""Keep the accepted and rejected chunk counts of a streamed reply correct."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

from easycat.events import STTEvent, STTEventType, TTSEventType
from tests.teaching._source_guards import assert_sources_match

ROOT = Path(__file__).resolve().parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "06-streaming-agent"
STREAMING_SCRIPTS = [
    CHAPTER / "main.py",
    ROOT / "docs" / "teaching" / "07-tools" / "main.py",
    ROOT / "docs" / "teaching" / "08-smart-turn" / "main.py",
]


class Journal:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    def append(self, **row) -> None:
        self.rows.append(row)


class ScriptedSTT:
    async def events(self):
        yield STTEvent(type=STTEventType.FINAL, text="hello")


class ScriptedTTS:
    def __init__(self, chunks_per_sentence: list[int]) -> None:
        self._chunks_per_sentence = iter(chunks_per_sentence)

    async def synthesize(self, _payload):
        for _ in range(next(self._chunks_per_sentence)):
            yield types.SimpleNamespace(type=TTSEventType.AUDIO, audio=object())


class ScriptedTransport:
    def __init__(self, decisions: list[bool]) -> None:
        self._decisions = iter(decisions)

    async def send_audio(self, _chunk) -> bool:
        return next(self._decisions)


@pytest.mark.parametrize(
    ("chunks_per_sentence", "decisions", "sentence_counts", "message"),
    [
        ([1, 1], [False, False], [(0, 1), (0, 1)], "transport rejected all 2 TTS chunks"),
        ([1, 1], [False, True], [(0, 1), (1, 0)], "first audio accepted"),
        ([0], [], [(0, 0)], "TTS produced no audio"),
    ],
    ids=("all-rejected", "mixed", "no-audio"),
)
async def test_sentence_counts_add_up_to_the_turn(
    chunks_per_sentence, decisions, sentence_counts, message, monkeypatch, capsys
) -> None:
    monkeypatch.setitem(sys.modules, "openai", types.SimpleNamespace(AsyncOpenAI=object))
    spec = importlib.util.spec_from_file_location("teaching_06_delivery", CHAPTER / "main.py")
    assert spec and spec.loader
    chapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(chapter)

    async def scripted_agent(_client, _text, queue, _journal) -> None:
        for number in range(len(chunks_per_sentence)):
            await queue.put(f"sentence {number + 1}")
        await queue.put(None)

    monkeypatch.setattr(chapter, "stream_sentences_to_tts", scripted_agent)
    journal = Journal()
    await chapter.run_turn(
        ScriptedTransport(decisions),
        ScriptedSTT(),
        None,
        ScriptedTTS(chunks_per_sentence),
        journal,
    )

    sentences = [row["data"] for row in journal.rows if row["name"] == "stage.tts.execute"]
    gap = next(row["data"] for row in journal.rows if row["name"] == "turn.gap")
    counts = [(row["accepted_chunks"], row["rejected_chunks"]) for row in sentences]
    assert counts == sentence_counts
    assert gap["tts_accepted_chunks"] == sum(accepted for accepted, _ in counts)
    assert gap["tts_rejected_chunks"] == sum(rejected for _, rejected in counts)
    assert (gap["total_gap_ms"] is not None) == any(decisions)
    assert message in capsys.readouterr().out


def test_streaming_chapter_copies_preserve_delivery_evidence() -> None:
    assert_sources_match(
        STREAMING_SCRIPTS,
        required=(
            '"accepted_chunks": sentence_accepted',
            '"rejected_chunks": sentence_rejected',
            '"tts_accepted_chunks": accepted_chunks',
            '"tts_rejected_chunks": rejected_chunks',
            "transport rejected all",
            "TTS produced no audio",
        ),
        label="Streaming TTS delivery evidence",
    )
