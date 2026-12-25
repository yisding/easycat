"""Offline tests: no API key, no network, no microphone. Run them with `uv run pytest`.

`ScriptedModel` stands in for the language model. Your tools and EasyCat's turn, from the
caller's words to the reply, are the real ones.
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

import tools


class ScriptedModel:
    """Uses the tool on request, as the model would."""

    async def run(self, text: str) -> str:
        if "message" in text:
            return tools.take_message("Caller", text)
        return f"You said: {text}"


def test_take_message_repeats_what_it_saved() -> None:
    assert tools.take_message("Alex", "call me back") == "Message saved for Alex: call me back"


def test_the_app_is_ready_to_run(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("agents", reason="run `uv sync` to install the agent SDK")
    from agent import agent, app

    # The check wants to see keys, but it sends nothing.
    monkeypatch.setenv("OPENAI_API_KEY", "not-used")
    monkeypatch.setenv("TELNYX_API_KEY", "not-used")
    monkeypatch.setenv("TELNYX_PUBLIC_KEY", "not-used")
    monkeypatch.setenv("TELNYX_STREAM_URL", "wss://example.com")
    app.check("telnyx").raise_for_problems()
    assert [tool.name for tool in agent.tools] == ["take_message"]


def test_two_turns_share_one_session() -> None:
    hello, asked = asyncio.run(run_text_turns(ScriptedModel(), ["hello", "take a message"]))

    assert hello.response == "You said: hello"
    assert asked.response == "Message saved for Caller: take a message"
    assert_turn_completed(asked, asked.turn_id)
    assert_no_error(asked, turn_id=asked.turn_id)


def test_a_failing_tool_reaches_the_caller_as_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(name: str, message: str) -> str:
        raise RuntimeError("out of order")

    monkeypatch.setattr(tools, "take_message", unavailable)

    with pytest.raises(RuntimeError, match="out of order"):
        asyncio.run(run_text_turns(ScriptedModel(), ["take a message"]))


def test_a_spoken_turn_reaches_the_agent() -> None:
    result = asyncio.run(run_scripted_audio_turn(ScriptedModel(), transcript="hello"))

    assert result.response == "You said: hello"
    assert_turn_completed(result, result.turn_id)
    assert_no_error(result, turn_id=result.turn_id)
