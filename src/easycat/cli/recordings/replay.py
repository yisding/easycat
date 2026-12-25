"""``easycat replay`` reads a recording back in order. It runs nothing."""

from __future__ import annotations

from typing import Annotated

import typer
from rich.markup import escape

from easycat.bundles.bundle import RunBundle
from easycat.bundles.turn_timeline import safe_turn_id
from easycat.cli._errors import CommandError
from easycat.cli._output import JsonOutput, emit_json, stderr_console, stdout_console
from easycat.cli.recordings._recording import RecordingPath, open_recording
from easycat.cli.recordings._tables import plain_table


def replay(
    path: RecordingPath,
    from_sequence: Annotated[
        int | None, typer.Option("--from-sequence", help="Start at this record.")
    ] = None,
    to_sequence: Annotated[
        int | None, typer.Option("--to-sequence", help="Stop after this record.")
    ] = None,
    turn: Annotated[
        str | None,
        typer.Option(
            "--turn", help="Read this turn id, instead of --from-sequence to --to-sequence."
        ),
    ] = None,
    stage: Annotated[
        list[str] | None,
        typer.Option("--stage", help="Read only this stage. You can repeat it."),
    ] = None,
    json_output: JsonOutput = False,
) -> None:
    """Read the records of a call back in order, and count them.

    It checks that a recording is whole. No provider, model or tool runs, and no audio plays.
    """
    recording = open_recording(path)
    if turn is not None:
        from_sequence, to_sequence = _turn_bounds(recording, turn, path=str(path))
    frames = recording.replay(from_sequence=from_sequence, to_sequence=to_sequence, stages=stage)
    stages = sorted({frame.stage for frame in frames if frame.stage})
    if json_output:
        emit_json(
            "replay",
            path=str(path),
            frames=len(frames),
            stages=stages,
            from_sequence=from_sequence,
            to_sequence=to_sequence,
            stage_filter=stage or [],
        )
        return

    stderr_console.print(f"[bold]Replay[/] [cyan]{escape(str(path))}[/]\n")
    table = plain_table()
    table.show_header = False
    table.add_column(style="bold", no_wrap=True)
    table.add_column()
    table.add_row("frames", str(len(frames)))
    table.add_row("stages", escape(", ".join(stages)) or "(none)")
    stdout_console.print(table)


def _turn_bounds(recording: RunBundle, turn: str, *, path: str) -> tuple[int, int]:
    """Return the first and the last sequence of a turn."""
    turn_id = safe_turn_id(turn)
    if turn_id is None:
        raise CommandError(f"Invalid turn id: {turn!r}.", path=path)
    sequences = [
        record["sequence"]
        for record in recording.filter_by_turn(turn_id)
        if isinstance(record.get("sequence"), int)
    ]
    if not sequences:
        raise CommandError(f"This recording has no turn {turn_id!r}.", exit_code=5, path=path)
    return min(sequences), max(sequences)
