"""``easycat`` itself: its one flat list of commands, its help, and its version."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest
from typer.main import get_command
from typer.testing import CliRunner

import easycat.cli
from easycat.cli._app import app
from easycat.cli._docs import SITE, docs_page

COMMANDS = [
    *("demo", "init", "doctor", "serve", "explain"),
    *("list", "show", "debug", "latency", "diff", "grep", "tail", "replay", "export", "promote"),
]


@pytest.mark.parametrize("arguments", [[], ["--help"], ["-h"]], ids=["nothing", "--help", "-h"])
def test_help_lists_every_command(arguments: list[str], cli: CliRunner) -> None:
    result = cli.invoke(app, arguments)

    assert result.exit_code == 0
    assert re.findall(r"^│ ([a-z]+) ", result.stdout, re.MULTILINE) == COMMANDS
    assert f"Docs: {SITE}" in result.stdout


@pytest.mark.parametrize("name", COMMANDS)
def test_each_command_explains_itself(name: str, cli: CliRunner) -> None:
    result = cli.invoke(app, [name, "--help"])
    assert result.exit_code == 0

    command = get_command(app).commands[name]
    first_line = command.help.splitlines()[0]
    assert first_line.endswith(".")
    assert len(first_line) <= 72, "It would be cut off in the list of commands."
    assert [o.name for o in command.params if o.name != "help" and not o.help] == []


@pytest.mark.parametrize(
    "command", [["-m", "easycat"], ["-c", "import easycat.cli as c; c.main()"]]
)
def test_the_version(command: list[str]) -> None:
    result = subprocess.run(
        [sys.executable, *command, "--version"], capture_output=True, text=True, check=True
    )

    assert re.fullmatch(r"easycat \S+\n", result.stdout)


def _linked_pages() -> set[str]:
    """Return every page of the site that EasyCat's code and templates name."""
    package = Path(easycat.cli.__file__).parents[1]
    texts = [path.read_text() for path in package.rglob("*") if path.suffix in {".py", ".md"}]
    addresses = {
        address for text in texts for address in re.findall(re.escape(SITE) + r"[\w/.-]*", text)
    }
    named = {docs_page(page) for text in texts for page in re.findall(r'docs_page\("(.+?)"', text)}
    return addresses | named


def test_every_link_leads_to_a_page_of_the_site() -> None:
    root = Path(__file__).parents[2]
    pages = re.findall(r"[\w/.-]+\.md", (root / "mkdocs.yml").read_text())
    on_the_site = {docs_page(page) for page in pages if (root / "docs" / page).exists()}

    assert len(_linked_pages()) >= 5
    assert _linked_pages() - on_the_site == set()
