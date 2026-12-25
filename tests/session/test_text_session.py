"""``app.session("text")``: a conversation without audio."""

from __future__ import annotations

from pathlib import Path

import pytest

from easycat import DebugConfig
from easycat.events import AgentFinal, AgentRequestStarted
from easycat.journal import InMemoryRingBuffer
from tests._sessions import make_session, make_text_session


async def test_a_voice_session_takes_no_text() -> None:
    with pytest.raises(RuntimeError, match="text session"):
        await make_session().send_text("hi")


async def test_a_handler_can_stop_the_session_before_the_agent_runs() -> None:
    asked: list[str] = []

    class Agent:
        async def run(self, text: str) -> str:
            asked.append(text)
            return "too late"

    session = make_text_session(Agent())
    finals: list[AgentFinal] = []
    session.on(AgentRequestStarted, lambda _event: session.stop())
    session.on(AgentFinal, finals.append)

    assert await session.send_text("hi") == ""

    assert (asked, finals) == ([], [])


def test_the_journal_is_in_memory_and_names_the_agent() -> None:
    session = make_text_session()

    assert isinstance(session._journal, InMemoryRingBuffer)
    [versions] = [r for r in session.journal.read() if r.name == "provider_versions"]
    assert versions.data["agent"]["provider"] == "EchoAgent"


def test_a_bundle_shows_no_audio_settings(tmp_path: Path) -> None:
    session = make_text_session(
        debug=DebugConfig(level="off", retention="delete"), warmup=False, record_to=tmp_path
    )

    assert vars(session._easycat_config) == {
        "debug": "off",
        "journal_capacity": 10_000,
        "journal_redaction": "secrets",
        "journal_retention": "delete",
        "capture_audio": True,
        "warmup": False,
        "record_to": tmp_path,
    }
