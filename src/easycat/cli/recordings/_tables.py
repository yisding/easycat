"""How the commands lay out their tables."""

from __future__ import annotations

from rich.console import Console
from rich.table import Table

from easycat.cli._output import stdout_console

# (column, key in the ``milestones`` of a turn). These follow one another, from the end
# of the caller's sentence to the first sound of the answer. The last one is the total.
CRITICAL_PATH: tuple[tuple[str, str], ...] = (
    ("vad->stt", "vad_endpoint_to_stt_final_ms"),
    ("stt->req", "stt_final_to_agent_request_ms"),
    ("req->token", "agent_request_to_first_token_ms"),
    ("token->tts", "agent_first_token_to_tts_first_byte_ms"),
    ("vad->tts", "vad_endpoint_to_tts_first_byte_ms"),
)
# How long the bot kept talking after the caller interrupted it.
BARGE_IN = ("barge-in", "user_speech_start_to_bot_stopped_ms")


def milliseconds(value: object) -> str:
    return f"{value:.1f}" if isinstance(value, int | float) else "-"


def plain_table(title: str | None = None) -> Table:
    """Make a table without borders, whose rows still make sense after a copy or a ``grep``."""
    return Table(title=title, title_justify="left", header_style="bold", box=None, padding=(0, 1))


def print_table(table: Table, *, width: int = 120) -> None:
    """Print ``table`` with at least ``width`` columns, however narrow the terminal is.

    ``stdout_console`` would cut a long path off, and a cut path cannot be copied.
    """
    Console(
        file=stdout_console.file,
        force_terminal=stdout_console.is_terminal,
        no_color=stdout_console.no_color,
        width=max(stdout_console.width, width),
    ).print(table)
