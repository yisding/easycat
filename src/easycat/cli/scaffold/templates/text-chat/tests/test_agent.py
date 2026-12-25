"""Offline tests: no API key, no network, no microphone. Run them with `uv run pytest`.

`ScriptedModel` stands in for the language model. EasyCat's turn, from the caller's words to
the reply, is the real one.
AGENTS.md lists the helpers for testing more.
"""

import asyncio

import pytest
from easycat.testing import (
    assert_no_error,
    assert_turn_completed,
    run_scripted_audio_turn,
    run_text_turns,
)


class ScriptedModel:
    """Answers without a model."""

    async def run(self, text: str) -> str:
        return f"You said: {text}"


def test_the_app_is_ready_to_run(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("agents", reason="run `uv sync` to install the agent SDK")
    from agent import app

    # The check wants to see keys, but it sends nothing.
    monkeypatch.setenv("OPENAI_API_KEY", "not-used")
    app.check("text").raise_for_problems()


def test_two_turns_share_one_session() -> None:
    hello, world = asyncio.run(run_text_turns(ScriptedModel(), ["hello", "world"]))

    assert hello.response == "You said: hello"
    assert world.response == "You said: world"
    assert_turn_completed(world, world.turn_id)
    assert_no_error(world, turn_id=world.turn_id)


def test_a_spoken_turn_reaches_the_agent() -> None:
    result = asyncio.run(run_scripted_audio_turn(ScriptedModel(), transcript="hello"))

    assert result.response == "You said: hello"
    assert_turn_completed(result, result.turn_id)
    assert_no_error(result, turn_id=result.turn_id)
