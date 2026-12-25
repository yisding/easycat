"""``app.session("text")``: a conversation without audio."""

from __future__ import annotations

from pathlib import Path

import pytest

from easycat import DebugConfig
from easycat.journal import InMemoryRingBuffer
from tests._sessions import make_session, make_text_session


async def test_a_voice_session_takes_no_text() -> None:
    with pytest.raises(RuntimeError, match="text session"):
        await make_session().send_text("hi")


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
