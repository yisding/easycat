"""Typer application construction and top-level ``main`` entry point.

Commands are grouped into the Scaffold, Debug with the journal, Validation,
and Docs and guidance sections for a journey-ordered bare ``easycat`` menu.
Typer does not offer first-class command grouping, so we render our own menu
on the bare ``easycat`` invocation via a no-argument callback.
"""

from __future__ import annotations

import sys
from importlib.metadata import PackageNotFoundError, version
from typing import NamedTuple

import typer
from rich.markup import escape

from easycat.cli._errors import handle_easycat_error
from easycat.cli._output import (
    stderr_console,
    stdout_console,
)
from easycat.cli.docs import docs_command
from easycat.errors import EasyCatError


def _easycat_version() -> str:
    try:
        return version("easycat")
    except PackageNotFoundError:
        return "unknown"


_CLI_HINTS: tuple[tuple[str, str], ...] = (
    ("easycat <command> --help", "command-specific options."),
    ("easycat docs", "learning, maintenance, validation, and operations routes."),
    ("easycat docs --json", "machine-readable docs routes, audiences, and command hints."),
    ("easycat explain <code>", "errors."),
    ("easycat explain json-schema", "CLI JSON."),
)


def _plain_cli_hint(command: str, purpose: str) -> str:
    return f"Run {command} for {purpose}"


def _rich_cli_hint(command: str, purpose: str) -> str:
    return f"Run [cyan]{escape(command)}[/] for {purpose}"


_APP_HELP = "EasyCat — voice bot framework.\n\n" + "\n".join(
    _plain_cli_hint(command, purpose) for command, purpose in _CLI_HINTS[1:]
)

app = typer.Typer(
    name="easycat",
    help=_APP_HELP,
    no_args_is_help=False,
    add_completion=False,
    context_settings={"help_option_names": ["-h", "--help"]},
)


class _CommandText(NamedTuple):
    help: str
    journey: str
    # ``None`` lets Click derive the one-line Commands-table entry from ``help``.
    # Set it whenever ``help`` grows past one sentence, so ``easycat --help``
    # keeps a single line per command.
    short_help: str | None = None


_COMMAND_TEXT: dict[str, _CommandText] = {
    "console": _CommandText(
        help="Try the keyless offline console; use --live to opt into provider traffic.",
        journey="Try the keyless offline console (--live explicitly enables a provider)",
    ),
    "init": _CommandText(
        help="Scaffold a new project from a template.",
        journey="Scaffold a new project from a template",
    ),
    "doctor": _CommandText(
        help=(
            "Check local readiness, configured credentials, and provider "
            "network liveness.\n\n"
            "Static checks read declared metadata, environment variables, "
            "and module availability. Probes import optional modules, touch "
            "local disk or audio hardware, or make one bounded (2s) "
            "unauthenticated network request per configured provider; every "
            "row reports its `probe` class in --json. Selecting "
            "--manifest/--profile resolves the profile statically — it is "
            "never imported or run, and no provider is called."
        ),
        journey="Check local readiness, configured credentials, and provider network liveness",
        short_help=(
            "Check local readiness, configured credentials, and provider network liveness."
        ),
    ),
    "serve": _CommandText(
        help="Serve the browser playground or a manifest-backed VoiceServer.",
        journey="Serve the browser playground or a manifest-backed VoiceServer",
    ),
    "plan": _CommandText(
        help="Show the provider/capability plan for a manifest profile.",
        journey="Show the provider/capability plan for a manifest profile",
    ),
    "explain": _CommandText(
        help="Look up errors and CLI schema topics.",
        journey="Route a call problem by symptom, or look up an error code",
    ),
    "bundles": _CommandText(
        help="Inspect captured debug bundles and crash dumps.",
        journey="List captured debug bundles and crash dumps",
    ),
    "debugger": _CommandText(
        help="Open the browser debugging UI for bundles and journals.",
        journey="Open the browser debugger for a captured call",
    ),
    "inspect": _CommandText(
        help="Inspect a debug bundle or SQLite journal.",
        journey="Summarise a debug bundle or SQLite journal",
    ),
    "replay": _CommandText(
        help="Replay a debug bundle or SQLite journal.",
        journey="Replay a debug bundle or SQLite journal",
    ),
    "latency": _CommandText(
        help="Summarise critical-path latency percentiles for a bundle.",
        journey="Summarise critical-path latency percentiles for a bundle",
    ),
    "diff": _CommandText(
        help="Diff two bundles turn-by-turn: milestone and transcript deltas.",
        journey="Diff two bundles turn-by-turn for milestone regressions",
    ),
    "journal": _CommandText(
        help="Search and tail captured journals and crash dumps.",
        journey="Search and tail captured journals and crash dumps",
    ),
    "tail": _CommandText(
        help="Live-tail a SQLite journal as it grows.",
        journey="Live-tail a SQLite journal as it grows",
    ),
    "validate": _CommandText(
        help="Run validation checks and inspect validation reports.",
        journey="Run validation checks and inspect validation reports",
    ),
    "docs": _CommandText(
        help="Show docs for learning, maintenance, validation, and operations.",
        journey="Show docs for learning, maintenance, validation, and operations",
    ),
}

