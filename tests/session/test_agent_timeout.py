"""``TimeoutConfig.agent_timeout`` governs a runner that has no limit of its own."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
from typing import Any

import pytest

from easycat import TimeoutConfig
from easycat.agents import AgentRunner, AgentRunnerConfig
from easycat.agents.runner import _DefaultTimeout
from easycat.events import AgentFinal, Error
from easycat.session import Session
from easycat.session._types import SessionParts
from easycat.testing import scripted_session
from easycat.timeouts import AgentTimeoutError
from tests._sessions import make_text_session

_DEFAULT_S = 0.05
_REPLY_AFTER_S = 0.25


class _SlowAgent:
    async def run(self, text: str) -> str:
        await asyncio.sleep(_REPLY_AFTER_S)
        return f"late {text}"


@pytest.fixture
def short_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shrink the runner's 30-second default below the slow agent's reply time."""
    init: Any = AgentRunnerConfig.__init__
    monkeypatch.setattr(
        init, "__defaults__", (_DefaultTimeout(_DEFAULT_S), *init.__defaults__[1:])
    )
    assert AgentRunnerConfig().timeout == _DEFAULT_S


def _runner_limit(session: Session) -> float | None:
    assert isinstance(session.agent, AgentRunner)
    return session.agent._timeout


def _voice_session(agent: Any = None, *, agent_timeout: float, **settings: Any) -> Session:
    timeouts = TimeoutConfig(agent_timeout=agent_timeout)
    return scripted_session(agent or _SlowAgent(), timeouts=timeouts, **settings)


async def _voice_turn(session: Session) -> AgentFinal | Error:
    outcome: asyncio.Future[AgentFinal | Error] = asyncio.get_running_loop().create_future()

    def settle(event: AgentFinal | Error) -> None:
        if not outcome.done():
            outcome.set_result(event)

    session.on(AgentFinal, settle)
    session.on(Error, settle)
    async with session:
        return await asyncio.wait_for(outcome, timeout=10)


@pytest.mark.parametrize("preemptive", [False, True])
async def test_voice_turn_may_outlast_the_runner_default(
    short_default: None, preemptive: bool
) -> None:
    runner = AgentRunnerConfig(preemptive_generation=True) if preemptive else None

    outcome = await _voice_turn(_voice_session(agent_timeout=5, agent_runner=runner))

    assert isinstance(outcome, AgentFinal), outcome
    assert outcome.text == "late hello"


async def test_text_turn_may_outlast_the_runner_default(short_default: None) -> None:
    timeouts = TimeoutConfig(agent_timeout=5)

    async with make_text_session(_SlowAgent(), timeouts=timeouts) as session:
        assert await session.send_text("hello") == "late hello"


async def test_lowered_agent_timeout_ends_a_text_turn() -> None:
    timeouts = TimeoutConfig(agent_timeout=0.05)

    async with make_text_session(_SlowAgent(), timeouts=timeouts) as session:
        with pytest.raises(AgentTimeoutError) as caught:
            await session.send_text("hello")

    assert caught.value.timeout == 0.05


async def test_shorter_runner_timeout_still_ends_the_turn() -> None:
    outcome = await _voice_turn(
        _voice_session(agent_timeout=5, agent_runner=AgentRunnerConfig(timeout=0.05))
    )

    assert isinstance(outcome, Error)
    assert isinstance(outcome.exception, AgentTimeoutError)
    assert outcome.exception.timeout == 0.05


@pytest.mark.parametrize(
    ("runner", "expected"),
    [
        (None, 60.0),
        (AgentRunnerConfig(), 60.0),
        (AgentRunnerConfig(preemptive_generation=True), 60.0),
        (dataclasses.replace(AgentRunnerConfig(), preemptive_max_retries=1), 60.0),
        (copy.deepcopy(AgentRunnerConfig()), 60.0),
        (AgentRunnerConfig(timeout=30.0), 30.0),
        (AgentRunnerConfig(timeout=5), 5.0),
        (AgentRunnerConfig(timeout=90), 90.0),
        (AgentRunnerConfig(timeout=None), None),
    ],
)
def test_runner_limit_follows_agent_timeout_only_when_unset(
    runner: AgentRunnerConfig | None, expected: float | None
) -> None:
    before = copy.copy(runner)

    session = _voice_session(agent_timeout=60, agent_runner=runner)

    assert _runner_limit(session) == expected
    assert runner == before


def test_runner_config_default_is_unchanged_without_a_session() -> None:
    config = AgentRunnerConfig()

    assert config.timeout == 30.0
    assert repr(config.timeout) == "30.0"
    assert AgentRunner(_SlowAgent(), config)._timeout == 30.0


def test_a_runner_of_the_caller_follows_agent_timeout() -> None:
    assert _runner_limit(_voice_session(AgentRunner(_SlowAgent()), agent_timeout=60)) == 60.0


def test_an_agent_without_a_runner_gets_one_that_follows_agent_timeout() -> None:
    session = Session(
        SessionParts(
            agent=_SlowAgent(),
            timeout_config=TimeoutConfig(agent_timeout=60),
            runtime_mode="text_session",
        )
    )

    assert _runner_limit(session) == 60.0


def test_agent_swapped_into_a_session_follows_agent_timeout() -> None:
    session = _voice_session(agent_timeout=60)

    session.agent = _SlowAgent()
    assert _runner_limit(session) == 60.0

    session.agent = AgentRunner(_SlowAgent(), AgentRunnerConfig(timeout=5))
    assert _runner_limit(session) == 5.0
