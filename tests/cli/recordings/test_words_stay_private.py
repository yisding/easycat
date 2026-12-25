"""Output that people paste into a bug report must not contain what was said."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from easycat import VoiceApp
from easycat.agents.base import AgentBridgeEvent
from easycat.cli._app import app
from easycat.cli.debug._common import hide_words
from easycat.events import BotStoppedSpeaking, TTSEvent, TTSEventType
from easycat.journal import JournalView
from easycat.testing import ScriptedTTS, scripted_session
from tests._bridge_helpers import _TestBridgeBase

CALLER, TOOL_DELTA, TOOL_RESULT, STRUCTURED, ANSWER, MARKER = WORDS = (
    "aardvark",
    "badger",
    "cormorant",
    "dormouse",
    "echidna",
    "ferret",
)


class _ToolBridge(_TestBridgeBase):
    """An agent that calls a tool, then answers with text and structured output."""

    async def invoke(
        self, turn_input: Any, recorder: Any, cancel_token: Any = None
    ) -> AsyncIterator[AgentBridgeEvent]:
        yield AgentBridgeEvent("tool_started", tool_name="look_up", call_id="c1")
        yield AgentBridgeEvent("tool_delta", tool_name="look_up", call_id="c1", text=TOOL_DELTA)
        yield AgentBridgeEvent(
            "tool_result", tool_name="look_up", call_id="c1", result=TOOL_RESULT
        )
        yield AgentBridgeEvent("text_delta", text=f"It is {ANSWER}.")
        yield AgentBridgeEvent(
            "done", text=f"It is {ANSWER}.", structured_output={"k": STRUCTURED}
        )


class _MarkerTTS(ScriptedTTS):
    """A voice that reports when it says each word, as Cartesia does."""

    async def synthesize(self, payload: Any) -> AsyncIterator[TTSEvent]:
        yield TTSEvent(type=TTSEventType.MARKERS, markers=[{"words": [MARKER]}])
        async for event in super().synthesize(payload):
            yield event


@pytest.fixture
async def journal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The journal of one spoken turn that has every kind of text that a turn records."""
    monkeypatch.chdir(tmp_path)
    bot = VoiceApp(_ToolBridge(), debug="full")
    session = scripted_session(bot, transcript=f"My card is {CALLER}", tts=_MarkerTTS())
    answered = asyncio.Event()
    session.on(BotStoppedSpeaking, lambda _: answered.set())
    async with session:
        await asyncio.wait_for(answered.wait(), timeout=10)
    recorded = "".join(str(record.data) for record in session.journal.read())
    assert [word for word in WORDS if word not in recorded] == []
    return tmp_path / ".easycat" / "journals" / f"{session.session_id}.sqlite"


@pytest.mark.parametrize("flags", [(), ("--json",)], ids=["table", "json"])
@pytest.mark.parametrize(
    "command",
    [
        ("journal", "grep", "--regex", "--query", "."),
        ("journal", "follow", "--from-sequence", "0"),
        ("replay",),
        ("latency",),
        ("bundles", "export", "--output", "pack"),
    ],
    ids=["grep", "tail", "replay", "latency", "export"],
)
def test_no_command_prints_what_was_said(
    command: tuple[str, ...],
    flags: tuple[str, ...],
    journal: Path,
    cli: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def follow_to_the_end(view: JournalView, **_: Any) -> AsyncIterator[Any]:
        for record in view.read():
            yield record

    monkeypatch.setattr(JournalView, "follow", follow_to_the_end)

    result = cli.invoke(app, [*command, *flags, str(journal)])

    assert result.exit_code == 0, result.output
    written = "".join(p.read_text() for p in Path("pack").rglob("*") if p.is_file())
    shown = result.output + written
    assert shown.count("tool_call_result") or command[0] in {"replay", "latency"}
    assert [word for word in WORDS if word in shown] == []


def test_what_the_bot_said_before_an_interruption_stays_private() -> None:
    data = {"text_spoken": "It is", "note": "It is", "stripped_text": "It is", "stage": "tts"}

    assert hide_words(data) == {
        "text_spoken": "[REDACTED_TRANSCRIPT]",
        "note": "[REDACTED_TRANSCRIPT]",
        "stripped_text": "[REDACTED_TRANSCRIPT]",
        "stage": "tts",
    }
