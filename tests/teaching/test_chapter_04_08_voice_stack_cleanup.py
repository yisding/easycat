"""Keep the early manual voice stacks closing what they open."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from tests.teaching._lessons import load_script
from tests.teaching._source_guards import assert_sources_match

ROOT = Path(__file__).parents[2]
TEACHING = ROOT / "docs" / "teaching"
CHAPTER_6 = TEACHING / "06-streaming-agent"
TURN_SCRIPTS = [
    CHAPTER_6 / "main.py",
    TEACHING / "07-tools" / "main.py",
    TEACHING / "08-smart-turn" / "main.py",
]


class FakeTransport:
    def receive_audio(self):
        return object()


class FakeDetector:
    def __init__(self, *, pause_after_start: bool) -> None:
        self.pause_after_start = pause_after_start

    async def frames(self, _audio):
        yield "speech_started", None
        if self.pause_after_start:
            await asyncio.Event().wait()
        yield "speech_ended", None


class FakeSTT:
    def __init__(self) -> None:
        self.events: list[str] = []
        self.started = asyncio.Event()

    async def start_stream(self) -> None:
        self.events.append("start")
        self.started.set()

    async def end_stream(self) -> None:
        self.events.append("end")

    async def close(self) -> None:
        self.events.append("close")


def test_chapters_4_through_8_close_long_lived_resources() -> None:
    scripts = [
        TEACHING / "04-vad-preroll" / "main.py",
        TEACHING / "05-blocking-agent" / "main.py",
        TEACHING / "06-streaming-agent" / "main.py",
        TEACHING / "07-tools" / "main.py",
        TEACHING / "08-smart-turn" / "main.py",
    ]
    assert_sources_match(
        scripts,
        required=(
            "from contextlib import AsyncExitStack",
            "resources.push_async_callback(transport.disconnect)",
            "resources.push_async_callback(close_if_supported, vad)",
        ),
        label="Long-lived resource cleanup copies",
    )
    assert_sources_match(
        scripts[1:],
        required=("resources.push_async_callback(close_if_supported, client)",),
        label="Agent client cleanup copies",
    )
    assert_sources_match(
        scripts[2:],
        required=("resources.push_async_callback(close_if_supported, tts)",),
        label="TTS cleanup copies",
    )


@pytest.mark.parametrize("path", TURN_SCRIPTS, ids=lambda path: path.parent.name + "-" + path.stem)
@pytest.mark.asyncio
async def test_turn_collectors_close_stt_after_normal_turn(path: Path, monkeypatch) -> None:
    module = load_script(path)
    stt = FakeSTT()

    async def fake_run_turn(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(module, "run_turn", fake_run_turn)
    args = [FakeTransport(), FakeDetector(pause_after_start=False), lambda: stt, None, None, None]

    await module.collect_turns(*args)
    assert stt.events == ["start", "end", "close"]


@pytest.mark.parametrize("path", TURN_SCRIPTS, ids=lambda path: path.parent.name + "-" + path.stem)
@pytest.mark.asyncio
async def test_turn_collectors_close_stt_when_cancelled(path: Path) -> None:
    module = load_script(path)
    stt = FakeSTT()
    args = [FakeTransport(), FakeDetector(pause_after_start=True), lambda: stt, None, None, None]

    task = asyncio.create_task(module.collect_turns(*args))
    await stt.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert stt.events == ["start", "end", "close"]