_JOURNEY_SECTIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Scaffold", ("console", "init", "doctor", "serve", "plan")),
    (
        "Debug with the journal",
        (
            "bundles",
            "debugger",
            "inspect",
            "replay",
            "latency",
            "diff",
            "journal",
            "tail",
            "explain",
        ),
    ),
    ("Validation", ("validate",)),
    ("Docs and guidance", ("docs",)),
)

_JOURNEY_FOOTER = tuple(_rich_cli_hint(command, purpose) for command, purpose in _CLI_HINTS)


def _format_journey_menu() -> str:
    """Render the bare ``easycat`` menu from the command text table."""
    lines = ["[bold]EasyCat[/] — voice bot framework", ""]
    command_width = 12
    for section, command_names in _JOURNEY_SECTIONS:
        lines.append(f"  [cyan]{section}[/]")
        for command_name in command_names:
            text = _COMMAND_TEXT[command_name].journey
            padding = " " * (command_width - len(command_name))
            lines.append(f"    [green]{command_name}[/]{padding}{text}")
        lines.append("")
    lines.extend(_JOURNEY_FOOTER)
    return "\n".join(lines) + "\n"


_JOURNEY_MENU = _format_journey_menu()


def _print_journey_menu() -> None:
    """Render the top-level menu on bare ``easycat`` invocation."""
    stdout_console.print(_JOURNEY_MENU)


@app.callback(invoke_without_command=True)
def _root(
    ctx: typer.Context,
    show_version: bool = typer.Option(
        False,
        "--version",
        "-V",
        help="Print the EasyCat version and exit.",
        is_eager=True,
    ),
) -> None:
    """Entry callback — handles bare ``easycat`` and ``--version``."""
    if show_version:
        stdout_console.print(f"easycat {_easycat_version()}")
        raise typer.Exit(0)
    if ctx.invoked_subcommand is None:
        _print_journey_menu()


# ── Command registrations ──────────────────────────────────────────
#
# Commands are imported lazily inside ``main()`` so bare ``easycat
# --version`` and ``--help`` stay under the 300ms cold-import budget.


_COMMANDS_REGISTERED = False


def _register_commands() -> None:
    global _COMMANDS_REGISTERED

    if _COMMANDS_REGISTERED:
        return

    from easycat.cli.console import console as console_cmd
    from easycat.cli.debug.bundles import (
        bundles_app,
        debugger_app,
        diff_command,
        follow_journal,
        inspect_bundle,
        journal_app,
        latency_command,
        replay_bundle,
    )
    from easycat.cli.diagnose.doctor import doctor as doctor_cmd
    from easycat.cli.diagnose.explain import explain as explain_cmd
    from easycat.cli.plan import plan as plan_cmd
    from easycat.cli.scaffold.init import init as init_cmd
    from easycat.cli.serve import serve as serve_cmd
    from easycat.cli.validate import validate_app

    app.command(name="console", help=_COMMAND_TEXT["console"].help)(console_cmd)
    app.command(name="init", help=_COMMAND_TEXT["init"].help)(init_cmd)
    app.command(
        name="doctor",
        help=_COMMAND_TEXT["doctor"].help,
        short_help=_COMMAND_TEXT["doctor"].short_help,
    )(doctor_cmd)
    app.command(name="serve", help=_COMMAND_TEXT["serve"].help)(serve_cmd)
    app.command(name="plan", help=_COMMAND_TEXT["plan"].help)(plan_cmd)
    app.command(name="docs", help=_COMMAND_TEXT["docs"].help)(docs_command)
    app.command(name="explain", help=_COMMAND_TEXT["explain"].help)(explain_cmd)
    app.command(name="inspect", help=_COMMAND_TEXT["inspect"].help)(inspect_bundle)
    app.command(name="replay", help=_COMMAND_TEXT["replay"].help)(replay_bundle)
    app.command(name="latency", help=_COMMAND_TEXT["latency"].help)(latency_command)
    app.command(name="diff", help=_COMMAND_TEXT["diff"].help)(diff_command)
    app.command(name="tail", help=_COMMAND_TEXT["tail"].help)(follow_journal)
    app.add_typer(bundles_app, name="bundles", help=_COMMAND_TEXT["bundles"].help)
    app.add_typer(debugger_app, name="debugger", help=_COMMAND_TEXT["debugger"].help)
    app.add_typer(journal_app, name="journal", help=_COMMAND_TEXT["journal"].help)
    app.add_typer(validate_app, name="validate", help=_COMMAND_TEXT["validate"].help)
    _COMMANDS_REGISTERED = True


def main() -> None:
    """CLI entry point registered as ``[project.scripts] easycat``."""
    _register_commands()
    try:
        app()
    except EasyCatError as err:
        exit_code = handle_easycat_error(err)
        sys.exit(exit_code)
    except (SystemExit, typer.Exit):
        raise
    except KeyboardInterrupt:
        stderr_console.print()  # newline after ^C
        sys.exit(130)
