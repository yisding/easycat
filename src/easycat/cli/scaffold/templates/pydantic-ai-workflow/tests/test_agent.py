"""Offline tests: no API key, no network, no microphone. Run them with `uv run pytest`.

`ScriptedWorkflow` stands in for the language model. Your routing and EasyCat's turn, from
the caller's words to the reply, are the real ones.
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


class ScriptedWorkflow:
    """Picks a specialist as the workflow does, and answers without a model."""

    async def on_user_turn(self, text: str) -> str:
        return f"The {tools.pick_specialist(text)} desk heard: {text}"


@pytest.mark.parametrize(
    ("text", "specialist"),
    [
        ("my audio setup is broken", "technical"),
        ("My BROWSER will not install it", "technical"),
        ("question about my invoice", "billing"),
        ("", "billing"),
    ],
)
def test_pick_specialist_routes_by_keyword(text: str, specialist: str) -> None:
    assert tools.pick_specialist(text) == specialist


def test_the_app_is_ready_to_run(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("pydantic_ai", reason="run `uv sync` to install PydanticAI")
    from agent import app

    # The check wants to see keys, but it sends nothing.
    monkeypatch.setenv("OPENAI_API_KEY", "not-used")
    app.check("local").raise_for_problems()


def test_the_workflow_asks_the_specialist() -> None:
    pytest.importorskip("pydantic_ai", reason="run `uv sync` to install PydanticAI")
    from pydantic_ai.models.test import TestModel

    from agent import SupportWorkflow

    workflow = SupportWorkflow(TestModel(custom_output_text="Try the other plug."))
    workflow.specialists["billing"] = None  # The wrong one would fail.
    assert asyncio.run(workflow.on_user_turn("my audio is broken")) == "Try the other plug."


def test_two_turns_share_one_session() -> None:
    hello, audio = asyncio.run(run_text_turns(ScriptedWorkflow(), ["hello", "my audio is broken"]))

    assert hello.response == "The billing desk heard: hello"
    assert audio.response == "The technical desk heard: my audio is broken"
    assert_turn_completed(audio, audio.turn_id)
    assert_no_error(audio, turn_id=audio.turn_id)


def test_a_spoken_turn_reaches_the_agent() -> None:
    result = asyncio.run(run_scripted_audio_turn(ScriptedWorkflow(), transcript="hello"))

    assert result.response == "The billing desk heard: hello"
    assert_turn_completed(result, result.turn_id)
    assert_no_error(result, turn_id=result.turn_id)
