"""What ``VoiceApp.run`` prints and reads in a terminal.

The startup banner and the live transcript go to stderr. A text chat reads stdin and
answers on stdout.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from typing import TYPE_CHECKING, Literal

from easycat._internal.console import feedback_console
from easycat._internal.env import is_truthy
from easycat._internal.logging import (
    _resolve_easycat_log_level,
    enable_console_logging,
    set_easycat_log_level,
)
from easycat._internal.terminal_input import create_line_reader
from easycat.events import AgentFinal, BotStoppedSpeaking, Interruption, STTFinal, TurnStarted

if TYPE_CHECKING:
    from easycat.session import Session

logger = logging.getLogger(__name__)

#: Whether ``run`` prints what is said: ``"auto"`` does in an interactive terminal.
Feedback = Literal["auto", "on", "off"]


def say(text: str) -> None:
    """Print one status line to stderr, exactly as given."""
    feedback_console.print(text, markup=False, highlight=False, soft_wrap=True)


def show_logs() -> None:
    """Print EasyCat's warnings, or what ``EASYCAT_LOG_LEVEL`` asks for.

    A program that has set up logging already keeps its own output.
    """
    level = _resolve_easycat_log_level(default=logging.WARNING)
    if logging.getLogger().handlers:
        set_easycat_log_level(level)
    else:
        enable_console_logging(level)


def is_quiet() -> bool:
    """Whether ``EASYCAT_QUIET`` asks for no status lines at all."""
    return is_truthy(os.getenv("EASYCAT_QUIET"))


def wants_transcript(feedback: Feedback) -> bool:
    """Decide whether to print the live transcript."""
    if feedback not in ("auto", "on", "off"):
        raise ValueError(f"Unknown feedback mode: {feedback!r}. Use 'auto', 'on', or 'off'.")
    if is_quiet() or feedback == "off":
        return False
    return feedback == "on" or (sys.stderr.isatty() and not os.getenv("PYTEST_CURRENT_TEST"))


def print_transcript(session: Session) -> None:
    """Print what is heard and said in ``session`` while it runs."""
    session.on(TurnStarted, lambda _: say("\U0001f3a4 Listening\u2026"))
    session.on(STTFinal, lambda event: say(f"\U0001f4dd You: {event.text}"))
    session.on(AgentFinal, lambda event: say(f"\U0001f916 Assistant: {event.text}"))
    session.on(BotStoppedSpeaking, lambda _: say("\u2705 Your turn \u2014 you can speak now."))
    session.on(Interruption, lambda _: say("\u26a1 Interruption detected."))


async def chat(session: Session, *, greeting: str | None = None) -> None:
    """Type to the bot and read its answers, until an empty line or the end of the input.

    Somebody who types can try again after a failed answer. With input from a file or a
    pipe the error ends the program, so that a script notices it.
    """
    stdin = sys.stdin
    reader = create_line_reader(stdin, asyncio.get_running_loop())
    show_prompts = stdin.isatty()
    if greeting:
        _print_answer(greeting, show_prompts)
    try:
        while True:
            if show_prompts:
                print("you: ", end="", flush=True)
            line = await reader.read_line()
            if not (line and line.strip()):
                return
            try:
                answer = await session.send_text(line)
            except Exception as exc:
                if not show_prompts:
                    raise
                say(f"The bot could not answer. {type(exc).__name__}: {exc}")
                logger.debug("The agent failed", exc_info=True)
                continue
            _print_answer(answer, show_prompts)
    finally:
        reader.close()


def _print_answer(text: str, show_prompts: bool) -> None:
    print(f"bot: {text}" if show_prompts else text, flush=True)
