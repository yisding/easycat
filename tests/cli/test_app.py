"""Top-level CLI surface: --version, --help, journey menu.

Also guards the ``--version`` fast path in ``easycat/cli/__init__.py``
that short-circuits before importing Typer/Rich.
"""

from __future__ import annotations

import re
import subprocess
import sys
from io import StringIO

from rich.console import Console
from typer.main import get_command
from typer.testing import CliRunner

import easycat.cli._app as cli_app
from easycat.cli._app import _COMMAND_TEXT, _JOURNEY_SECTIONS, _register_commands, app

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def _render_rich_markup(markup: str) -> str:
    stream = StringIO()
    Console(file=stream, force_terminal=False, no_color=True, width=120).print(markup)
    return stream.getvalue()


def _registered_top_level_command_names() -> set[str]:
    command_names = {command.name for command in app.registered_commands}
    command_names.update(group.name for group in app.registered_groups)
    command_names.discard(None)
    return command_names


def _registered_top_level_command_help() -> dict[str, str]:
    help_by_name = {
        command.name: command.help
        for command in app.registered_commands
        if command.name is not None
    }
    help_by_name.update(
        {group.name: group.help for group in app.registered_groups if group.name is not None}
    )
    return help_by_name


def _journey_menu_command_names(output: str) -> set[str]:
    plain_output = ANSI_ESCAPE_RE.sub("", output)
    return set(re.findall(r"^    ([a-z][a-z0-9-]*)(?=\s{2,})", plain_output, re.MULTILINE))


def test_journey_menu_command_names_parse_rendered_rich_markup() -> None:
    rendered = _render_rich_markup(
        "    [green]init[/]        Scaffold a new project from a template\n"
        "    [green]demo-command[/]  Example command not registered in the app\n"
        "Run [cyan]easycat explain CODE[/] for errors\n"
    )

    assert "[green]" not in rendered
    assert _journey_menu_command_names(rendered) == {"demo-command", "init"}


def test_version(cli: CliRunner) -> None:
    result = cli.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert "easycat" in result.stdout


def test_short_version_flag(cli: CliRunner) -> None:
    result = cli.invoke(app, ["-V"])
    assert result.exit_code == 0


def test_help_renders(cli: CliRunner) -> None:
    result = cli.invoke(app, ["--help"])
    normalized = re.sub(r"\s+", " ", result.stdout)

    assert result.exit_code == 0
    assert "EasyCat" in result.stdout
    assert "Run easycat explain json-schema for CLI JSON" in normalized
    assert "configured credentials" in normalized
    assert "network liveness" in normalized
    assert "Run validation checks and inspect validation reports" in result.stdout
    assert "Look up errors and CLI schema topics" in result.stdout
    missing = sorted(
        command_name
        for command_name in _registered_top_level_command_names()
        if command_name not in result.stdout
    )
    assert not missing, "Help output missing registered commands: " + ", ".join(missing)


def test_registered_help_uses_command_text_table() -> None:
    _register_commands()

    expected_help = {name: text.help for name, text in _COMMAND_TEXT.items()}
    assert _registered_top_level_command_help() == expected_help


def test_journey_sections_cover_command_text_table_once() -> None:
    command_names = [
        command_name
        for _, section_command_names in _JOURNEY_SECTIONS
        for command_name in section_command_names
    ]
    seen: set[str] = set()
    duplicates: set[str] = set()
    for command_name in command_names:
        if command_name in seen:
            duplicates.add(command_name)
        seen.add(command_name)

    assert not duplicates, "Journey menu has duplicate commands: " + ", ".join(sorted(duplicates))
    assert set(command_names) == set(_COMMAND_TEXT)


def test_explain_lives_in_debug_section_not_scaffold() -> None:
    # WP16 re-files ``explain`` from Scaffold into the debug menu so the
    # symptom-first router sits next to the journal tooling it points at.
    sections = dict(_JOURNEY_SECTIONS)
    assert "explain" in sections["Debug with the journal"]
    assert "explain" not in sections["Scaffold"]


def test_cli_app_docstring_tracks_journey_sections() -> None:
    docstring = cli_app.__doc__ or ""

    for section, _ in _JOURNEY_SECTIONS:
        assert section in docstring
    assert "Scaffold* and *Debug with the journal*" not in docstring


def test_journal_group_registers_grep_subcommand() -> None:
    _register_commands()
    assert "journal" in _registered_top_level_command_names()
    journal_group = get_command(app).commands["journal"]
    assert "grep" in journal_group.commands


