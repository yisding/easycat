"""Push-to-talk on the keyboard: Enter starts the caller's turn, and Enter ends it.

``app.run("local")`` uses it when ``turn_taking`` asks for ``TurnMode.PUSH_TO_TALK``.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol, TextIO

from easycat._internal.terminal_input import create_line_reader


class PushToTalkSession(Protocol):
    """Subset of :class:`easycat.Session` used by push-to-talk controls."""

    async def start_turn(self) -> None: ...

    async def end_turn(self) -> None: ...


@dataclass(slots=True)
class _PushToTalkController:
    session: PushToTalkSession
    print_fn: Callable[[str], None]
    speaking: bool = False

    async def toggle(self) -> None:
        if self.speaking:
            await self.session.end_turn()
            self.print_fn("  [turn ended - agent is replying]")
        else:
            await self.session.start_turn()
            self.print_fn("  [turn started - speak now]")
        self.speaking = not self.speaking


async def run_stdin_push_to_talk(
    session: PushToTalkSession,
    *,
    input_stream: TextIO | None = None,
    print_fn: Callable[[str], None] = print,
) -> None:
    """Toggle ``session.start_turn()`` / ``end_turn()`` on each Enter press.

    Unix TTYs use ``loop.add_reader`` so Ctrl-C can stop cleanly without a
    blocked input thread. Windows and non-selectable stdin fall back to a
    daemon reader thread; EOF exits the loop instead of spinning.
    """
    input_stream = input_stream or sys.stdin
    print_fn("\nPress Enter to START speaking, Enter again to END the turn.")
    print_fn("Press Ctrl+C to quit.\n")

    reader = create_line_reader(input_stream, asyncio.get_running_loop())
    controller = _PushToTalkController(session, print_fn)
    try:
        while await reader.read():
            await controller.toggle()
        print_fn("  [stdin closed - exiting]")
    finally:
        reader.close()


__all__ = ["PushToTalkSession", "run_stdin_push_to_talk"]
