"""``easycat doctor`` says what a bot, or this computer, still lacks."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Annotated

import typer
from rich.markup import escape
from rich.table import Table

from easycat._internal.env import temporary_environ
from easycat._provider_registry import credential_env_vars, provider_env_vars
from easycat.cli._bot_file import Bot, Place, find_bot
from easycat.cli._env_file import EnvFile, read_env_file
from easycat.cli._errors import CommandError
from easycat.cli._output import JsonOutput, emit_json, stderr_console
from easycat.cli.diagnose._env_checks import check_provider_keys
from easycat.cli.diagnose._host_checks import (
    check_disk_space,
    check_easycat_version,
    check_journal_writable,
    check_microphone,
    check_onnxruntime,
    check_python_version,
)
from easycat.cli.diagnose._results import CheckResult

_MARKS = {"ok": "[green]✓[/]", "fail": "[red]✗[/]", "skip": "[dim]~[/]"}


def doctor(
    target: Annotated[
        str | None,
        typer.Argument(
            metavar="TARGET",
            help="A bot to check: path/to/bot.py or package.module, as for 'easycat serve'.",
            show_default=False,
        ),
    ] = None,
    where: Annotated[
        Place | None,
        typer.Argument(metavar="WHERE", help="Where it would run.", show_default="browser"),
    ] = None,
    only_provider: Annotated[
        str | None,
        typer.Option("--provider", help="Check the key of this provider, and no other."),
    ] = None,
    env_file: EnvFile = None,
    json_output: JsonOutput = False,
) -> None:
    """Find out what is missing: keys, packages, network, microphone.

    easycat doctor                   what this computer has, or what the bot of this project needs

    easycat doctor bot.py            what bot.py needs in the browser

    easycat doctor bot.py twilio     what it needs on the phone

    It imports your bot but does not start it, and it changes nothing. A provider with a key
    gets one request, without the key, to see if the network is there.
    """
    if target is not None and only_provider is not None:
        raise CommandError(
            "Name a bot or a --provider, not both. For a bot, doctor checks its own providers."
        )
    if only_provider is not None and only_provider not in provider_env_vars():
        raise CommandError(
            f"Unknown --provider {only_provider!r}. "
            f"Supported: {', '.join(sorted(provider_env_vars()))}."
        )
    bot = None if only_provider else find_bot(target, where)
    variables = read_env_file(env_file)
    if bot is None:
        # Nobody said that this .env belongs to them, so it may not set PATH or a proxy.
        keys = credential_env_vars().values()
        variables = {
            name: value
            for name, value in variables.items()
            if name in keys or name.startswith("EASYCAT_")
        }
    with temporary_environ(variables):
        checks = _check_computer(only_provider) if bot is None else _check_bot(bot)
        results = list(checks)

    failed = any(result.status == "fail" for result in results)
    if json_output:
        emit_json(
            "doctor",
            status="error" if failed else "ok",
            target=bot and bot.target,
            where=bot and bot.where,
            checks=[result.as_dict() for result in results],
        )
    else:
        _print_report(f"{bot.target} in {bot.where!r}" if bot else "this computer", results)
    if failed:
        raise typer.Exit(1)


def _check_computer(only_provider: str | None) -> Iterator[CheckResult]:
    yield check_python_version()
    yield check_easycat_version()
    yield from check_provider_keys(only_provider)
    yield check_onnxruntime()
    yield check_microphone()
    yield check_journal_writable()
    yield check_disk_space()


def _check_bot(bot: Bot) -> Iterator[CheckResult]:
    """Check one bot, and only the parts of this computer that it uses."""
    from easycat.cli.diagnose._bot_checks import check_bot

    yield check_python_version()
    yield check_easycat_version()
    yield from check_bot(bot)
    if bot.where == "local":
        yield check_microphone()
    yield check_journal_writable()
    yield check_disk_space()


def _print_report(subject: str, results: list[CheckResult]) -> None:
    table = Table(show_header=False, box=None, padding=(0, 1))
    table.add_column(style="bold", no_wrap=True)
    table.add_column()
    table.add_column(overflow="fold")
    for result in results:
        detail = escape(result.detail)
        if result.status == "fail":
            detail = f"[red]{detail}[/]"
        table.add_row(_MARKS[result.status], escape(result.name), detail)
        if result.fix:
            table.add_row("", "", f"  [dim]Fix:[/] {escape(result.fix)}")
        if result.code:
            command = f"easycat explain {result.code.removeprefix('EASYCAT_')}"
            table.add_row("", "", f"  [dim]More:[/] [cyan]{command}[/]")

    stderr_console.print(f"[bold]EasyCat doctor[/]: {escape(subject)}\n")
    stderr_console.print(table)
    failed, passed, skipped = (
        sum(result.status == status for result in results) for status in ("fail", "ok", "skip")
    )
    failures = f"[red]{failed} failed[/], " if failed else ""
    stderr_console.print(f"\n{failures}[green]{passed} passed[/], {skipped} skipped.")
