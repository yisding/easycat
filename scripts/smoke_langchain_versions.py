"""Check that EasyCat talks to the agents of one LangChain generation.

CI installs ``easycat[langchain-v0]`` or ``easycat[langchain]`` like a user would, and then
runs this. A model with prepared answers takes the place of OpenAI.
"""

from __future__ import annotations

import argparse
import asyncio
import runpy
from importlib.metadata import version
from pathlib import Path
from typing import Any

import langchain_openai
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.tools import tool

from easycat.testing import assert_tool_called, run_text_turn

ANSWER = "It is noon."


class PreparedModel(FakeMessagesListChatModel):
    def bind_tools(self, tools: Any, **_options: Any) -> Any:
        return self


@tool
def current_time() -> str:
    """Tell the time."""
    return "12:00"


def check_v0() -> None:
    """Run an ``AgentExecutor`` with a tool. LangChain 1.x has no such thing."""
    from langchain.agents import AgentExecutor, create_tool_calling_agent

    model = PreparedModel(
        responses=[
            AIMessage("", tool_calls=[{"name": "current_time", "args": {}, "id": "1"}]),
            AIMessage(ANSWER),
        ]
    )
    prompt = ChatPromptTemplate.from_messages(
        [
            ("system", "You tell the time."),
            ("user", "{input}"),
            ("placeholder", "{agent_scratchpad}"),
        ]
    )
    agent = create_tool_calling_agent(model, [current_time], prompt)
    turn = asyncio.run(run_text_turn(AgentExecutor(agent=agent, tools=[current_time]), "Time?"))
    assert_tool_called(turn, tool_name="current_time")
    assert turn.response == ANSWER, turn.response


def check_v1() -> None:
    """Run the bot of ``examples/langchain_voice.py``."""
    langchain_openai.ChatOpenAI = lambda **_options: PreparedModel(responses=[AIMessage(ANSWER)])
    example = Path(__file__).resolve().parents[1] / "examples" / "langchain_voice.py"
    turn = asyncio.run(run_text_turn(runpy.run_path(str(example))["app"], "Time?"))
    assert turn.response == ANSWER, turn.response


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--line", choices=["v0", "v1"], required=True)
    line = parser.parse_args().line

    installed = version("langchain")
    if f"v{installed.partition('.')[0]}" != line:
        raise SystemExit(f"Expected LangChain {line}, but {installed} is installed.")
    if line == "v0":
        check_v0()
    else:
        check_v1()
    print(f"EasyCat talks to LangChain {installed}.")


if __name__ == "__main__":
    main()
