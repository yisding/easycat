"""The ``easycat`` command: one flat list of commands."""

from __future__ import annotations

from collections.abc import Callable
from importlib.metadata import version
from typing import Annotated

import typer

from easycat.cli._docs import SITE
from easycat.cli._errors import report_errors
from easycat.cli._output import stdout_console

app = typer.Typer(
    name="easycat",
    help=f"Make a voice bot, run it, and look at its calls.\n\nDocs: {SITE}",
    epilog="Start with 'easycat demo'. 'easycat COMMAND --help' shows examples and options.",
    add_completion=False,
    # An unexpected error is mostly in the bot's own code. Python shows that in fewer lines.
    pretty_exceptions_enable=False,
    context_settings={"help_option_names": ["-h", "--help"]},
)


@app.callback(invoke_without_command=True)
def _root(
    context: typer.Context,
    show_version: Annotated[
        bool, typer.Option("--version", "-V", help="Print the version of EasyCat.")
    ] = False,
) -> None:
    if show_version:
        stdout_console.print(f"easycat {version('easycat')}", highlight=False)
    elif context.invoked_subcommand is None:
        context.get_help()


def _register_commands() -> None:
    """Add every command to ``app``, in the order of ``easycat --help``."""
    if app.registered_commands:
        return
    from easycat.cli.demo import demo
    from easycat.cli.diagnose.doctor import doctor
    from easycat.cli.diagnose.explain import explain
    from easycat.cli.recordings.debug import debug
    from easycat.cli.recordings.diff import diff
    from easycat.cli.recordings.export import export
    from easycat.cli.recordings.grep import grep
    from easycat.cli.recordings.latency import latency
    from easycat.cli.recordings.list import list_recordings
    from easycat.cli.recordings.promote import promote
    from easycat.cli.recordings.replay import replay
    from easycat.cli.recordings.show import show
    from easycat.cli.recordings.tail import tail
    from easycat.cli.scaffold.init import init
    from easycat.cli.serve import serve

    panels: dict[str, dict[str, Callable[..., None]]] = {
        "Make and run a bot": {
            "demo": demo,
            "init": init,
            "doctor": doctor,
            "serve": serve,
            "explain": explain,
        },
        "Look at recorded calls": {
            "list": list_recordings,
            "show": show,
            "debug": debug,
            "latency": latency,
            "diff": diff,
            "grep": grep,
            "tail": tail,
            "replay": replay,
            "export": export,
            "promote": promote,
        },
    }
    for panel, commands in panels.items():
        for name, function in commands.items():
            app.command(name, rich_help_panel=panel)(report_errors(name, function))


def main() -> None:
    """Run the ``easycat`` command."""
    _register_commands()
    app()
