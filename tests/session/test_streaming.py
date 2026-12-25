"""``consume_agent_stream``: from the events of an agent to the queue of the TTS."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock

import pytest

from easycat.agents.base import AgentBridgeEvent
from easycat.cancel import CancelToken
from easycat.events import AgentDelta
from easycat.session._streaming import AgentStreamResult, consume_agent_stream
from easycat.session._turn_context import TurnContext
from easycat.tts.input import TTSInput

_Queue = asyncio.Queue[TTSInput | None]


async def _consume(
    *events: AgentBridgeEvent,
    queue: _Queue,
    stream_factory: Callable[[], AsyncIterator[AgentBridgeEvent]] | None = None,
    cancel_token: CancelToken | None = None,
    prepare: Callable[..., TTSInput] = lambda text, **_: TTSInput(text=text),
    emit: Callable[[Any], Awaitable[None]] | None = None,
    **options: Any,
) -> AgentStreamResult:
    """Consume an agent stream of ``events`` into ``queue``."""

    async def stream() -> AsyncIterator[AgentBridgeEvent]:
        for event in events:
            yield event

    cancel_token = cancel_token or CancelToken()
    return await consume_agent_stream(
        stream_factory or stream,
        cancel_token=cancel_token,
        tts_queue=queue,
        emit=emit or AsyncMock(),
        prepare_tts_payload=prepare,
        strip_md=False,
        turn=TurnContext(turn_id="turn-1", cancel_token=cancel_token),
        **options,
    )


def _delta(text: str) -> AgentBridgeEvent:
    return AgentBridgeEvent(kind="text_delta", text=text)


def _done(text: str = "") -> AgentBridgeEvent:
    return AgentBridgeEvent(kind="done", text=text)


# ── An agent may replace text that it has sent ───────────────────


async def test_a_replacement_changes_text_that_is_not_spoken_yet() -> None:
    queue = _Queue()
    emit = AsyncMock()

    result = await _consume(
        AgentBridgeEvent(kind="text_replace", text="stale fragment", part_index=0),
        AgentBridgeEvent(kind="text_replace", text="Correct sentence.", part_index=0),
        _done("Correct sentence."),
        queue=queue,
        emit=emit,
    )

    assert result.text == "Correct sentence."
    first = await queue.get()
    assert first is not None and first.text == "Correct sentence."
    assert await queue.get() is None
    deltas = [call.args[0] for call in emit.await_args_list]
    assert all(isinstance(event, AgentDelta) for event in deltas)
    assert [(event.text, event.part_index, event.replacement) for event in deltas] == [
        ("stale fragment", 0, True),
        ("Correct sentence.", 0, True),
    ]


async def test_a_replacement_of_spoken_text_silences_the_turn() -> None:
    queue = _Queue()
    cutoff = AsyncMock()

    result = await _consume(
        AgentBridgeEvent(kind="text_replace", text="Stale sentence.", part_index=0),
        AgentBridgeEvent(kind="text_replace", text="Correct sentence.", part_index=0),
        _done("Correct sentence."),
        queue=queue,
        on_tts_replacement_conflict=cutoff,
    )

    assert result.text == "Correct sentence."
    cutoff.assert_awaited_once_with()
    assert await queue.get() is None
    assert queue.empty()


# ── The gate that keeps the first audio back until the handlers ran


async def test_the_gate_opens_after_the_handlers_of_the_first_spoken_delta() -> None:
    second_handler_started = asyncio.Event()
    release_second_handler = asyncio.Event()
    delta_count = 0

    async def emit(event: object) -> None:
        nonlocal delta_count
        if not isinstance(event, AgentDelta):
            return
        delta_count += 1
        if delta_count == 2:
            second_handler_started.set()
            await release_second_handler.wait()

    queue = _Queue()
    gate: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(
        _consume(
            _delta("Hello world"),
            _delta("."),
            _done("Hello world."),
            queue=queue,
            emit=emit,
            first_tts_payload_ready=gate,
        )
    )

    await asyncio.wait_for(second_handler_started.wait(), timeout=0.5)
    assert queue.qsize() == 1
    assert not gate.done()

    release_second_handler.set()
    result = await asyncio.wait_for(task, timeout=0.5)

    assert result.error is None
    assert gate.result() is True


async def test_the_gate_is_refused_when_the_text_cannot_be_prepared() -> None:
    def fail(text: str, **_: object) -> TTSInput:
        raise RuntimeError(f"cannot prepare {text!r}")

    queue = _Queue()
    gate: asyncio.Future[bool] = asyncio.get_running_loop().create_future()

    result = await asyncio.wait_for(
        _consume(_delta("Hello world."), queue=queue, prepare=fail, first_tts_payload_ready=gate),
        timeout=0.5,
    )

    assert isinstance(result.error, RuntimeError)
    assert gate.result() is False
    assert queue.get_nowait() is None


# ── The end of the stream, and cancellation ──────────────────────


async def test_a_cancelled_stream_still_returns_its_last_event() -> None:
    cancel_token = CancelToken()
    cancel_token.cancel()

    result = await _consume(
        AgentBridgeEvent(kind="done", text="final text", structured_output={"answer": 42}),
        queue=_Queue(),
        cancel_token=cancel_token,
    )

    assert result.interrupted is True
    assert result.text == "final text"
    assert result.structured_output == {"answer": 42}


async def test_a_full_queue_makes_the_agent_wait() -> None:
    sentence = "Hello world. "
    queue = _Queue(maxsize=1)
    sentences = [_delta(sentence)] * 5
    producer = asyncio.create_task(_consume(*sentences, _done(), queue=queue))

    await asyncio.sleep(0.02)
    assert not producer.done()

    spoken = []
    while (payload := await queue.get()) is not None:
        spoken.append(payload.text)
    result = await producer
    assert result.error is None
    assert spoken == [sentence] * 5


async def test_the_stop_sentinel_is_dropped_when_nobody_reads_the_queue() -> None:
    cancel_token = CancelToken()
    cancel_token.cancel()
    queue = _Queue(maxsize=1)
    queue.put_nowait(TTSInput(text="already here"))

    result = await asyncio.wait_for(
        _consume(_done("final"), queue=queue, cancel_token=cancel_token), timeout=2.0
    )

    assert result.interrupted is True


async def test_the_stop_sentinel_waits_for_a_consumer_that_is_alive() -> None:
    cancel_token = CancelToken()
    cancel_token.cancel()
    queue = _Queue(maxsize=1)
    queue.put_nowait(TTSInput(text="already here"))
    producer = asyncio.create_task(
        _consume(
            _done("final"), queue=queue, cancel_token=cancel_token, consumer_gone=lambda: False
        )
    )

    await asyncio.sleep(0.05)
    assert not producer.done()
    assert await queue.get() is not None

    result = await asyncio.wait_for(producer, timeout=2.0)
    assert result.interrupted is True
    assert await asyncio.wait_for(queue.get(), timeout=1.0) is None


class _StreamThatClosesSlowly:
    """An empty agent stream whose ``aclose()`` never returns by itself."""

    def __aiter__(self) -> _StreamThatClosesSlowly:
        return self

    async def __anext__(self) -> AgentBridgeEvent:
        raise StopAsyncIteration

    async def aclose(self) -> None:
        await asyncio.Event().wait()


async def _finished_reply() -> AsyncIterator[AgentBridgeEvent]:
    yield _done()


async def _reply_with_unsent_text() -> AsyncIterator[AgentBridgeEvent]:
    yield _delta("Hello")


def _start_producer_on_a_full_queue(
    stream_factory: Callable[[], AsyncIterator[AgentBridgeEvent]],
) -> tuple[asyncio.Task[AgentStreamResult], _Queue]:
    queue = _Queue(maxsize=1)
    queue.put_nowait(TTSInput(text="already here"))
    producer = asyncio.create_task(
        _consume(queue=queue, stream_factory=stream_factory, consumer_gone=lambda: False)
    )
    return producer, queue


@pytest.mark.parametrize(
    "stream_factory",
    [_finished_reply, _reply_with_unsent_text, _StreamThatClosesSlowly],
    ids=["waiting to send the sentinel", "sending the last text", "closing the stream"],
)
async def test_a_cancel_while_finishing_still_stops_the_consumer(
    stream_factory: Callable[[], AsyncIterator[AgentBridgeEvent]],
) -> None:
    """The agent timeout cancels only the producer, at any point of its cleanup.

    The TTS consumer is still reading, and waits forever if it never gets the sentinel.
    """
    producer, queue = _start_producer_on_a_full_queue(stream_factory)
    await asyncio.sleep(0.02)
    assert not producer.done()

    producer.cancel()

    first = await asyncio.wait_for(queue.get(), timeout=1.0)
    assert first is not None and first.text == "already here"
    assert await asyncio.wait_for(queue.get(), timeout=1.0) is None
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(producer, timeout=1.0)


async def test_a_second_cancel_does_not_wait_for_the_consumer() -> None:
    """Tearing down the turn must not wait until the current sentence is spoken."""
    producer, _queue = _start_producer_on_a_full_queue(_finished_reply)
    await asyncio.sleep(0.02)
    producer.cancel()
    await asyncio.sleep(0.02)
    assert not producer.done()

    producer.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(producer, timeout=1.0)
