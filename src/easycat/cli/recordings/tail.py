"""``easycat tail`` prints the records of a call while it goes on."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.markup import escape

from easycat.bundles.serialize import record_to_dict
from easycat.cli._errors import CommandError
from easycat.cli._output import stderr_console, stdout_console
from easycat.cli.recordings._records import detail_of, stage_of, without_words
from easycat.errors import EASYCAT_E404
from easycat.journal.codec import JournalVersionError
from easycat.journal.views import ReadonlySqliteJournal

_POLL_S = 0.25
# A session makes the file first and the ``journal`` table a moment later.
_TABLE_WAIT_S = 5.0


def tail(
    path: Annotated[
        Path,
        typer.Argument(
            metavar="PATH",
            help="The .sqlite journal of a running call, from .easycat/journals.",
            show_default=False,
        ),
    ],
    from_sequence: Annotated[
        int | None,
        typer.Option(
            "--from-sequence", help="Start at this record. 0 prints the whole call so far."
        ),
    ] = None,
    errors_only: Annotated[
        bool, typer.Option("--errors", help="Print only records that have an error.")
    ] = False,
    turn: Annotated[str | None, typer.Option("--turn", help="Print only this turn id.")] = None,
    json_output: Annotated[
        bool, typer.Option("--json", help="Print one JSON object on each line.")
    ] = False,
) -> None:
    """Follow a call while it goes on. Ctrl+C stops it.

    It prints a line for each new record, and hides what was said. The bot needs debug="full".
    """
    if path.suffix != ".sqlite":
        raise CommandError(
            "Only the .sqlite journal of a running call can grow. "
            "For a bundle, use 'easycat show PATH' or 'easycat grep PATH'.",
            path=str(path),
        )
    if not path.exists():
        raise CommandError(f"No such journal: {path}", exit_code=5, path=str(path))
    if not json_output:
        stderr_console.print(f"[bold]Following[/] [cyan]{escape(str(path))}[/]")
    turns_with_audio = set()
    for record in _follow(path, from_sequence):
        turn_id = record["turn_id"]
        if (errors_only and not record["error"]) or (turn is not None and turn_id != turn):
            continue
        # The first sound of an answer is what the caller waited for, so its line says so.
        first_audio = record["name"] == "tts_frame" and turn_id not in turns_with_audio
        if first_audio:
            turns_with_audio.add(turn_id)
        shown = without_words(record)
        line = json.dumps(shown) if json_output else _line(shown, first_audio=first_audio)
        stdout_console.file.write(line + "\n")  # Rich would wrap a long line.
        stdout_console.file.flush()


def _follow(path: Path, start: int | None) -> Iterator[dict[str, Any]]:
    """Yield each record from ``start`` on, or each new one, as the session writes it."""
    journal = ReadonlySqliteJournal(path)
    no_table_since: float | None = None
    while True:
        try:
            if start is None:
                start = journal.latest_sequence + 1
            for record in journal.read(start=start):
                start = record.sequence + 1
                yield record_to_dict(record)
            no_table_since = None
        except JournalVersionError as error:
            raise CommandError(str(error), exit_code=5, path=str(path)) from error
        except sqlite3.OperationalError as error:
            # The session has the file locked, or has only just made it. Try again.
            if "no such table" in str(error):
                start = start or 0
                no_table_since = no_table_since or time.monotonic()
                if time.monotonic() - no_table_since > _TABLE_WAIT_S:
                    raise _not_a_journal(path, error) from error
        except sqlite3.DatabaseError as error:
            raise _not_a_journal(path, error) from error
        time.sleep(_POLL_S)


def _not_a_journal(path: Path, error: Exception) -> Exception:
    return EASYCAT_E404(path=str(path), detail=str(error))


def _line(record: Mapping[str, Any], *, first_audio: bool) -> str:
    parts = [
        f"[{record['sequence']}]",
        f"turn={record['turn_id'] or '-'}",
        f"name={record['name'] or '-'}",
        f"stage={stage_of(record) or '-'}",
        detail_of(record),
        "milestone=tts_first_byte" if first_audio else "",
        _audio_bar(record),
    ]
    return " ".join(part for part in parts if part)


def _audio_bar(record: Mapping[str, Any]) -> str:
    """Draw one block for each kilobyte of audio, to see at a glance that sound keeps coming."""
    audio_bytes = record["data"].get("audio_bytes")
    if not isinstance(audio_bytes, int) or audio_bytes <= 0:
        return ""
    return f"audio={audio_bytes}B {'▮' * min(20, max(1, audio_bytes // 1024))}"
