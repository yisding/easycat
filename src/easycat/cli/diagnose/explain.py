"""``easycat explain`` prints what is known about an error code or a topic."""

from __future__ import annotations

from typing import Annotated

import typer
from rich.markup import escape
from rich.panel import Panel

from easycat.cli._output import JsonOutput, emit_json, stdout_console
from easycat.cli.diagnose._topics import TOPICS, Topic
from easycat.cli.recordings._tables import plain_table
from easycat.errors import (
    EASYCAT_E501,
    ErrorEntry,
    all_codes,
    get_entry,
    suggest_codes,
)


def explain(
    subject: Annotated[
        str | None,
        typer.Argument(metavar="CODE", help="E203, EASYCAT_E203, or a topic.", show_default=False),
    ] = None,
    json_output: JsonOutput = False,
) -> None:
    """Look up an error code, or find out what to do about a bad call.

    easycat explain E203                what EASYCAT_E203 means, and how to fix it

    easycat explain troubleshooting     a call went wrong: where to look

    easycat explain                     every code and topic
    """
    if subject is None:
        _list(json_output)
        return
    name = subject.strip().lower()
    code = f"EASYCAT_{name.removeprefix('easycat_').upper()}"
    if topic := TOPICS.get(name):
        _print_topic(name, topic, json_output)
    elif entry := get_entry(code):
        _print_entry(entry.readable(), json_output)
    else:
        near = [topic for topic in TOPICS if topic.startswith(name)] or suggest_codes(code)
        hint = f" Did you mean {' or '.join(near)}?" if near else ""
        raise EASYCAT_E501(code=subject, hint=hint)


def _print_entry(entry: ErrorEntry, json_output: bool) -> None:
    if json_output:
        emit_json(
            "explain",
            code=entry.code,
            headline=entry.headline,
            cause=entry.cause,
            fix=entry.fix,
            example=entry.example,
            related=entry.related,
        )
        return
    _print_title(entry.code, entry.headline)
    for name, text in (
        ("Cause", entry.cause),
        ("Fix", entry.fix),
        ("Example", entry.example),
        ("Related", ", ".join(entry.related)),
    ):
        if text:
            stdout_console.print(f"\n[bold]{name}[/]\n  {escape(text)}")


def _print_topic(name: str, topic: Topic, json_output: bool) -> None:
    if json_output:
        emit_json("explain", topic=name, headline=topic.headline, body=topic.body)
        return
    _print_title(name, topic.headline)
    stdout_console.print()
    stdout_console.print(escape(topic.body), soft_wrap=True)


def _print_title(name: str, headline: str) -> None:
    stdout_console.print(
        Panel(escape(headline), title=f"[bold]{name}[/]", border_style="cyan", padding=(0, 2))
    )


def _list(json_output: bool) -> None:
    entries = [entry.readable() for code in all_codes() if (entry := get_entry(code))]
    if json_output:
        emit_json(
            "explain",
            codes=[{"code": entry.code, "headline": entry.headline} for entry in entries],
            topics=[{"topic": name, "headline": topic.headline} for name, topic in TOPICS.items()],
        )
        return
    table = plain_table()
    table.add_column("topic", style="cyan", no_wrap=True)
    table.add_column("", overflow="fold")
    for name, topic in TOPICS.items():
        table.add_row(name, escape(topic.headline))
    table.add_section()
    for entry in entries:
        table.add_row(entry.code, escape(entry.headline))
    stdout_console.print(table)
