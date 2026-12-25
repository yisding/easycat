"""Reading an agent's stream stops at once when the caller interrupts."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from easycat.agents._cancellation import until_cancelled
from easycat.cancel import CancelToken


class _Source:
    """Yield the items, then wait for a step that never ends."""

    def __init__(self, *items: str) -> None:
        self._items = items
        self.waiting = asyncio.Event()
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[str]:
        try:
            for item in self._items:
                yield item
            self.waiting.set()
            await asyncio.Event().wait()
        finally:
            self.closed = True


async def _ended(*items: str) -> AsyncIterator[str]:
    for item in items:
        yield item


@pytest.mark.parametrize("token", [None, CancelToken()], ids=["no token", "token"])
async def test_a_source_that_ends_yields_everything(token: CancelToken | None) -> None:
    assert [item async for item in until_cancelled(_ended("a", "b"), token)] == ["a", "b"]


@pytest.mark.parametrize("token", [None, CancelToken()], ids=["no token", "token"])
async def test_a_consumer_that_stops_early_closes_the_source(token: CancelToken | None) -> None:
    source = _Source("a")
    stream = until_cancelled(source, token)

    assert await anext(stream) == "a"
    await asyncio.wait_for(stream.aclose(), timeout=2)

    assert source.closed


async def test_a_cancel_ends_an_idle_read_and_closes_the_source() -> None:
    source = _Source("a")
    token = CancelToken()
    stream = until_cancelled(source, token)
    assert await anext(stream) == "a"
    pending = asyncio.create_task(anext(stream, "ended"))
    await source.waiting.wait()

    token.cancel()

    assert await asyncio.wait_for(pending, timeout=2) == "ended"
    assert source.closed


async def test_a_hard_cancel_during_a_read_closes_the_source() -> None:
    source = _Source()
    pending = asyncio.create_task(anext(until_cancelled(source, CancelToken())))
    await source.waiting.wait()

    pending.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(pending, timeout=2)
    assert source.closed


async def test_an_item_that_arrives_with_the_cancel_is_dropped() -> None:
    token = CancelToken()

    async def source() -> AsyncIterator[str]:
        token.cancel()
        yield "too late"

    assert [item async for item in until_cancelled(source(), token)] == []


async def test_reading_goes_on_after_the_cancel_while_a_tool_owes_its_result() -> None:
    token = CancelToken()
    pending = {"call-1"}
    items = []

    stream = until_cancelled(
        _ended("tool", "result", "text"), token, keep_reading=lambda: bool(pending)
    )
    async for item in stream:
        items.append(item)
        token.cancel()
        if item == "result":
            pending.clear()

    assert items == ["tool", "result"]
