"""What a session forgets when it is reset or gets another agent."""

from __future__ import annotations

from easycat.agents.runner import AgentRunner
from tests._sessions import make_text_session
from tests.session._session_streaming_helpers import (
    ContextCapturingBridge,
    ScriptedAgent,
    make_voice_session,
    text_reply,
)


async def test_session_reset_clears_agent_history():
    runner = AgentRunner(ScriptedAgent(*text_reply("HELLO")))
    await runner.run("hello")
    assert len(runner.history) == 2

    session = make_voice_session(runner)
    await session.reset_state()

    assert runner.history == []


async def test_text_session_reset_clears_raw_bridge_shadow_history():
    bridge = ContextCapturingBridge()
    session = make_text_session(bridge)
    try:
        assert await session.send_text("SECRET-PII") == "reply:SECRET-PII"
        assert bridge.contexts[-1] == []

        await session.reset_state()

        assert await session.send_text("fresh") == "reply:fresh"
        assert bridge.contexts[-1] == []
    finally:
        await session.stop(force=True)


async def test_text_session_agent_swap_clears_raw_bridge_shadow_history():
    first = ContextCapturingBridge("first")
    session = make_text_session(first)
    try:
        assert await session.send_text("SECRET-PII") == "first:SECRET-PII"

        second = ContextCapturingBridge("second")
        session.agent = second

        assert await session.send_text("fresh") == "second:fresh"
        assert second.contexts[-1] == []
    finally:
        await session.stop(force=True)
