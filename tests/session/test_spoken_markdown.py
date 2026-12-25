"""A session with ``strip_markdown`` speaks and reports the plain text of a reply."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import pytest

from easycat.agents.base import AgentBridgeEvent, AgentRecorder, AgentTurnInput
from easycat.agents.runner import AgentRunner
from easycat.cancel import CancelToken
from easycat.events import AgentFinal, BotStoppedSpeaking
from easycat.journal import InMemoryRingBuffer
from easycat.session._turn_context import TurnContext
from tests._bridge_helpers import _TestBridgeBase
from tests._fakes import FakeTransport, FakeTTS
from tests.session._session_streaming_helpers import (
    ScriptedAgent,
    _chunk,
    make_voice_session,
    text_reply,
)


@pytest.mark.parametrize(
    ("deltas", "text"),
    [
        (
            ["Go to **Settings", "** first. ", "Then click *Security", "* next."],
            "Go to Settings first. Then click Security next.",
        ),
        (
            ["Call `__init__`. ", "Then run `print()`."],
            "Call dunder init. Then run print open paren close paren.",
        ),
        (["Then ", "click Security."], "Then click Security."),
        (
            ["**This is important. ", "Very important.** Got it?"],
            "This is important. Very important. Got it?",
        ),
        (
            ["**First sentence. Second sentence.", "** Third sentence."],
            "First sentence. Second sentence. Third sentence.",
        ),
        (
            ["*First sentence. Second sentence.", "* Third sentence."],
            "First sentence. Second sentence. Third sentence.",
        ),
        (
            ["See [OpenAI. Next sentence.", "](https://openai.com/docs) Last sentence."],
            "See OpenAI. Next sentence. https://openai.com/docs Last sentence.",
        ),
        (["**Final sentence without punctuation**"], "Final sentence without punctuation"),
    ],
)
async def test_a_reply_is_spoken_and_reported_without_markdown(
    deltas: list[str], text: str
) -> None:
    tts = FakeTTS()
    transport = FakeTransport(chunks=[_chunk(), _chunk()])
    session = make_voice_session(
        ScriptedAgent(*text_reply(*deltas)), tts=tts, transport=transport, strip_markdown=True
    )
    finals: list[str] = []
    turn_finished = asyncio.Event()
    session.on(AgentFinal, lambda event: finals.append(event.text))
    session.on(BotStoppedSpeaking, lambda _event: turn_finished.set())

    async with session:
        await asyncio.wait_for(turn_finished.wait(), timeout=1.0)

    assert "".join(tts.synthesized_texts) == text
    assert finals == [text]


async def test_the_journal_shows_what_was_stripped() -> None:
    journal = InMemoryRingBuffer()
    agent = ScriptedAgent(*text_reply("Go to **Settings", "** first."))
    session = make_voice_session(agent, journal=journal, strip_markdown=True)
    session._turn = TurnContext("turn-stream-markdown", CancelToken())
    session._action_runner.drain = AsyncMock(return_value=False)

    await session._spoken_reply.run("help", token=None)

    [stripped] = [record for record in journal.read() if record.name == "markdown_stripped"]
    assert stripped.turn_id == "turn-stream-markdown"
    assert stripped.data == {
        "changed": True,
        "original_text": "Go to **Settings** first.",
        "stripped_text": "Go to Settings first.",
    }
    # The history of the agent says what the user heard.
    [rewrite] = [
        record for record in journal.read() if record.name == "replace_last_assistant_text"
    ]
    assert rewrite.turn_id == "turn-stream-markdown"
    assert rewrite.data["stage"] == "agent"
    assert rewrite.data["text"] == "Go to Settings first."


async def test_a_failed_turn_leaves_the_earlier_history_alone() -> None:
    class FlakyAgent(_TestBridgeBase):
        calls = 0

        async def invoke(
            self,
            turn_input: AgentTurnInput,
            recorder: AgentRecorder,
            cancel_token: CancelToken | None = None,
        ) -> AsyncIterator[AgentBridgeEvent]:
            self.calls += 1
            if self.calls == 1:
                yield AgentBridgeEvent(kind="text_delta", text="First **answer**.")
                yield AgentBridgeEvent(kind="done", text="First **answer**.")
                return
            yield AgentBridgeEvent(kind="text_delta", text="[overwritten](https://example.com)")
            raise RuntimeError("agent failed mid-stream")

    runner = AgentRunner(FlakyAgent())
    session = make_voice_session(runner, strip_markdown=True)

    session._turn = TurnContext("turn-1", CancelToken())
    await session._spoken_reply.run("first", token=None)
    assert runner.history[-1]["role"] == "assistant"
    assert runner.history[-1]["content"] == "First answer."
    history_after_success = [entry.copy() for entry in runner.history]

    session._turn = TurnContext("turn-2", CancelToken())
    await session._spoken_reply.run("second", token=None)
    assert runner.history == history_after_success