def test_journal_group_registers_follow_subcommand() -> None:
    # WP9 adds ``journal follow`` as a subcommand only (no duplicate journal
    # command-text/journey entry) plus a distinct top-level ``tail`` alias.
    _register_commands()
    journal_group = get_command(app).commands["journal"]
    assert "follow" in journal_group.commands
    assert "tail" in _registered_top_level_command_names()
    # ``follow`` is a subcommand, not a top-level command name.
    assert "follow" not in _registered_top_level_command_names()


def test_journal_group_registers_promote_subcommand() -> None:
    # WP14 adds ``journal promote`` as a subcommand only (no duplicate journal
    # command-text/journey entry and no new top-level command name).
    _register_commands()
    journal_group = get_command(app).commands["journal"]
    assert "promote" in journal_group.commands
    assert "promote" not in _registered_top_level_command_names()
    assert "promote" not in _COMMAND_TEXT


def test_journal_command_text_registered_exactly_once() -> None:
    # WP8 owns the single ``journal`` command-surface registration; later
    # work packages add only subcommands and must not re-add this entry.
    assert "journal" in _COMMAND_TEXT
    journey_names = [name for _, section_names in _JOURNEY_SECTIONS for name in section_names]
    assert journey_names.count("journal") == 1


def test_journey_menu(cli: CliRunner) -> None:
    """Bare ``easycat`` prints the journey menu listing implemented commands."""
    result = cli.invoke(app, [])
    normalized = re.sub(r"\s+", " ", result.stdout)
    assert result.exit_code == 0
    assert "Scaffold" in result.stdout
    assert "Debug with the journal" in result.stdout
    assert "configured credentials, and provider network liveness" in normalized
    assert "keyless offline console" in normalized
    assert "--live explicitly enables a provider" in normalized
    assert "Route a call problem by symptom, or look up an error code" in result.stdout
    assert "cargo --explain" not in result.stdout
    assert "List captured debug bundles and crash dumps" in result.stdout
    assert "Summarise a debug bundle or SQLite journal" in result.stdout
    assert "Run validation checks and inspect validation reports" in result.stdout
    assert "Run validation checks and inspect reports" not in result.stdout
    assert "Docs: https://yisding.github.io/easycat/" in result.stdout
    assert "easycat explain json-schema" in result.stdout
    missing = sorted(
        command_name
        for command_name in _registered_top_level_command_names()
        if command_name not in result.stdout
    )
    assert not missing, "Journey menu missing registered commands: " + ", ".join(missing)
    stale = sorted(
        _journey_menu_command_names(result.stdout) - _registered_top_level_command_names()
    )
    assert not stale, "Journey menu advertises unregistered commands: " + ", ".join(stale)


# ── Fast-path guard ──────────────────────────────────────────────


def test_python_m_easycat_delegates_to_cli() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "easycat", "--version"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.startswith("easycat ")


def test_version_fast_path_skips_typer_and_rich() -> None:
    """The ``easycat --version`` fast path must not import Typer or Rich.

    This test runs the CLI in a subprocess (so module caches are cold)
    and asserts that after the entry point completes, ``typer`` and
    ``rich`` were never imported.  A regression here means the ~300ms
    Typer/Rich import cost crept back into the critical path.
    """
    script = (
        "import sys\n"
        "sys.argv = ['easycat', '--version']\n"
        "from easycat.cli import main\n"
        "main()\n"
        "print('typer:', 'typer' in sys.modules)\n"
        "print('rich:', 'rich' in sys.modules)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "easycat" in proc.stdout
    assert "typer: False" in proc.stdout, (
        "`easycat --version` is importing Typer — the fast path regressed.\n"
        f"stdout:\n{proc.stdout}"
    )
    assert "rich: False" in proc.stdout, (
        f"`easycat --version` is importing Rich — the fast path regressed.\nstdout:\n{proc.stdout}"
    )


def test_version_fast_path_matches_typer_path() -> None:
    """Fast-path output must exactly match the Typer-path output.

    If someone changes the Typer ``--version`` callback without
    updating the fast path (or vice versa), users see inconsistent
    output depending on whether they pass ``--version`` alone or as
    part of a larger invocation.
    """
    fast = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; sys.argv = ['easycat', '--version']; "
                "from easycat.cli import main; main()"
            ),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    typer_path = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; sys.argv = ['easycat', '--version']; "
                "from easycat.cli._app import main; main()"
            ),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert fast.stdout.strip() == typer_path.stdout.strip()
