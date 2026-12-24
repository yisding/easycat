"""Chapter 10's reference signal comes from what was played, at the time it was played."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "10-cleaning-signal"


def _load(monkeypatch: pytest.MonkeyPatch, stem: str) -> types.ModuleType:
    monkeypatch.setitem(sys.modules, "openai", types.SimpleNamespace(AsyncOpenAI=object))
    module_name = f"teaching_10_cleaning_signal_{stem}"
    spec = importlib.util.spec_from_file_location(module_name, CHAPTER / f"{stem}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, module_name, module)
    spec.loader.exec_module(module)
    return module


class RecordingStage:
    def __init__(self, name: str, log: list[str]) -> None:
        self.name = name
        self.log = log

    def feed_reference(self, chunk: str) -> None:
        self.log.append(f"{self.name} told about {chunk}")

    async def process(self, chunk: str) -> str:
        self.log.append(f"{self.name} cleans {chunk}")
        return f"{chunk}>{self.name}"


async def test_played_audio_reaches_the_canceller_before_the_microphone_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chapter = _load(monkeypatch, "main")
    log: list[str] = []

    class Transport:
        played = iter((["bot-1", "bot-2"], [], ["bot-3"]))

        async def receive_audio(self):
            for chunk in ("mic-1", "mic-2", "mic-3"):
                yield chunk

        def drain_aec_reference_frames(self) -> list[str]:
            return next(self.played)

    cleaned = chapter.clean_audio_pipeline(
        Transport(), RecordingStage("aec", log), RecordingStage("nr", log)
    )

    assert [chunk async for chunk in cleaned] == [f"mic-{n}>aec>nr" for n in (1, 2, 3)]
    assert log == [
        "aec told about bot-1",
        "aec told about bot-2",
        "aec cleans mic-1",
        "nr cleans mic-1>aec",
        "aec cleans mic-2",
        "nr cleans mic-2>aec",
        "aec told about bot-3",
        "aec cleans mic-3",
        "nr cleans mic-3>aec",
    ]


async def _reference_after_sending(chapter, transport_type) -> tuple[list, list]:
    """Send one second of audio; return the reference before and after 20 ms played."""
    transport = transport_type(chapter.LocalTransportConfig(audio_format=chapter.PCM16_MONO_24K))
    transport._connected = True
    transport.drain_aec_reference_frames()  # the first microphone chunk arms capture
    second = chapter.AudioChunk(data=b"\x01\x00" * 24_000, format=chapter.PCM16_MONO_24K)
    assert await transport.send_audio(second)
    before = transport.drain_aec_reference_frames()
    transport._output_callback(np, np.zeros((480, 1), dtype="float32"), 480, None, None)
    return before, transport.drain_aec_reference_frames()


async def test_main_gets_a_reference_only_for_sound_that_was_played(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chapter = _load(monkeypatch, "main")
    before, after = await _reference_after_sending(chapter, chapter.LocalTransport)
    assert before == []
    assert [len(frame.data) for frame in after] == [960]


async def test_wrong_order_hands_over_audio_that_is_only_queued(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chapter = _load(monkeypatch, "main")
    wrong = _load(monkeypatch, "wrong_order")

    before, after = await _reference_after_sending(chapter, wrong.MODES["early-reference"])
    assert sum(len(frame.data) for frame in before) == 48_000  # a whole second too soon
    assert after == []

    before, after = await _reference_after_sending(chapter, wrong.MODES["no-reference"])
    assert before == after == []
