"""Stop reading an agent's stream as soon as the caller interrupts."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from typing import Any, TypeVar

from easycat._internal.concurrency import aclose_quietly
from easycat.cancel import CancelToken

T = TypeVar("T")


async def until_cancelled(
    source: AsyncIterator[T],
    cancel_token: CancelToken | None,
    *,
    keep_reading: Callable[[], bool] = lambda: False,
) -> AsyncGenerator[T, None]:
    """Yield from ``source`` until it ends or ``cancel_token`` fires.

    A plain ``async for`` sees a cancel only when the next item arrives, and a slow
    step can hold that back until its work is done. So each read races the token. An
    item that arrives together with the cancel is dropped, except while
    ``keep_reading()`` is true: a tool that has started still owes its result.

    Both reasons end the loop the same way, so ask the token which one it was. A
    source that has not ended is closed, also when the consumer stops early.
    """
    iterator = source.__aiter__()
    exhausted = False
    cancel_wait: asyncio.Task[None] | None = None
    next_item: asyncio.Future[Any] | None = None
    try:
        if cancel_token is None:
            async for item in iterator:
                yield item
            exhausted = True
            return
        cancel_wait = asyncio.create_task(cancel_token.wait(), name="easycat-agent-stream-cancel")
        while not cancel_token.is_cancelled or keep_reading():
            next_item = asyncio.ensure_future(iterator.__anext__())
            await asyncio.wait((next_item, cancel_wait), return_when=asyncio.FIRST_COMPLETED)
            if cancel_token.is_cancelled and not keep_reading():
                return
            try:
                item = await next_item
            except StopAsyncIteration:
                exhausted = True
                return
            next_item = None
            yield item
    finally:
        # An iterator cannot be closed while one of its reads is still running.
        for task in (next_item, cancel_wait):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration, Exception):
                    await task
        if not exhausted:
            await aclose_quietly(iterator)
