"""``easycat show`` prints one recorded call: what was said, how fast, and what went wrong."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any

import typer
from rich.markup import escape
from rich.table import Table

from easycat.bundles.annotations import load_annotations
from easycat.bundles.bundle import RunBundle
from easycat.bundles.turn_timeline import extract_turn_transcripts
from easycat.cli._docs import docs_page
from easycat.cli._output import JsonOutput, emit_json, stderr_console, stdout_console
from easycat.cli.recordings._recording import RecordingPath, open_recording
from easycat.cli.recordings._summary import summarise
from easycat.cli.recordings._tables import (
    BARGE_IN,
    CRITICAL_PATH,
    milliseconds,
    plain_table,
    print_table,
)

_SEVERITIES = {"error": "red", "warning": "yellow", "info": "cyan"}


def show(
    path: RecordingPath,
    issues: Annotated[
        bool, typer.Option("--issues", help="List the problems that EasyCat found in the call.")
    ] = False,
    json_output: JsonOutput = False,
) -> None:
    """Show a call: its words, its errors, and the time of each step.

    The output contains the words of the caller. 'easycat export' makes a copy without them.
    """
    recording = open_recording(path)
    summary = summarise(recording, annotations=load_annotations(path))
    conversation = _conversation(recording)
    if json_output:
        emit_json(
            "show",
            path=str(path),
            format_version=recording.format_version,
            **summary,
            conversation=conversation,
        )
        return

    stderr_console.print(f"[bold]Recording[/] [cyan]{escape(str(path))}[/]\n")
    stdout_console.print(_facts(recording, summary))
    if conversation:
        stdout_console.print()
        stdout_console.print(_conversation_table(conversation))
    if summary["turns"]:
        stdout_console.print()
        print_table(_turns_table(summary["turns"]))
    stdout_console.print()
    found = summary["issues"]
    if not found["issues"]:
        stdout_console.print("EasyCat found no problems in this call.")
    elif issues:
        stdout_console.print(_issues_table(found))
    else:
        stdout_console.print(
            f"[bold]Likely problems[/]: {_count_issues(found)}. "
            f"See them with [cyan]easycat show {escape(str(path))} --issues[/]",
            soft_wrap=True,
        )


def _conversation(recording: RunBundle) -> list[dict[str, str]]:
    return [
        {"turn_id": turn["turn_id"], "user": turn["user"], "agent": turn["agent"]}
        for turn in extract_turn_transcripts(list(recording.records()))
        if turn["user"] or turn["agent"]
    ]


def _facts(recording: RunBundle, summary: Mapping[str, Any]) -> Table:
    table = plain_table()
    table.show_header = False
    table.add_column(style="bold", no_wrap=True)
    table.add_column()
    duration = summary["duration_ms"]
    facts = {
        "session": summary["session_id"],
        "duration": duration and f"{duration / 1000:.1f} s",
        "turns": summary["turn_count"],
        "tool calls": summary["tool_calls"],
        "errors": summary["errors"],
        "first error": summary["error_type"],
        "in turn": summary["failing_turn_id"],
        "lost records": summary["journal_dropped_records"],
        "reviewed": _verdicts(summary["annotations"]),
        "providers": _providers(recording.manifest.provider_versions),
    }
    bad = ("errors", "first error", "lost records")
    for name, value in facts.items():
        if value or name in ("turns", "errors"):
            text = escape(str(value))
            table.add_row(name, f"[red]{text}[/]" if value and name in bad else text)
    return table


def _providers(versions: Mapping[str, Any]) -> str:
    """Name the provider of each stage, with its model if the recording knows it."""
    names = []
    for stage, version in versions.items():
        known = version if isinstance(version, Mapping) else {"provider": version}
        parts = [str(known.get(key) or "unknown") for key in ("provider", "model")]
        names.append(f"{stage}: {' '.join(part for part in parts if part != 'unknown')}")
    return ", ".join(names)


def _verdicts(annotations: Mapping[str, Any]) -> str:
    if not annotations["annotated"]:
        return ""
    verdicts = "{passed} pass / {failed} fail of {annotated} annotated".format(**annotations)
    failures = sorted(annotations["failure_types"].items())
    if not failures:
        return verdicts
    return f"{verdicts} ({', '.join(f'{name}={count}' for name, count in failures)})"


def _conversation_table(conversation: list[dict[str, str]]) -> Table:
    table = plain_table()
    table.add_column("turn", no_wrap=True)
    table.add_column("", style="bold", no_wrap=True)
    table.add_column("what was said", overflow="fold")
    for turn in conversation:
        table.add_row(escape(turn["turn_id"]), "You", escape(turn["user"]))
        table.add_row("", "Bot", escape(turn["agent"]))
    return table


def _turns_table(turns: list[dict[str, Any]]) -> Table:
    """One row for each turn: its steps, and the spans of its stages as ``duration@offset``."""
    table = plain_table(f"Per-turn latency (ms), explained at {docs_page('latency.md')}")
    table.add_column("turn", no_wrap=True, overflow="fold")
    steps = (*CRITICAL_PATH, BARGE_IN)
    for column in ("wall", *(label for label, _ in steps), "interrupts"):
        table.add_column(column, justify="right", no_wrap=True)
    table.add_column("spans (dur@off)", overflow="fold")
    for turn in turns:
        spans = [
            (span["stage"], milliseconds(span["duration_ms"]), milliseconds(span["offset_ms"]))
            for span in turn["spans"]
        ]
        table.add_row(
            escape(str(turn["turn_id"])),
            milliseconds(turn["wall_ms"]),
            *(milliseconds(turn["milestones"].get(key)) for _, key in steps),
            str(turn["interruption_count"]),
            escape(", ".join(f"{stage} {duration}@{offset}" for stage, duration, offset in spans)),
        )
    return table


def _count_issues(issues: Mapping[str, Any]) -> str:
    return ", ".join(
        f"{issues['summary'].get(severity, 0)} {severity}" for severity in _SEVERITIES
    )


def _issues_table(issues: Mapping[str, Any]) -> Table:
    table = plain_table(f"Likely problems: {_count_issues(issues)}")
    for column in ("severity", "code", "turn", "seq"):
        table.add_column(column, no_wrap=True, justify="right" if column == "seq" else "left")
    table.add_column("title", overflow="fold")
    for issue in issues["issues"]:
        severity = issue["severity"]
        table.add_row(
            f"[{_SEVERITIES[severity]}]{severity}[/]",
            escape(issue["code"]),
            escape(str(issue.get("turn_id") or "-")),
            str(issue.get("sequence") or "-"),
            escape(issue["title"]),
        )
    return table
