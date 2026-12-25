"""What a turn sends to a LangChain runnable, and what the caller hears of its stream."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from easycat.agents.base import (
    AgentBridgeEvent,
    AgentRecorder,
    AgentTurnInput,
    BridgeInputError,
)
from easycat.agents.langchain import LangChainBridge
from easycat.agents.runner import AgentRunner, AgentRunnerConfig
from easycat.cancel import CancelToken
from easycat.journal import InMemoryRingBuffer
from easycat.timeouts import AgentTimeoutError
from tests.agents._recorder_support import make_recorder
from tests.agents._stream_events import stream_event

from ._langchain_bridge_support import (
    _content_of_history_item,
    _MockAIMessageChunk,
    _MockRunnable,
    _role_of_msg,
)

pytestmark = pytest.mark.usefixtures("langchain_messages")


def _ai(text: str) -> _MockAIMessageChunk:
    return _MockAIMessageChunk(content=text)


def _llm(kind: str, **data: Any) -> dict[str, Any]:
    """An event of a language model that is no chat model, inside the chain ``seq``."""
    return stream_event(f"llm_{kind}", "FakeStreamingListLLM", "l", "seq", **data)


def _chat(kind: str, **data: Any) -> dict[str, Any]:
    """An event of a chat model inside the chain ``seq``."""
    return stream_event(f"chat_model_{kind}", "ChatOpenAI", "m", "seq", **data)


def _step(kind: str, name: str, **data: Any) -> dict[str, Any]:
    """An event of another step of the chain ``seq``."""
    return stream_event(f"chain_{kind}", "RunnableLambda", name, "seq", **data)


def _chain(kind: str, **data: Any) -> dict[str, Any]:
    """An event of the chain ``seq`` itself."""
    return stream_event(f"chain_{kind}", "RunnableSequence", "seq", **data)


_REPLY = [stream_event("chat_model_stream", "ChatOpenAI", "m", chunk=_ai("hi!"))]


async def _run(
    bridge: LangChainBridge | AgentRunner,
    text: str = "hi",
    recorder: AgentRecorder | None = None,
    cancel_token: CancelToken | None = None,
) -> list[AgentBridgeEvent]:
    turn = AgentTurnInput.from_text(text)
    recorder = recorder or make_recorder()
    return [event async for event in bridge.invoke(turn, recorder, cancel_token=cancel_token)]


def _spoken(events: list[AgentBridgeEvent]) -> str:
    return "".join(event.text for event in events if event.kind == "text_delta")


class _AinvokeOnly:
    """Not enough: the bridge drives a runnable through ``astream_events``."""

    async def ainvoke(self, *args: Any, **kwargs: Any) -> Any:
        return "ok"


@pytest.mark.parametrize("no_runnable", [None, object(), _AinvokeOnly()])
def test_it_takes_only_a_runnable(no_runnable: Any) -> None:
    with pytest.raises(BridgeInputError):
        LangChainBridge(no_runnable)


# What is spoken


@pytest.mark.parametrize(
    ("events", "spoken", "final"),
    [
        pytest.param(
            [
                _chain("start"),
                _chat("start"),
                _chat("stream", chunk=_ai("hello ")),
                _chat("stream", chunk=_ai("world")),
                _chain("stream", chunk=_ai("hello world")),
                _chat("end", output=_ai("hello world")),
                _chain("end", output="hello world"),
            ],
            "hello world",
            "hello world",
            id="a-chain-repeats-its-chat-model",
        ),
        pytest.param(
            [
                _chain("start"),
                _chat("start"),
                _chat("end", output=_ai("hello world")),
                _chain("stream", chunk=_ai("hello world")),
                _chain("end", output="hello world"),
            ],
            "hello world",
            "hello world",
            id="a-chat-model-that-does-not-stream",
        ),
        pytest.param(
            [
                _chain("start"),
                _chat("start"),
                _chat("stream", chunk=_ai("abc")),
                _step("start", "parser"),
                _step("stream", "parser", chunk="abc"),
                _step("end", "parser", output="abc"),
                _step("start", "upper"),
                _step("stream", "upper", chunk="ABC"),
                _step("end", "upper", output="ABC"),
                _chat("end", output=_ai("abc")),
                _chain("end", output="ABC"),
            ],
            "abc",
            "ABC",
            id="steps-after-a-chat-model-change-only-the-final-text",
        ),
        pytest.param(
            [
                stream_event("chain_start", "RunnableLambda", "seq"),
                stream_event("chain_stream", "RunnableLambda", "seq", chunk="hello "),
                stream_event("chain_stream", "RunnableLambda", "seq", chunk="world"),
                stream_event("chain_end", "RunnableLambda", "seq", output="hello world"),
            ],
            "hello world",
            "hello world",
            id="no-model-at-all",
        ),
        pytest.param(
            [
                _chain("start"),
                _step("start", "f"),
                _step("stream", "f", chunk="a"),
                _step("end", "f", output="a"),
                _step("start", "g"),
                _step("stream", "g", chunk="ab"),
                _step("end", "g", output="ab"),
                _chain("stream", chunk="ab"),
                _chain("end", output="ab"),
            ],
            "ab",
            "ab",
            id="two-steps-and-no-model",
        ),
        pytest.param(
            [
                _chain("start"),
                _llm("start"),
                _llm("stream", chunk=SimpleNamespace(text="hello ")),
                _llm("stream", chunk=SimpleNamespace(text="world")),
                _chain("stream", chunk="hello world"),
                _llm("end", output="hello world"),
                _chain("end", output="hello world"),
            ],
            "hello world",
            "hello world",
            id="a-chain-repeats-its-text-model",
        ),
        pytest.param(
            [
                _chain("start"),
                _llm("start"),
                _llm("end", output={"generations": [[{"text": "hello"}]], "llm_output": None}),
                *(_chain("stream", chunk=letter) for letter in "hello"),
                _chain("end", output="hello"),
            ],
            "hello",
            "hello",
            id="a-text-model-that-does-not-stream",
        ),
        pytest.param(
            [
                _chain("start"),
                _llm("start"),
                _llm("stream", chunk=SimpleNamespace(text="SECRET_TOKEN=abc123")),
                _step("stream", "redactor", chunk="[REDACTED]"),
                _chain("stream", chunk="[REDACTED]"),
                _llm("end", output="SECRET_TOKEN=abc123"),
                _chain("end", output="[REDACTED]"),
            ],
            "[REDACTED]",
            "[REDACTED]",
            id="a-step-redacts-a-text-model",
        ),
        pytest.param(
            [
                _chain("start"),
                _llm("start"),
                _llm("end", output={"generations": [[{"text": "SECRET"}, {"text": "OTHER"}]]}),
                _chain("stream", chunk="[REDACTED]"),
                _chain("end", output="[REDACTED]"),
            ],
            "[REDACTED]",
            "[REDACTED]",
            id="a-step-redacts-a-text-model-that-does-not-stream",
        ),
        pytest.param(
            [["not an event object"], *_REPLY], "hi!", "hi!", id="an-event-that-is-no-object"
        ),
        pytest.param(
            [{**stream_event("chat_model_start", "ChatOpenAI", "x"), "parent_ids": 1}, *_REPLY],
            "hi!",
            "hi!",
            id="an-event-with-bad-parents",
        ),
    ],
)
async def test_a_reply_is_spoken_once(events: list[Any], spoken: str, final: str) -> None:
    """Every run inside a chain streams, and the chain streams their text again.

    A chat model is spoken as it streams. Any other text comes from the chain as a whole.
    """
    bridge = LangChainBridge(_MockRunnable(events))
    journal = InMemoryRingBuffer(capacity=1000)

    result = await _run(bridge, recorder=make_recorder(journal))

    assert _spoken(result) == spoken
    [done] = [event for event in result if event.kind == "done"]
    assert result[-1] is done
    assert done.text == final
    assert _content_of_history_item(bridge._message_history[-1]) == final
    names = [record.name for record in journal.read()]
    assert names[0] == "unit_entered"
    assert names[-1] == "unit_exited"
    assert names.count("unit_entered") == names.count("unit_exited")


@pytest.mark.parametrize(
    ("events", "text", "structured"),
    [
        (
            [
                stream_event("chain_start", "RunnableLambda", "c1"),
                stream_event("chain_stream", "RunnableLambda", "c1", chunk={"answer": 42}),
                stream_event("chain_end", "RunnableLambda", "c1", output={"answer": 42}),
            ],
            "",
            {"answer": 42},
        ),
        # An AgentExecutor ends with {"output": answer}, and streams no text of its model.
        (
            [
                stream_event("chain_start", "AgentExecutor", "agent"),
                stream_event("chat_model_start", "ChatOpenAI", "m", "agent"),
                stream_event("chain_stream", "AgentExecutor", "agent", chunk={"output": "yes"}),
                stream_event("chain_end", "AgentExecutor", "agent", output={"output": "yes"}),
            ],
            "yes",
            {"output": "yes"},
        ),
    ],
)
async def test_a_value_that_is_no_text_is_the_structured_output(
    events: list[Any], text: str, structured: dict[str, Any]
) -> None:
    result = await _run(LangChainBridge(_MockRunnable(events)))

    assert _spoken(result) == ""
    assert result[-1].text == text
    assert result[-1].structured_output == structured


async def test_a_custom_event_is_spoken() -> None:
    """``dispatch_custom_event`` arrives only if no ``include_types`` is asked for."""
    runnable = _MockRunnable(
        [
            stream_event("chain_start", "RunnableLambda", "c1"),
            stream_event("custom_event", "status", "c1", text="thinking..."),
            stream_event("chain_end", "RunnableLambda", "c1", output=None),
        ]
    )

    assert _spoken(await _run(LangChainBridge(runnable))) == "thinking..."

    assert "include_types" not in runnable.invoked_with[1]


async def test_a_cancelled_turn_says_nothing() -> None:
    token = CancelToken()
    token.cancel()
    journal = InMemoryRingBuffer(capacity=1000)
    bridge = LangChainBridge(_MockRunnable(_REPLY))

    events = await _run(bridge, recorder=make_recorder(journal), cancel_token=token)

    assert _spoken(events) == ""
    assert "cancellation_boundary" in [record.name for record in journal.read()]


# Tool calls


async def test_the_chunks_of_a_tool_call_are_recorded() -> None:
    chunk = _MockAIMessageChunk(
        tool_call_chunks=[
            {"name": "weather", "args": None, "id": "c1", "index": 0},
            {"name": None, "args": '{"q":"x"}', "id": "c1", "index": 0},
        ],
    )
    runnable = _MockRunnable([stream_event("chat_model_stream", "ChatOpenAI", "m", chunk=chunk)])
    journal = InMemoryRingBuffer(capacity=1000)

    await _run(LangChainBridge(runnable), recorder=make_recorder(journal))

    phases = [r.data["phase"] for r in journal.read() if r.name == "tool_phase_changed"]
    assert {"start", "delta"} <= set(phases)


async def test_a_tool_call_starts_once_and_keeps_the_id_of_the_model() -> None:
    """The model announces the call, and then the framework starts a run for it."""
    chunk = _MockAIMessageChunk(
        tool_call_chunks=[
            {"name": "get_weather", "args": '{"city":"Tokyo"}', "id": "call-abc", "index": 0},
        ],
    )
    runnable = _MockRunnable(
        [
            stream_event("chat_model_stream", "ChatOpenAI", "m1", chunk=chunk),
            stream_event("tool_start", "get_weather", "tool-run-xyz", input={"city": "Tokyo"}),
            stream_event("tool_end", "get_weather", "tool-run-xyz", output="Sunny."),
        ]
    )

    events = await _run(LangChainBridge(runnable))

    [started] = [event for event in events if event.kind == "tool_started"]
    [result] = [event for event in events if event.kind == "tool_result"]
    assert started.call_id == result.call_id == "call-abc"


# Units and streams are closed


async def test_models_that_run_side_by_side_leave_their_units_in_order() -> None:
    """The recorder is a stack: the model that ends first waits for the one on top of it."""
    runnable = _MockRunnable(
        [
            stream_event("chat_model_start", "ChatA", "a"),
            stream_event("chat_model_start", "ChatB", "b"),
            stream_event("chat_model_stream", "ChatA", "a", chunk=_ai("A")),
            stream_event("chat_model_stream", "ChatB", "b", chunk=_ai("B")),
            stream_event("chat_model_end", "ChatA", "a", output=_ai("A")),
            stream_event("chat_model_end", "ChatB", "b", output=_ai("B")),
        ]
    )
    journal = InMemoryRingBuffer(capacity=1000)

    events = await _run(LangChainBridge(runnable), recorder=make_recorder(journal))

    assert _spoken(events) == "AB"
    records = journal.read()
    assert [record.name for record in records].count("unit_entered") == 3
    left = [record.data["unit_id"] for record in records if record.name == "unit_exited"]
    assert left[:2] == ["model-b", "model-a"]
    assert left[2].startswith("agent-")


async def test_a_timeout_closes_the_open_units() -> None:
    """The runner cancels the bridge and then closes it. Neither raises an ``Exception``."""

    class _HangingRunnable(_MockRunnable):
        async def astream_events(self, input: Any, **kwargs: Any):
            yield _chain("start")
            yield _chat("start")
            await asyncio.Event().wait()

    runner = AgentRunner(LangChainBridge(_HangingRunnable([])), AgentRunnerConfig(timeout=0.05))
    journal = InMemoryRingBuffer(capacity=1000)

    with pytest.raises(AgentTimeoutError):
        await _run(runner, recorder=make_recorder(journal))

    names = [record.name for record in journal.read()]
    assert names.count("unit_entered") == names.count("unit_exited") == 2


async def test_closing_a_turn_closes_the_stream_of_the_runnable() -> None:
    class _Events:
        closed = False

        def __aiter__(self):
            return self

        async def __anext__(self) -> dict[str, Any]:
            return _REPLY[0]

        async def aclose(self) -> None:
            self.closed = True

    events = _Events()
    bridge = LangChainBridge(SimpleNamespace(astream_events=lambda input, **kwargs: events))
    stream = bridge.invoke(AgentTurnInput.from_text("hi"), make_recorder())
    assert (await anext(stream)).text == "hi!"

    await stream.aclose()

    assert events.closed


# The input


async def test_the_context_of_a_turn_joins_the_history_but_not_its_old_messages() -> None:
    """The bridge has its own history, so messages of the caller would come twice."""
    runnable = _MockRunnable([])
    turn = AgentTurnInput.from_text(
        "what time is it?",
        context=[
            {"role": "system", "content": "Caller id: +15551234"},
            {"role": "user", "content": "this should be dropped"},
        ],
    )

    async for _ in LangChainBridge(runnable).invoke(turn, make_recorder()):
        pass

    payload = runnable.invoked_with[0]
    assert payload["input"] == "what time is it?"
    assert [_content_of_history_item(item) for item in payload["history"]] == [
        "Caller id: +15551234"
    ]


async def test_a_runnable_gets_its_history_as_a_key() -> None:
    runnable = _MockRunnable(_REPLY)
    bridge = LangChainBridge(runnable)

    await _run(bridge, "hello")
    await _run(bridge, "again")

    payload = runnable.invoked_with[0]
    assert payload["input"] == "again"
    assert [_content_of_history_item(item) for item in payload["history"]] == ["hello", "hi!"]


async def test_a_bare_model_gets_messages_that_end_with_the_turn() -> None:
    """It would refuse a dict."""
    runnable = _MockRunnable(_REPLY)
    bridge = LangChainBridge(runnable, messages_input=True)

    await _run(bridge, "first")
    await _run(bridge, "second")

    payload = runnable.invoked_with[0]
    assert isinstance(payload, list)
    assert [_content_of_history_item(item) for item in payload] == ["first", "hi!", "second"]
    assert _role_of_msg(payload[-1]) in ("user", "human")
