"""Enter starts the caller's turn, and Enter ends it."""

from __future__ import annotations

import asyncio
import io
import os
import sys

import pytest

from easycat.session.push_to_talk import run_stdin_push_to_talk


class _Session:
    def __init__(self) -> None:
        self.actions: list[str] = []

    async def start_turn(self) -> None:
        self.actions.append("start")

    async def end_turn(self) -> None:
        self.actions.append("end")


async def test_every_enter_starts_or_ends_a_turn_until_stdin_closes() -> None:
    session, output = _Session(), []

    await asyncio.wait_for(
        run_stdin_push_to_talk(
            session, input_stream=io.StringIO("\n\n\n"), print_fn=output.append
        ),
        timeout=1,
    )

    assert session.actions == ["start", "end", "start"]
    assert output[2:] == [
        "  [turn started - speak now]",
        "  [turn ended - agent is replying]",
        "  [turn started - speak now]",
        "  [stdin closed - exiting]",
    ]


@pytest.mark.skipif(sys.platform == "win32", reason="add_reader is a Unix path")
async def test_ctrl_c_leaves_stdin_to_others(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = asyncio.get_running_loop()
    removed: list[int] = []
    remove_reader = loop.remove_reader

    def record(fd: int) -> bool:
        removed.append(fd)
        return remove_reader(fd)

    monkeypatch.setattr(loop, "remove_reader", record)
    read_fd, write_fd = os.pipe()
    try:
        with os.fdopen(read_fd) as stream:
            task = asyncio.create_task(run_stdin_push_to_talk(_Session(), input_stream=stream))
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    finally:
        os.close(write_fd)

    assert removed == [read_fd]
