"""Offline tests: no API key, no network, no microphone. Run them with `uv run pytest`.

`ScriptedModel` stands in for the language model. Your tools and EasyCat's turn, from the
caller's words to the reply, are the real ones.
AGENTS.md lists the helpers for testing more.
"""

import asyncio
import re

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
        if "time" in text:
            return f"It is {tools.current_time()}."
        return f"You said: {text}"


def test_current_time_tool_speaks_hh_mm() -> None:
    assert re.fullmatch(r"[0-2][0-9]:[0-5][0-9]", tools.current_time())


def test_the_app_is_ready_to_run(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("pydantic_ai", reason="run `uv sync` to install PydanticAI")
    from agent import app

    # The check wants to see keys, but it sends nothing.
    monkeypatch.setenv("OPENAI_API_KEY", "not-used")
    app.check("local").raise_for_problems()


def test_the_agent_has_its_tool() -> None:
    pytest.importorskip("pydantic_ai", reason="run `uv sync` to install PydanticAI")
    from pydantic_ai.models.test import TestModel

    from agent import make_agent

    # TestModel calls every tool of the agent and answers with what they returned.
    result = asyncio.run(make_agent(TestModel()).run("what time is it?"))
    assert "current_time" in result.output


def test_two_turns_share_one_session() -> None:
    hello, asked = asyncio.run(run_text_turns(ScriptedModel(), ["hello", "what time is it?"]))

    assert hello.response == "You said: hello"
    assert re.search(r"\d\d:\d\d", asked.response)
    assert_turn_completed(asked, asked.turn_id)
    assert_no_error(asked, turn_id=asked.turn_id)


def test_a_failing_tool_reaches_the_caller_as_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable() -> str:
        raise RuntimeError("out of order")

    monkeypatch.setattr(tools, "current_time", unavailable)

    with pytest.raises(RuntimeError, match="out of order"):
        asyncio.run(run_text_turns(ScriptedModel(), ["what time is it?"]))


def test_a_spoken_turn_reaches_the_agent() -> None:
    result = asyncio.run(run_scripted_audio_turn(ScriptedModel(), transcript="hello"))

    assert result.response == "You said: hello"
    assert_turn_completed(result, result.turn_id)
    assert_no_error(result, turn_id=result.turn_id)
