"""``easycat list`` finds the recordings on this computer."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.markup import escape

from easycat._internal.env import data_root
from easycat.bundles.bundle import discover_bundles_with_status
from easycat.cli._output import JsonOutput, emit_json, stderr_console
from easycat.cli.recordings._tables import plain_table, print_table


def list_recordings(
    path: Annotated[
        Path | None,
        typer.Option("--path", help="Folder to look in, instead of .easycat."),
    ] = None,
    json_output: JsonOutput = False,
) -> None:
    """List the recorded calls on this computer.

    It finds what your bot wrote to .easycat: the journals of debug="full", the bundles of
    record_to=, and what a crashed call left behind.
    """
    folder = data_root(path)
    recordings = _find(folder)
    if json_output:
        emit_json("list", folder=str(folder), recordings=recordings)
    elif recordings:
        _print(recordings)
    else:
        stderr_console.print(
            f"No recordings in [cyan]{escape(str(folder))}[/]. "
            'Give your VoiceApp debug="full" to record every call, '
            "or make one now with [cyan]easycat demo[/]."
        )


def _find(folder: Path) -> list[dict[str, Any]]:
    recordings = []
    for path, status in discover_bundles_with_status(str(folder)):
        try:
            stat = path.stat()
        except OSError:
            continue  # A running bot can move or delete a file while we look.
        recordings.append(
            {
                "path": str(path),
                "size_bytes": stat.st_size,
                "mtime": stat.st_mtime,
                "status": status,
            }
        )
    return recordings


def _print(recordings: list[dict[str, Any]]) -> None:
    table = plain_table()
    for column in ("path", "size", "modified", "status"):
        table.add_column(column, no_wrap=True, justify="right" if column == "size" else "left")
    for recording in recordings:
        status = escape(recording["status"])
        table.add_row(
            escape(recording["path"]),
            _format_size(recording["size_bytes"]),
            datetime.fromtimestamp(recording["mtime"], tz=UTC).strftime("%Y-%m-%d %H:%M:%SZ"),
            f"[red]{status}[/]" if status.startswith("crashed") else status,
        )
    longest = max(len(r["path"]) + len(r["status"]) for r in recordings)
    print_table(table, width=longest + 40)


def _format_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes}B"
    if size_bytes < 1024**2:
        return f"{size_bytes / 1024:.1f}KB"
    if size_bytes < 1024**3:
        return f"{size_bytes / 1024**2:.1f}MB"
    return f"{size_bytes / 1024**3:.1f}GB"
