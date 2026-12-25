"""``AgentRunner`` around a plain agent, which has nothing but ``run(text)``."""

from __future__ import annotations

import asyncio

import pytest

from easycat.agents import BridgeTemplate
from easycat.agents.base import (
    AgentBridge,
    AgentBridgeEvent,
    AgentTurnInput,
    NullAgentRecorder,
)
from easycat.agents.runner import AgentRunner, AgentRunnerConfig
from easycat.cancel import CancelToken
from easycat.timeouts import AgentTimeoutError
from tests.agents._recorder_support import make_recorder, take_turn


class EchoAgent:
    async def run(self, text: str) -> str:
        return f"Echo: {text}"


class UpperAgent:
    async def run(self, text: str) -> str:
        return text.upper()


class FailingAgent:
    async def run(self, text: str) -> str:
        raise ValueError("agent broke")


class HangingAgent:
    async def run(self, text: str) -> str:
        await asyncio.Event().wait()
        return "never"


def _preemptive_runner(agent: object) -> AgentRunner:
    return AgentRunner(agent, AgentRunnerConfig(preemptive_generation=True))


@pytest.mark.parametrize(
    ("field", "values"),
    [
        ("timeout", [True, float("nan"), float("inf"), float("-inf")]),
        ("preemptive_max_retries", [True, "3", 1.5, None, 0, -1]),
        ("preemptive_generation", [0, 1, "true", None]),
    ],
)
def test_the_config_refuses_wrong_values(field: str, values: list[object]) -> None:
    for value in values:
        with pytest.raises(ValueError, match=f"{field} must be"):
            AgentRunnerConfig(**{field: value})


def test_agent_runner_is_a_bridge():
    runner = AgentRunner(EchoAgent())
    assert isinstance(runner, AgentBridge)


async def test_history_returns_independent_message_dicts():
    runner = AgentRunner(EchoAgent())
    await take_turn(runner, "hello")

    history = runner.history
    history[0]["content"] = "corrupted"

    assert runner.history[0] == {"role": "user", "content": "hello"}


async def test_invoke_yields_text_delta_and_done():
    runner = AgentRunner(EchoAgent())
    events = await take_turn(runner, "hello")
    assert [e.kind for e in events] == ["text_delta", "done"]
    assert events[0].text == "Echo: hello"
    assert events[1].text == "Echo: hello"


async def test_plain_agent_rejects_nonstring_response_without_committing_history() -> None:
    class InvalidAgent:
        async def run(self, text: str) -> object:
            return {"text": text}

    runner = AgentRunner(InvalidAgent())

    with pytest.raises(TypeError, match="plain agent response must be str"):
        await take_turn(runner, "hello")

    assert runner.history == []


async def test_plain_agent_rejects_system_turn_input():
    runner = AgentRunner(EchoAgent())

    with pytest.raises(ValueError, match="system application prompts require"):
        async for _ in runner.invoke(
            AgentTurnInput.from_text("instruction", role="system"),
            NullAgentRecorder(),
        ):
            pass

    assert runner.history == []


async def test_plain_agent_accepts_transient_context_for_voice_compatibility():
    runner = AgentRunner(EchoAgent())
    turn_input = AgentTurnInput.from_text(
        "hello",
        context=[{"role": "system", "content": "Caller: +15551234567"}],
    )

    events = [event async for event in runner.invoke(turn_input, NullAgentRecorder())]

    assert [event.kind for event in events] == ["text_delta", "done"]
    assert runner.history[0] == {"role": "user", "content": "hello"}


async def test_null_recorder_skips_cursor_metadata(monkeypatch):
    runner = AgentRunner(EchoAgent())
    monkeypatch.setattr(
        "easycat.agents.runner.uuid4",
        lambda: pytest.fail("cursor ids should not be built without recording"),
    )

    events = [
        event
        async for event in runner.invoke(AgentTurnInput.from_text("hello"), NullAgentRecorder())
    ]

    assert [event.kind for event in events] == ["text_delta", "done"]


async def test_null_recorder_preserves_agent_failure():
    runner = AgentRunner(FailingAgent())

    with pytest.raises(ValueError, match="agent broke"):
        async for _ in runner.invoke(AgentTurnInput.from_text("hello"), NullAgentRecorder()):
            pass

    assert runner.history == []


async def test_invoke_records_history():
    runner = AgentRunner(EchoAgent())
    await take_turn(runner, "hello")
    assert runner.history == [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "Echo: hello"},
    ]


async def test_commit_guard_rolls_back_simple_agent_history_after_provider_wait():
    class BlockingAgent:
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def run(self, text: str) -> str:
            _ = text
            self.started.set()
            await self.release.wait()
            return "stale"

    agent = BlockingAgent()
    runner = AgentRunner(agent)
    current = True

    async def _invoke() -> list[AgentBridgeEvent]:
        return [
            event
            async for event in runner.invoke(
                AgentTurnInput.from_text("hello"),
                NullAgentRecorder(),
                commit_guard=lambda: current,
            )
        ]

    invocation = asyncio.create_task(_invoke())
    await agent.started.wait()
    current = False
    agent.release.set()

    assert await invocation == []
    assert runner.history == []


