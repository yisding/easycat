"""``easycat explain`` prints what is known about an error code or a topic."""

from __future__ import annotations

import json
import re

import pytest
from typer.testing import CliRunner

from easycat.cli._app import app
from easycat.cli._errors import _EXIT_CODES
from easycat.cli.diagnose._topics import TOPICS
from easycat.cli.scaffold._schema import CONFIG_KEYS, parse_config
from easycat.errors import REGISTRY, all_codes


def _explain(cli: CliRunner, subject: str) -> str:
    result = cli.invoke(app, ["explain", subject])
    assert result.exit_code == 0, result.output
    return result.stdout


@pytest.mark.parametrize("name", ["E202", "e202", "EASYCAT_E202"])
def test_a_code(name: str, cli: CliRunner) -> None:
    shown = _explain(cli, name)

    assert "EASYCAT_E202" in shown
    assert "Cause" in shown
    assert "uv add 'easycat[openai-agents]'" in shown


def test_every_code_and_topic_is_listed_and_can_be_looked_up(cli: CliRunner) -> None:
    listed = cli.invoke(app, ["explain"])
    assert listed.exit_code == 0

    for name in [*all_codes(), *TOPICS]:
        assert name in listed.stdout
        assert name in _explain(cli, name)


def test_no_text_shows_how_its_values_are_formatted(cli: CliRunner) -> None:
    """``{timeout:.1f}`` means nothing to a reader. ``<timeout>`` does."""
    texts = [
        text
        for entry in REGISTRY.values()
        for text in (entry.readable().headline, entry.readable().fix)
    ]

    assert [text for text in texts if re.search(r"\{\w+[!:}]", text)] == []
    assert "<timeout>" in _explain(cli, "E301")


def test_a_code_that_does_not_exist(cli: CliRunner) -> None:
    result = cli.invoke(app, ["explain", "E20"])

    assert result.exit_code == 2
    assert "EASYCAT_E501" in result.stderr
    assert "Did you mean" in result.stderr


def test_the_exit_codes_that_the_commands_use_are_explained() -> None:
    explained = set(re.findall(r"^\d+", TOPICS["exit-codes"].body, re.MULTILINE))

    assert explained == {str(code) for code in {0, 1, 5, 6, 101, 130, *_EXIT_CODES.values()}}


def test_the_init_schema_topic_shows_every_key_with_a_value_that_works() -> None:
    body = TOPICS["init-schema"].body
    example = re.sub(r"  //.*", "", body[body.index("{") : body.index("}") + 1])

    config = json.loads(example)

    assert list(config) == list(CONFIG_KEYS)
    assert parse_config(json.dumps(config)).stt == "deepgram/flux"


def _commands_in(topic: str) -> list[list[str]]:
    """Return the arguments of each ``easycat`` command that a topic tells you to run."""
    lines = re.findall(r"easycat ([\w-]+(?: [\w.-]+)*)", TOPICS[topic].body)
    return [line.split() for line in lines]


def test_troubleshooting_names_commands_and_options_that_exist(cli: CliRunner) -> None:
    commands = _commands_in("troubleshooting")
    assert ["grep", "PATH", "--query", ".", "--regex", "--errors"] in commands

    for arguments in commands:
        # Typer reads the options in front of --help, so a wrong one is an error.
        result = cli.invoke(app, [*arguments, "--help"])
        assert result.exit_code == 0, f"easycat {' '.join(arguments)}: {result.output}"
