"""``easycat grep`` finds records in a recording, and hides what was said."""

from __future__ import annotations

from typing import Annotated, Any

import typer
from rich.markup import escape
from rich.table import Table

from easycat.cli._errors import CommandError
from easycat.cli._output import JsonOutput, emit_json, stderr_console, warn
from easycat.cli.recordings._recording import RecordingPath, open_recording
from easycat.cli.recordings._records import detail_of, without_words
from easycat.cli.recordings._tables import plain_table, print_table
from easycat.redaction import redact_text


def grep(
    path: RecordingPath,
    query: Annotated[
        str | None,
        typer.Option(
            "--query",
            "-q",
            help="Text to look for in the name, turn id, data and error of each record. "
            "Without it, every record matches.",
            show_default=False,
        ),
    ] = None,
    use_regex: Annotated[
        bool, typer.Option("--regex", help="Read the query as a regular expression.")
    ] = False,
    errors_only: Annotated[
        bool, typer.Option("--errors", help="Look only at records that have an error.")
    ] = False,
    turn: Annotated[str | None, typer.Option("--turn", help="Look only at this turn id.")] = None,
    limit: Annotated[int, typer.Option("--limit", help="Print this many matches.", min=1)] = 500,
    json_output: JsonOutput = False,
) -> None:
    """Search the records of a call, without printing what was said.

    Words are searched, but the output hides them. So you can paste it into a bug report.

    easycat grep PATH --query stt_final     every transcript the bot received

    easycat grep PATH --errors              every record with an error
    """
    from easycat.debugger.records import _SEARCH_SCAN_LIMIT, _search_records

    recording = open_recording(path)
    records = [r for r in recording.records() if turn is None or r.get("turn_id") == turn]
    try:
        found, scan_truncated = _search_records(
            records,
            query="." if query is None else query,
            use_regex=use_regex or query is None,
            errors_only=errors_only,
        )
    except ValueError as error:
        raise CommandError(f"Invalid query: {error}.", path=str(path)) from error
    matches = [
        {**without_words(record), "match_fields": record["_match_fields"]}
        for record in found[:limit]
    ]
    if json_output:
        emit_json(
            "grep",
            path=str(path),
            query=query and redact_text(query),
            total=len(found),
            scan_truncated=scan_truncated,
            scan_limit=_SEARCH_SCAN_LIMIT,
            matches=matches,
        )
        return

    if scan_truncated:
        warn(f"Only the first {_SEARCH_SCAN_LIMIT} records were searched.")
    print_table(_table(matches))
    if len(found) > len(matches):
        stderr_console.print(
            f"[dim]{len(matches)} of {len(found)} matches. Raise --limit to see more.[/]"
        )


def _table(matches: list[dict[str, Any]]) -> Table:
    table = plain_table(f"Matches: {len(matches)}")
    table.add_column("seq", justify="right", no_wrap=True)
    table.add_column("turn", no_wrap=True, overflow="fold")
    table.add_column("name", no_wrap=True, overflow="fold")
    table.add_column("found in", no_wrap=True)
    table.add_column("detail", overflow="fold")
    for match in matches:
        table.add_row(
            str(match["sequence"]),
            escape(str(match["turn_id"] or "-")),
            escape(str(match["name"] or "-")),
            escape(", ".join(match["match_fields"])),
            escape(detail_of(match) or "-"),
        )
    return table
