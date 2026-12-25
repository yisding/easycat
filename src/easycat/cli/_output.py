"""How the commands print: words for people, or JSON for programs."""

from __future__ import annotations

import json
import sys
from typing import Annotated, Any

import typer
from rich.markup import escape

from easycat._internal.console import feedback_console, make_console

SCHEMA_VERSION = 1

# Results go to stdout, which scripts capture. Everything else goes to stderr.
stdout_console = make_console()
stderr_console = feedback_console

JsonOutput = Annotated[bool, typer.Option("--json", help="Print JSON for a program.")]


def info(message: str) -> None:
    """Print a line to stderr."""
    stderr_console.print(f"  {escape(message)}", soft_wrap=True)


def success(message: str) -> None:
    """Print a line with a check mark to stderr."""
    stderr_console.print(f"  [green]✓[/] {escape(message)}", soft_wrap=True)


def warn(message: str) -> None:
    """Print a warning to stderr."""
    stderr_console.print(f"  [yellow]![/] {escape(message)}", soft_wrap=True)


def error(message: str, *, code: str | None = None, fix: str | None = None) -> None:
    """Print an error to stderr, with its ``EASYCAT_Exxx`` code if it has one."""
    label = f"[red]{code}[/]: " if code else ""
    stderr_console.print(f"  [red]✗[/] {label}{escape(message)}", soft_wrap=True)
    if fix:
        stderr_console.print(f"    [dim]Fix:[/] {escape(fix)}", soft_wrap=True)
    if code:
        short = code.removeprefix("EASYCAT_")
        stderr_console.print(f"    Run [cyan]easycat explain {short}[/] for details.")


def emit_json(command: str, *, status: str = "ok", **fields: Any) -> None:
    """Print the result of ``command`` in the shape of ``easycat explain json-schema``."""
    result = {"schema_version": SCHEMA_VERSION, "command": command, "status": status, **fields}
    # Not through Rich, which would wrap long lines.
    sys.stdout.write(json.dumps(result, indent=2) + "\n")
    sys.stdout.flush()
