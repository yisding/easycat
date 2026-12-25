"""An interruption changes the history of its own turn, and of no other."""

from __future__ import annotations

import asyncio

from easycat.agents.base import (
    INTERRUPTION_NOTE,
    AgentBridge,
    AgentBridgeEvent,
    AgentTurnInput,
)
from easycat.agents.runner import AgentRunner
from tests.agents._recorder_support import make_recorder, take_turn


class EchoAgent:
    async def run(self, text: str) -> str:
        return f"Echo: {text}"


async def test_apply_interruption_truncates_last_assistant():
    runner = AgentRunner(EchoAgent())
    await take_turn(runner, "hello")
    runner.apply_interruption("Echo: hel")
    assert runner.history[-1] == {"role": "assistant", "content": "Echo: hel..."}


async def test_apply_interruption_empty_text_clears_assistant():
    # Parity with every real bridge: an interruption before any audio was
    # delivered rewrites the assistant message to "" (not a bare "...").
    runner = AgentRunner(EchoAgent())
    await take_turn(runner, "hello")
    runner.apply_interruption("")
    assert runner.history[-1] == {"role": "assistant", "content": ""}


async def test_replace_last_assistant_text_updates_history():
    runner = AgentRunner(EchoAgent())
    await take_turn(runner, "hello")
    runner.replace_last_assistant_text("cleaned")
    assert runner.history[-1] == {"role": "assistant", "content": "cleaned"}


def test_replace_last_assistant_text_with_no_history_is_noop():
    runner = AgentRunner(EchoAgent())
    runner.replace_last_assistant_text("cleaned")
    assert runner.history == []


class _NeverDoneBridge(AgentBridge):
    """Streams text and never yields ``done`` — the mid-stream barge-in shape."""

    def __init__(self) -> None:
        self.interruptions: list[str] = []
        self.replacements: list[str] = []

    async def invoke(self, turn_input, recorder, cancel_token=None):
        yield AgentBridgeEvent(kind="text_delta", text="partial")
        await asyncio.Event().wait()  # pragma: no cover - never completes

    def apply_interruption(self, delivered_text: str, *, note: str | None = None, recorder=None):
        self.interruptions.append(delivered_text)

    def replace_last_assistant_text(self, text: str) -> None:
        self.replacements.append(text)


class _OneTurnBridge(AgentBridge):
    """Completes one turn so the runner mirrors it into shadow history."""

    async def invoke(self, turn_input, recorder, cancel_token=None):
        yield AgentBridgeEvent(kind="text_delta", text="turn one reply")
        yield AgentBridgeEvent(kind="done", text="turn one reply")

    def apply_interruption(self, delivered_text: str, *, note: str | None = None, recorder=None):
        pass

    def replace_last_assistant_text(self, text: str) -> None:
        pass


async def _start_and_abandon(runner: AgentRunner, text: str) -> None:
    """Begin a turn, consume one event, then close the stream mid-flight."""
    stream = runner.invoke(AgentTurnInput.from_text(text), make_recorder())
    await stream.__anext__()
    await stream.aclose()


async def test_mid_stream_interruption_leaves_the_previous_turn_intact():
    """Until ``done``, the last reply in the history is that of the turn before."""
    runner = AgentRunner(_OneTurnBridge())
    await take_turn(runner, "first question")
    assert runner.history == [
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "turn one reply"},
    ]

    # Swap in a bridge whose turn never completes, then interrupt it.
    runner._agent = _NeverDoneBridge()
    await _start_and_abandon(runner, "second question")
    runner.apply_interruption("")

    # Turn one's delivered reply survives untouched.
    assert runner.history == [
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "turn one reply"},
    ]
    # The inner bridge, which owns authoritative state, is still told.
    assert runner._agent.interruptions == [""]


async def test_mid_stream_replace_last_assistant_text_leaves_history_intact():
    runner = AgentRunner(_OneTurnBridge())
    await take_turn(runner, "first question")
    runner._agent = _NeverDoneBridge()
    await _start_and_abandon(runner, "second question")

    runner.replace_last_assistant_text("cleaned")

    assert runner.history[-1] == {"role": "assistant", "content": "turn one reply"}
    assert runner._agent.replacements == ["cleaned"]


async def test_interruption_after_done_still_truncates_its_own_turn():
    """The common barge-in-during-playback case must keep working."""
    runner = AgentRunner(_OneTurnBridge())
    await take_turn(runner, "first question")

    runner.apply_interruption("turn one")

    assert runner.history[-1] == {"role": "assistant", "content": "turn one..."}


async def test_interruption_note_adds_system_entry():
    runner = AgentRunner(EchoAgent())
    await take_turn(runner, "hello")
    runner.apply_interruption("", note=INTERRUPTION_NOTE)
    assert runner.history[-1] == {"role": "system", "content": INTERRUPTION_NOTE}


async def test_interruption_note_dedupes():
    runner = AgentRunner(EchoAgent())
    await take_turn(runner, "hello")
    runner.apply_interruption("", note=INTERRUPTION_NOTE)
    runner.apply_interruption("", note=INTERRUPTION_NOTE)
    notes = [e for e in runner.history if e["role"] == "system"]
    assert len(notes) == 1
