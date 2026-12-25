"""``easycat diff`` compares two recordings, turn by turn."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import typer
from rich.markup import escape
from rich.table import Table

from easycat.bundles.turn_diff import diff_bundles
from easycat.cli._output import JsonOutput, emit_json, stderr_console, stdout_console, warn
from easycat.cli.recordings._recording import open_recording
from easycat.cli.recordings._tables import (
    BARGE_IN,
    CRITICAL_PATH,
    milliseconds,
    plain_table,
    print_table,
)
from easycat.redaction import REDACTED_TRANSCRIPT


def diff(
    path_a: Annotated[
        Path, typer.Argument(metavar="BEFORE", help="The older recording.", show_default=False)
    ],
    path_b: Annotated[
        Path, typer.Argument(metavar="AFTER", help="The newer recording.", show_default=False)
    ],
    turn: Annotated[
        int | None,
        typer.Option("--turn", help="Compare only this turn. The first one is 0.", min=0),
    ] = None,
    json_output: JsonOutput = False,
) -> None:
    """Compare two calls: what got slower, and where words changed.

    The first turn of one is compared with the first turn of the other, and so on. A step has
    regressed when it takes over 10% and over 5 ms longer. What was said is not printed.
    """
    result = _without_words(
        diff_bundles(
            list(open_recording(path_a).records()), list(open_recording(path_b).records())
        )
    )
    turns = [cell for cell in result["turns"] if turn is None or cell["index"] == turn]
    if json_output:
        emit_json("diff", a=str(path_a), b=str(path_b), turns=turns, summary=result["summary"])
        return

    stderr_console.print(
        f"[bold]Diff[/] [cyan]{escape(str(path_a))}[/] → [cyan]{escape(str(path_b))}[/]\n"
    )
    if not turns:
        warn("There is no turn to compare.")
        return
    print_table(_table(turns))
    worst = result["summary"]["worst_regression"]
    if worst:
        stdout_console.print(
            f"\n[red]Worst regression[/]: turn {worst['index']} "
            f"{escape(worst['milestone'])} +{milliseconds(worst['delta_ms'])}ms"
        )


def _without_words(result: dict[str, Any]) -> dict[str, Any]:
    for cell in result["turns"]:
        transcript = cell["transcript"]
        for side in ("user_a", "user_b", "agent_a", "agent_b"):
            if transcript[side]:
                transcript[side] = REDACTED_TRANSCRIPT
    return result


def _table(turns: list[dict[str, Any]]) -> Table:
    """One row for each pair of turns. A turn that only one side has shows ``-`` for the other."""
    table = plain_table("After minus before (ms), regressions in red")
    table.add_column("idx", justify="right", no_wrap=True)
    table.add_column("turn (a→b)", no_wrap=True, overflow="fold")
    table.add_column("steps", overflow="fold")
    table.add_column("transcript", no_wrap=True)
    for cell in turns:
        pair = escape(f"{cell['turn_id_a'] or '-'}→{cell['turn_id_b'] or '-'}")
        steps = []
        for label, name in (*CRITICAL_PATH, BARGE_IN):
            step = cell["milestones"].get(name)
            if step and step["delta_ms"] is not None:
                text = f"{label}={step['delta_ms']:+.1f}"
                steps.append(f"[red]{text}[/]" if step["regressed"] else text)
        table.add_row(
            str(cell["index"]),
            f"[yellow]{pair} (unmatched)[/]" if cell["unmatched"] else pair,
            ", ".join(steps) or "-",
            "[yellow]changed[/]" if cell["transcript"]["changed"] else "same",
        )
    return table
