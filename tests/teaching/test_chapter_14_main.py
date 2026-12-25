"""Chapter 14's script: a plain Python class as the agent."""

from __future__ import annotations

import asyncio
import shlex
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Self

import pytest

from easycat import VoiceApp
from easycat.testing import ScriptedTransport, scripted_session
from easycat.text.processors import apply_output_processors
from easycat.tts.input import TTSInput
from tests.teaching._lessons import TEACHING, load_script, run_printed_command

CHAPTER = TEACHING / "14-bring-your-own-agent"


@pytest.mark.parametrize("cancelled", [False, True])
async def test_the_client_closes_after_the_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cancelled: bool
) -> None:
    chapter = load_script(CHAPTER / "main.py")
    events: list[str] = []

    class Client:
        async def __aenter__(self) -> Self:
            events.append("client opens")
            return self

        async def __aexit__(self, *_exc: object) -> None:
            events.append("client closes")

    async def serve(app: VoiceApp, where: str) -> None:
        events.append(f"serve {where}")
        assert app.record_to == tmp_path
        if cancelled:
            raise asyncio.CancelledError

    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(AsyncOpenAI=Client))
    monkeypatch.setattr(chapter, "RUNS_DIR", tmp_path)
    monkeypatch.setattr(VoiceApp, "serve", serve)

    talking = asyncio.create_task(chapter.talk())
    await asyncio.wait([talking])

    assert talking.cancelled() is cancelled
    assert events == ["client opens", "serve local", "client closes"]


def test_bundled_tts_text_has_pauses_and_no_markup() -> None:
    chapter = load_script(CHAPTER / "main.py")

    processed = apply_output_processors(
        TTSInput("Call me at 555-867-5309."),
        chapter.build_output_processors(),
        is_final=True,
        is_streaming=False,
    )

    assert processed.format == "plain"
    assert "5 ... 5 ... 5 ... 8 ... 6 ... 7 ... 5 ... 3 ... 0 ... 9" in processed.text
    assert "<break" not in processed.text


class PhoneLine(ScriptedTransport):
    """Stay on the line until the bot hangs up."""

    async def receive_audio(self):
        async for chunk in super().receive_audio():
            yield chunk
        while True:
            await asyncio.sleep(0.02)
            yield chunk


async def test_the_printed_command_measures_the_recording(tmp_path: Path) -> None:
    chapter = load_script(CHAPTER / "main.py")
    recordings = tmp_path / "runs with spaces"
    actions = chapter.SessionActions()
    session = scripted_session(
        chapter.MyWorkflow(SimpleNamespace(), actions),
        transcript="goodbye",
        transport=PhoneLine(),
        session_actions=actions,
        output_processors=chapter.build_output_processors(),
        record_to=recordings,
    )
    assert chapter.measurement_command(recordings) is None

    await asyncio.wait_for(session.run(), timeout=10)

    command = shlex.split(chapter.measurement_command(recordings))
    assert "turn-0001" in run_printed_command(command)
