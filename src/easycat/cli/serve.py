"""``easycat serve`` runs the ``VoiceApp`` in a file or module."""

from __future__ import annotations

import errno
import os
from typing import Annotated, Any

import typer

from easycat._internal.credentials import has_usable_credential
from easycat._internal.env import temporary_environ
from easycat.cli._bot_file import DEFAULT_ATTRIBUTE, Place, find_bot, load_voice_app
from easycat.cli._env_file import EnvFile, read_env_file
from easycat.cli._errors import CommandError
from easycat.errors import EASYCAT_E210


def serve(
    target: Annotated[
        str | None,
        typer.Argument(
            metavar="TARGET",
            help=(
                "Your bot: path/to/bot.py or package.module. Add :name if its VoiceApp is not "
                f"called '{DEFAULT_ATTRIBUTE}'. In a project of 'easycat init' it can be left out."
            ),
            show_default=False,
        ),
    ] = None,
    where: Annotated[
        Place | None,
        typer.Argument(metavar="WHERE", help="Where callers talk to it.", show_default="browser"),
    ] = None,
    host: Annotated[
        str | None,
        typer.Option(
            "--host",
            help=(
                "Address to listen on. A server for browsers or WebSockets that other computers "
                "can reach needs EASYCAT_SERVE_TOKEN."
            ),
        ),
    ] = None,
    port: Annotated[
        int | None,
        typer.Option(
            "--port", "-p", help="Port to listen on. For phone calls, it is that of the webhook."
        ),
    ] = None,
    env_file: EnvFile = None,
) -> None:
    """Run the VoiceApp in a Python file or module. Ctrl+C stops it.

    easycat serve bot.py            in the browser

    easycat serve bot.py local      on this computer's microphone and speaker

    easycat serve bot.py text       as a chat in the terminal

    easycat serve bot.py twilio     on the phone

    Keep app.run() in your file under `if __name__ == "__main__":`, because importing the file
    must not start it. Variables in ./.env count as set, unless they already are.
    """
    bot = find_bot(target, where)
    if bot is None:
        raise CommandError("Name the file of your bot, for example: easycat serve bot.py")
    options: dict[str, Any] = {
        name: value for name, value in (("host", host), ("port", port)) if value is not None
    }
    if options and bot.where in ("local", "text"):
        raise CommandError(f"{bot.where} is not a server, so it has no --host or --port.")
    # Before the import, because a bot may read a variable while it is imported.
    with temporary_environ(read_env_file(env_file)):
        missing = [name for name in bot.required_env if not has_usable_credential(os.getenv(name))]
        if missing:
            raise EASYCAT_E210(var=", ".join(missing))
        app = load_voice_app(bot.target, command="serve")
        try:
            app.run(bot.where, **options)
        except OSError as error:
            if error.errno != errno.EADDRINUSE:
                raise
            raise CommandError(
                f"Cannot start: {error.strerror}. Stop the program that uses this port, "
                "or pass another --port."
            ) from error
