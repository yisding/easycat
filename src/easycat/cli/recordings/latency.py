"""``easycat latency`` tells how long callers waited for an answer."""

from __future__ import annotations

from typing import Any

from rich.markup import escape
from rich.table import Table

from easycat.bundles.percentiles import LatencyPercentileStats
from easycat.bundles.turn_timeline import turn_waterfall
from easycat.cli._docs import docs_page
from easycat.cli._output import JsonOutput, emit_json, stderr_console, stdout_console, warn
from easycat.cli.recordings._recording import RecordingPath, open_recording
from easycat.cli.recordings._tables import CRITICAL_PATH, milliseconds, plain_table, print_table


def latency(path: RecordingPath, json_output: JsonOutput = False) -> None:
    """Show how long the caller waited, in each turn and step.

    The steps go from the end of speech to the transcript, the request to the agent, the first
    word of the answer, and its first sound. 'vad->tts' is all of them together.
    """
    turns = turn_waterfall(list(open_recording(path).records()))
    percentiles = {
        label: LatencyPercentileStats.from_values([turn["milestones"].get(key) for turn in turns])
        for label, key in CRITICAL_PATH
    }
    if json_output:
        emit_json(
            "latency",
            path=str(path),
            turns=turns,
            percentiles={label: stats.to_dict() for label, stats in percentiles.items()},
        )
        return

    stderr_console.print(f"[bold]Latency[/] [cyan]{escape(str(path))}[/]\n")
    if not turns:
        warn("This recording has no turns.")
        return
    print_table(_turns_table(turns))
    stdout_console.print()
    print_table(_percentiles_table(percentiles))
    stdout_console.print(f"\nHow to read this: {docs_page('latency.md')}", soft_wrap=True)


def _turns_table(turns: list[dict[str, Any]]) -> Table:
    table = plain_table("Per turn (ms)")
    table.add_column("turn", no_wrap=True, overflow="fold")
    for label, _ in CRITICAL_PATH:
        table.add_column(label, justify="right", no_wrap=True)
    for turn in turns:
        table.add_row(
            escape(str(turn["turn_id"])),
            *(milliseconds(turn["milestones"].get(key)) for _, key in CRITICAL_PATH),
        )
    return table


def _percentiles_table(percentiles: dict[str, LatencyPercentileStats]) -> Table:
    table = plain_table("Percentiles (ms)")
    table.add_column("milestone", no_wrap=True)
    for column in ("count", "p50", "p90", "p95", "p99"):
        table.add_column(column, justify="right", no_wrap=True)
    for label, stats in percentiles.items():
        values = (stats.p50, stats.p90, stats.p95, stats.p99)
        table.add_row(label, str(stats.count), *map(milliseconds, values))
    return table
