"""``easycat serve`` — run the :class:`~easycat.VoiceApp` in a file or module."""

from __future__ import annotations

import errno
import os
from typing import Any, NoReturn

import typer

from easycat._internal.env import is_truthy
from easycat.cli._bot_file import DEFAULT_ATTRIBUTE, NoSuchBot, Place, load_voice_app
from easycat.cli._errors import cli_command
from easycat.cli._output import emit_command_error


def _fail(message: str) -> NoReturn:
    emit_command_error("serve", message, json_output=False)
    raise typer.Exit(2)


@cli_command
def serve(
    target: str = typer.Argument(
        ...,
        metavar="TARGET",
        help=(
            "The file or module that defines your VoiceApp: path/to/bot.py or "
            f"package.module. Add :name when the variable is not called "
            f"'{DEFAULT_ATTRIBUTE}'."
        ),
    ),
    where: Place = typer.Argument("browser", metavar="WHERE", help="Where callers talk to it."),
    host: str | None = typer.Option(
        None,
        "--host",
        help=(
            "Address to listen on. A browser, websocket or webtransport server that "
            "other machines can reach needs EASYCAT_SERVE_TOKEN."
        ),
    ),
    port: int | None = typer.Option(
        None, "--port", "-p", help="Port to listen on (the webhook port for phone calls)."
    ),
) -> None:
    """Run the VoiceApp in a file or module. Press Ctrl+C to stop."""
    options: dict[str, Any] = {
        name: value for name, value in (("host", host), ("port", port)) if value is not None
    }
    if options and where in ("local", "text"):
        _fail(f"{where} is not a server, so --host and --port do not apply.")
    try:
        app = load_voice_app(target, command="serve")
    except NoSuchBot as error:
        _fail(str(error))
    try:
        app.run(where, **options)
    except OSError as error:
        if error.errno != errno.EADDRINUSE or is_truthy(os.getenv("EASYCAT_DEBUG")):
            raise
        _fail(
            f"Cannot start: {error.strerror}. Stop the program that uses this port, "
            "or pass another --port."
        )
