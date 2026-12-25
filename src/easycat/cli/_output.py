"""How the commands print: words for people, or JSON for scripts."""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping
from typing import Any

from rich.markup import escape

from easycat._internal.console import feedback_console, make_console

SCHEMA_VERSION = 1

# Results go to stdout, which scripts capture. Everything else goes to stderr.
stdout_console = make_console()
stderr_console = feedback_console


def info(message: str) -> None:
    """Print an informational line to stderr with a two-space prefix."""
    stderr_console.print(f"  {escape(message)}", soft_wrap=True)


def success(message: str) -> None:
    """Print a success line to stderr."""
    stderr_console.print(f"  [green]✓[/] {escape(message)}", soft_wrap=True)


def warn(message: str) -> None:
    """Print a warning line to stderr."""
    stderr_console.print(f"  [yellow]![/] {escape(message)}", soft_wrap=True)


def error(code: str, message: str, *, fix: str | None = None) -> None:
    """Print an error line to stderr tagged with its ``EASYCAT_Exxx``."""
    stderr_console.print(f"  [red]✗[/] [red]{code}[/]: {escape(message)}")
    if fix:
        stderr_console.print(f"    [dim]Fix:[/] {escape(fix)}")
    stderr_console.print(f"    Run [cyan]easycat explain {_short_code(code)}[/] for details.")


def _short_code(code: str) -> str:
    """Drop the ``EASYCAT_`` prefix for the ``explain`` suggestion."""
    return code.removeprefix("EASYCAT_")


def emit_json(payload: Mapping[str, Any]) -> None:
    """Write a JSON payload to stdout as-is.

    Bypasses Rich rendering on purpose — Rich wraps at terminal width
    which would mangle long JSON lines when consumers pipe the output
    into ``jq`` or another parser.
    """
    text = json.dumps(dict(payload), indent=2, sort_keys=False)
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def json_envelope(command: str, status: str = "ok", **extra: Any) -> dict[str, Any]:
    """Construct the standard ``--json`` envelope."""
    return {
        "schema_version": SCHEMA_VERSION,
        "command": command,
        "status": status,
        **extra,
    }


def emit_command_error(
    command: str,
    message: str,
    *,
    json_output: bool,
    exit_code: int = 2,
    **extra: Any,
) -> None:
    """Emit a command-specific error in human or JSON mode.

    Use this for usage and file-format failures that are not backed by an
    ``EASYCAT_Exxx`` registry entry. Registry errors should keep going
    through ``handle_easycat_error`` so they retain ``code``/``fix``/``context``.
    """
    if json_output:
        emit_json(
            json_envelope(command, status="error", message=message, exit_code=exit_code, **extra)
        )
        return
    stderr_console.print(f"  [red]✗[/] {escape(message)}", soft_wrap=True)
