"""When no first sound can be timed, Chapter 5 says why instead of guessing."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

from easycat.events import STTEvent, STTEventType

ROOT = Path(__file__).resolve().parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "05-blocking-agent"


def _load_main(monkeypatch):
    monkeypatch.setitem(sys.modules, "openai", types.SimpleNamespace(AsyncOpenAI=object))
    spec = importlib.util.spec_from_file_location("teaching_ch05_outcomes", CHAPTER / "main.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ScriptedSTT:
    async def events(self):
        yield STTEvent(type=STTEventType.FINAL, text="hello")


class ScriptedTransport:
    def __init__(self, answers: list[bool]) -> None:
        self.answers = iter(answers)

    async def send_audio(self, _chunk) -> bool:
        return next(self.answers)


@pytest.mark.parametrize(
    ("answers", "accepted", "message"),
    [
        ([True, False], 1, "STT final → first audio accepted"),
        ([False, False], 0, "transport rejected all 2 TTS chunks"),
        ([], 0, "TTS produced no audio"),
    ],
)
async def test_missing_first_audio_names_its_cause(
    answers: list[bool], accepted: int, message: str, monkeypatch, capsys
) -> None:
    chapter = _load_main(monkeypatch)
    rows: list[dict] = []
    journal = types.SimpleNamespace(append=lambda **row: rows.append(row))

    async def scripted_agent(_client, _text: str) -> str:
        return "reply"

    async def scripted_speak(transport, _text: str, *, tts=None) -> tuple[int, int]:
        results = [await transport.send_audio(object()) for _ in answers]
        return results.count(True), results.count(False)

    monkeypatch.setattr(chapter, "blocking_agent", scripted_agent)
    monkeypatch.setattr(chapter, "speak", scripted_speak)
    await chapter.run_turn(ScriptedTransport(answers), ScriptedSTT(), None, None, journal)

    data = {row["name"]: row["data"] for row in rows}
    rejected = len(answers) - accepted
    assert message in capsys.readouterr().out
    assert (data["turn.gap"]["total_gap_ms"] is not None) == bool(accepted)
    assert data["turn.gap"]["tts_accepted_chunks"] == accepted
    assert data["turn.gap"]["tts_rejected_chunks"] == rejected
    assert data["stage.tts.execute"]["accepted_chunks"] == accepted
    assert data["stage.tts.execute"]["rejected_chunks"] == rejected
