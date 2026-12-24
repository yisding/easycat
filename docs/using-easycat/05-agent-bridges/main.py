"""Chapter 5 — Choose an EasyCat agent bridge.

Dependencies:
    uv sync --extra quickstart --group dev
    OPENAI_API_KEY (run mode only, for STT and TTS)

Preflight:
    uv run easycat doctor
    uv run easycat doctor --json
    uv run easycat doctor --env-file .env
    uv run easycat doctor --env-file .env --json

Run:
    uv run python docs/using-easycat/05-agent-bridges/main.py latency
    uv run python docs/using-easycat/05-agent-bridges/main.py matrix
    uv run python docs/using-easycat/05-agent-bridges/main.py run
    If the key lives in .env, add `--env-file .env` after `uv run`.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Literal, cast

from easycat import (
    AgentFinal,
    AgentRequestStarted,
    BotStoppedSpeaking,
    EasyConfig,
    TTSAudio,
    VoiceApp,
    auto_adapt_agent,
    create_session,
    require_env,
)
from easycat.events import Event
from easycat.integrations.agents import AgentRunner, GenericWorkflowBridge
from easycat.stubs import scripted_turn_config

Mode = Literal["latency", "matrix", "run"]


@dataclass(frozen=True)
class BridgeChoice:
    input_surface: str
    adapter: str
    install: str


BRIDGE_CHOICES = (
    BridgeChoice("agents.Agent", "OpenAIAgentsBridge", "quickstart / openai-agents"),
    BridgeChoice("pydantic_ai.Agent", "PydanticAIBridge", "pydantic-ai or pydantic-ai-v2"),
    BridgeChoice("LangChain Runnable", "LangChainBridge", "langchain + model package"),
    BridgeChoice("compiled LangGraph", "LangGraphBridge", "langgraph + model package"),
    BridgeChoice("LlamaIndex Workflow", "LlamaAgentsBridge", "llama-agents"),
    BridgeChoice("Responses API URL", "RemoteResponsesAPIBridge", "core HTTP client"),
    BridgeChoice("on_user_turn workflow", "GenericWorkflowBridge", "no framework extra"),
    BridgeChoice("async run agent", "AgentRunner", "no framework extra"),
)


class SupportWorkflow:
    """Small stateful workflow that needs no agent SDK or model API."""

    def __init__(self) -> None:
        self.turns = 0

    async def on_user_turn(self, text: str) -> str:
        self.turns += 1
        lowered = text.casefold()
        if "hour" in lowered or "open" in lowered:
            return "EasyCat support is open from nine to five Pacific time."
        if "turn" in lowered:
            return f"This is workflow turn {self.turns}."
        return "Ask me about support hours, or ask which turn this is."

    def snapshot_state(self) -> dict[str, int]:
        return {"turns": self.turns}


class PlainAgent:
    async def run(self, text: str) -> str:
        return f"Echo: {text}"


ANSWER = (
    "Yes, we are open today. The support desk answers from nine to five Pacific time. "
    "Outside those hours you can leave a message, and someone will call you back "
    "on the next working day."
)


async def slow_model() -> AsyncIterator[str]:
    """Write ANSWER the way an LLM does: a wait, then a steady stream of words."""
    await asyncio.sleep(0.4)
    for word in ANSWER.split():
        yield word + " "
        await asyncio.sleep(0.05)


class ReturnsWholeAnswer:
    async def on_user_turn(self, text: str) -> str:
        return "".join([word async for word in slow_model()])


class YieldsWords:
    async def on_user_turn(self, text: str) -> AsyncIterator[str]:
        async for word in slow_model():
            yield word


def parse_mode() -> Mode:
    parser = argparse.ArgumentParser(
        description="Time a streaming agent, print the adapter matrix, or run a workflow by voice."
    )
    parser.add_argument("mode", choices=("latency", "matrix", "run"))
    return cast(Mode, parser.parse_args().mode)


def print_matrix() -> None:
    print("Agent input -> EasyCat adapter [install]")
    for choice in BRIDGE_CHOICES:
        print(f"- {choice.input_surface} -> {choice.adapter} [{choice.install}]")

    workflow = SupportWorkflow()
    adapted_workflow = auto_adapt_agent(workflow)
    assert isinstance(adapted_workflow, GenericWorkflowBridge)
    print(
        "\nDetected SupportWorkflow -> "
        f"{type(adapted_workflow).__name__} (deep_mode={adapted_workflow.deep_mode})"
    )

    plain = PlainAgent()
    assert auto_adapt_agent(plain) is plain
    print(f"Detected PlainAgent -> unchanged; Session adds {type(AgentRunner(plain)).__name__}")


async def time_one_answer(workflow: object) -> tuple[int, int]:
    """Return (first audio, answer complete) in ms after EasyCat calls the agent."""
    # A real Session. Only the ends are scripted: one spoken question comes in,
    # and the TTS stand-in answers at once, so the wait measured is the agent's.
    session = create_session(scripted_turn_config(agent=workflow, debug="off"))
    seen: dict[type, float] = {}
    finished = asyncio.Event()

    def note(event: Event) -> None:
        seen.setdefault(type(event), event.timestamp)

    for event_type in (AgentRequestStarted, TTSAudio, AgentFinal):
        session.subscribe_event(event_type, note)
    session.subscribe_event(BotStoppedSpeaking, lambda _event: finished.set())
    async with session:
        await finished.wait()

    def ms_until(event_type: type) -> int:
        return round((seen[event_type] - seen[AgentRequestStarted]) * 100) * 10

    return ms_until(TTSAudio), ms_until(AgentFinal)


async def print_latency() -> None:
    print("Milliseconds after EasyCat calls the agent. Same answer, same speed of writing.\n")
    print(f"{'on_user_turn':<20}{'first audio':>12}{'answer complete':>18}")
    for label, workflow in (
        ("returns a string", ReturnsWholeAnswer()),
        ("yields words", YieldsWords()),
    ):
        first_audio, complete = await time_one_answer(workflow)
        print(f"{label:<20}{first_audio:>12}{complete:>18}")


def build_live_app() -> VoiceApp:
    require_env("OPENAI_API_KEY")
    config = EasyConfig.mic(agent=SupportWorkflow())
    return VoiceApp(config=config)


def main() -> None:
    mode = parse_mode()
    if mode == "latency":
        asyncio.run(print_latency())
        return
    if mode == "matrix":
        print_matrix()
        return
    build_live_app().run("local")


if __name__ == "__main__":
    main()
