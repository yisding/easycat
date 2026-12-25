"""``easycat replay`` — read a debug bundle or SQLite journal back in order."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import typer
from rich.markup import escape
from rich.table import Table

from easycat.bundles.turn_timeline import safe_turn_id
from easycat.cli._errors import cli_command
from easycat.cli._output import (
    emit_command_error,
    emit_json,
    json_envelope,
    stderr_console,
    stdout_console,
)
from easycat.cli.debug._common import _load_bundle_or_journal


@cli_command("replay")
def replay_bundle(
    bundle_path: Path = typer.Argument(
        ...,
        help=(
            "Path to a ZIP bundle archive (``.zip``, ``.bundle``, or "
            "``.easycat-bundle``) or a ``.sqlite`` journal."
        ),
    ),
    from_sequence: int | None = typer.Option(
        None,
        "--from-sequence",
        help="Start at this journal sequence.",
    ),
    to_sequence: int | None = typer.Option(
        None,
        "--to-sequence",
        help="Stop after this journal sequence.",
    ),
    turn: str | None = typer.Option(
        None,
        "--turn",
        help=(
            "Read from the first to the last journal sequence of one turn id "
            "(overrides --from-sequence/--to-sequence)."
        ),
    ),
    stage: list[str] | None = typer.Option(
        None,
        "--stage",
        help="Keep only records of this stage; may be repeated.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable output."),
) -> None:
    """Read a recording back in order and count its records, or "frames".

    It runs nothing: no provider, model, or tool is called, and no audio is
    played.
    """
    bundle = _load_bundle_or_journal(bundle_path, command="replay", json_output=json_output)
    if turn is not None:
        turn_id = safe_turn_id(turn)
        if turn_id is None:
            emit_command_error(
                "replay",
                f"Invalid turn id: {turn!r}.",
                json_output=json_output,
                exit_code=2,
                path=str(bundle_path),
            )
            raise typer.Exit(2)
        sequences = [
            r["sequence"]
            for r in bundle.filter_by_turn(turn_id)
            if isinstance(r.get("sequence"), int)
        ]
        if not sequences:
            emit_command_error(
                "replay",
                f"No journal records found for turn {turn_id!r}.",
                json_output=json_output,
                exit_code=5,
                path=str(bundle_path),
            )
            raise typer.Exit(5)
        from_sequence = min(sequences)
        to_sequence = max(sequences)

    frames = bundle.replay(from_sequence=from_sequence, to_sequence=to_sequence, stages=stage)
    stages = sorted({frame.stage for frame in frames if frame.stage})
    if json_output:
        summary: dict[str, Any] = {
            "path": str(bundle_path),
            "frames": len(frames),
            "stages": stages,
            "from_sequence": from_sequence,
            "to_sequence": to_sequence,
            "stage_filter": stage or [],
        }
        emit_json(json_envelope("replay", **summary))
        raise typer.Exit(0)

    stderr_console.print(f"[bold]Replay[/] [cyan]{escape(str(bundle_path))}[/]")
    stderr_console.print()
    table = Table(show_header=False, box=None, padding=(0, 1))
    table.add_column(style="bold", no_wrap=True)
    table.add_column()
    table.add_row("frames", str(len(frames)))
    table.add_row("stages", escape(", ".join(stages)) if stages else "[dim](none)[/]")
    stdout_console.print(table)
