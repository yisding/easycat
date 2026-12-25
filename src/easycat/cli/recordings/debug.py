"""``easycat debug`` opens a recording in the browser."""

from __future__ import annotations

from typing import Annotated

import typer
from rich.markup import escape

from easycat._internal.extras import is_installed
from easycat.cli._errors import CommandError, explain_port_in_use
from easycat.cli._output import stderr_console
from easycat.cli.recordings._recording import RecordingPath, open_recording
from easycat.errors import EASYCAT_E202


def debug(
    path: RecordingPath,
    host: Annotated[str, typer.Option("--host", help="Address to listen on.")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", "-p", help="Port to listen on.")] = 8765,
    open_browser: Annotated[
        bool, typer.Option("--open-browser/--no-open-browser", help="Open a browser tab.")
    ] = True,
    allow_remote: Annotated[
        bool,
        typer.Option(
            "--allow-remote",
            help="Let other computers connect to --host. The debugger asks nobody for a password.",
        ),
    ] = False,
) -> None:
    """Open a call in the browser, with its words, audio and errors.

    Ctrl+C stops the server.
    """
    recording = open_recording(path)
    if not is_installed("aiohttp"):
        raise EASYCAT_E202(extra="debugger")
    from easycat.debugger import serve_run_bundle

    stderr_console.print(
        f"Opening [cyan]{escape(str(path))}[/] at [cyan]http://{escape(host)}:{port}[/]\n"
        "[yellow]Everybody who can open this address can hear and read the call.[/]"
    )
    try:
        with explain_port_in_use():
            serve_run_bundle(
                recording,
                label=path.name,
                # A reviewer's verdicts are saved next to a bundle. A journal has no such file.
                annotate_path=path if path.suffix != ".sqlite" else None,
                host=host,
                port=port,
                open_browser=open_browser,
                allow_remote=allow_remote,
            )
    except RuntimeError as error:
        raise CommandError(str(error), path=str(path)) from error