async def test_prepare_response_defers_history_until_invoke_prepared():
    runner = _preemptive_runner(EchoAgent())

    prepared = await runner.prepare_response(AgentTurnInput.from_text("hello"))

    assert prepared.response == "Echo: hello"
    assert runner.history == []

    events = [event async for event in runner.invoke_prepared(prepared, make_recorder())]
    assert [event.kind for event in events] == ["text_delta", "done"]
    assert runner.history == [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "Echo: hello"},
    ]


async def test_prepare_response_rejects_nonstring_agent_output() -> None:
    class InvalidAgent:
        async def run(self, _text: str) -> object:
            return ["not", "text"]

    runner = _preemptive_runner(InvalidAgent())

    with pytest.raises(TypeError, match="plain agent response must be str"):
        await runner.prepare_response(AgentTurnInput.from_text("hello"))

    assert runner.history == []


async def test_plain_agent_preparation_rejects_system_input():
    runner = _preemptive_runner(EchoAgent())

    with pytest.raises(ValueError, match="system application prompts require"):
        await runner.prepare_response(AgentTurnInput.from_text("instruction", role="system"))

    assert runner.history == []


async def test_discarded_prepared_response_never_mutates_history():
    runner = _preemptive_runner(EchoAgent())

    await runner.prepare_response(AgentTurnInput.from_text("discard me"))

    assert runner.history == []


async def test_cancelled_prepared_response_never_commits_history():
    runner = _preemptive_runner(EchoAgent())
    prepared = await runner.prepare_response(AgentTurnInput.from_text("cancel me"))
    token = CancelToken()
    token.cancel()

    events = [event async for event in runner.invoke_prepared(prepared, make_recorder(), token)]

    assert events == []
    assert runner.history == []
    assert not prepared.committed


async def test_stale_prepared_response_never_commits_history():
    runner = _preemptive_runner(EchoAgent())
    prepared = await runner.prepare_response(AgentTurnInput.from_text("stale"))

    events = [
        event
        async for event in runner.invoke_prepared(
            prepared,
            make_recorder(),
            commit_guard=lambda: False,
        )
    ]

    assert events == []
    assert runner.history == []
    assert not prepared.committed


async def test_preemptive_generation_is_opt_in():
    runner = AgentRunner(EchoAgent())

    assert not runner.supports_preemptive_generation
    with pytest.raises(RuntimeError, match="does not support"):
        await runner.prepare_response(AgentTurnInput.from_text("hello"))

    assert _preemptive_runner(EchoAgent()).supports_preemptive_generation


async def test_invoke_multi_turn_history():
    runner = AgentRunner(UpperAgent())
    await take_turn(runner, "first")
    await take_turn(runner, "second")
    assert len(runner.history) == 4


async def test_reset_clears_history():
    runner = AgentRunner(EchoAgent())
    await take_turn(runner, "hello")
    runner.reset()
    assert runner.history == []


async def test_timeout_rolls_back_history():
    runner = AgentRunner(HangingAgent(), AgentRunnerConfig(timeout=0.05))
    with pytest.raises(AgentTimeoutError) as exc:
        await take_turn(runner, "test")
    assert exc.value.timeout == 0.05
    assert runner.history == []


@pytest.mark.parametrize("way", ["run", "bridge", "prepared"])
async def test_a_timeout_in_the_agents_own_code_is_an_error_of_the_agent(way: str) -> None:
    """Such as a database that is too slow. "Agent timed out after 30.0s" would be wrong."""

    class Agent:
        async def run(self, text: str) -> str:
            raise TimeoutError("the database is slow")

    class Bridge(BridgeTemplate):
        async def stream_events(self, turn_input, recorder, cancel_token):
            yield AgentBridgeEvent(kind="text_delta", text="Let me look. ")
            raise TimeoutError("the database is slow")

    agent = Bridge() if way == "bridge" else Agent()
    runner = AgentRunner(agent, AgentRunnerConfig(preemptive_generation=way == "prepared"))

    with pytest.raises(TimeoutError, match="the database is slow"):
        if way == "prepared":
            await runner.prepare_response(AgentTurnInput(text="test"))
        else:
            await take_turn(runner, "test")

    assert runner.history == []


async def test_zero_timeout_rejects_immediate_plain_agent():
    runner = AgentRunner(EchoAgent(), AgentRunnerConfig(timeout=0.0))

    with pytest.raises(AgentTimeoutError) as exc:
        await take_turn(runner, "test")

    assert exc.value.timeout == 0.0
    assert runner.history == []


async def test_configured_timeout_keeps_plain_agent_in_caller_task():
    caller_task = asyncio.current_task()

    class TaskCapturingAgent:
        task: asyncio.Task[object] | None = None

        async def run(self, text: str) -> str:
            _ = text
            self.task = asyncio.current_task()
            return "ok"

    agent = TaskCapturingAgent()
    runner = AgentRunner(agent, AgentRunnerConfig(timeout=1.0))

    await take_turn(runner, "hello")

    assert agent.task is caller_task


async def test_agent_exception_rolls_back_history():
    runner = AgentRunner(FailingAgent())
    with pytest.raises(ValueError, match="agent broke"):
        await take_turn(runner, "test")
    assert runner.history == []


async def test_invoke_cancelled_before_completion_skips_events():
    token = CancelToken()

    class InstantAgent:
        async def run(self, text: str) -> str:
            return text

    runner = AgentRunner(InstantAgent())
    token.cancel()
    events = await take_turn(runner, "hello", token)
    # Work that is cancelled before invocation never starts or mutates history.
    assert events == []
    assert runner.history == []
