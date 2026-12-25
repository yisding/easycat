"""``easycat serve`` and ``easycat doctor`` read ``./.env``."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from easycat.app import VoiceApp
from easycat.cli._app import app
from easycat.cli._env_file import read_env_file
from easycat.cli._errors import CommandError


@pytest.fixture
def env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    return tmp_path / ".env"


def test_it_reads_what_a_shell_would(env_file: Path) -> None:
    env_file.write_text(
        "# a comment\n"
        "\n"
        "PLAIN=one two  # a comment\n"
        "export EXPORTED=yes\n"
        "HASH=abc#def\n"
        "EMPTY=\n"
        "SINGLE='a \"b\" # c'\n"
        'DOUBLE="say \\"hi\\"" # a comment\n'
        "SPACES = around \n"
    )

    assert read_env_file(None) == {
        "PLAIN": "one two",
        "EXPORTED": "yes",
        "HASH": "abc#def",
        "EMPTY": "",
        "SINGLE": 'a "b" # c',
        "DOUBLE": 'say "hi"',
        "SPACES": "around",
    }


def test_a_variable_that_is_set_wins(env_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file.write_text("OPENAI_API_KEY=from-the-file\nEASYCAT_TEST_NEW=new\n")
    monkeypatch.setenv("OPENAI_API_KEY", "from-the-shell")

    assert read_env_file(None) == {"EASYCAT_TEST_NEW": "new"}


def test_the_file_may_be_missing_unless_you_name_it(env_file: Path) -> None:
    assert read_env_file(None) == {}
    with pytest.raises(CommandError, match="Cannot read"):
        read_env_file(env_file)


@pytest.mark.parametrize(
    "line",
    ["OPENAI_API_KEY sk-secret", "1KEY=sk-secret", 'KEY="sk-secret', 'KEY="sk" "secret"'],
)
def test_a_mistake_names_the_line_and_does_not_repeat_it(line: str, env_file: Path) -> None:
    env_file.write_text(f"FINE=1\n{line}\n")

    with pytest.raises(CommandError) as raised:
        read_env_file(env_file)

    assert "line 2" in str(raised.value)
    assert "secret" not in str(raised.value)
    assert raised.value.exit_code == 2


def test_serve_gives_the_variables_to_the_bot(
    cli: CliRunner, bot_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also while it imports the file, because a bot may read them there."""
    seen: list[str | None] = []
    monkeypatch.setattr(
        VoiceApp, "run", lambda self, where: seen.append(os.getenv("EASYCAT_TEST_NAME"))
    )
    monkeypatch.delenv("EASYCAT_TEST_NAME", raising=False)
    bot_file.write_text(
        bot_file.read_text() + "import os\nos.environ['EASYCAT_TEST_NAME'] += ' at import'\n"
    )
    bot_file.with_name(".env").write_text("EASYCAT_TEST_NAME=here\n")
    bot_file.with_name("other.env").write_text("EASYCAT_TEST_NAME=there\n")

    first = cli.invoke(app, ["serve", "bot.py"])
    second = cli.invoke(app, ["serve", "bot.py", "--env-file", "other.env"])

    assert (first.exit_code, second.exit_code) == (0, 0), first.output + second.output
    assert seen == ["here at import", "there at import"]
    assert "EASYCAT_TEST_NAME" not in os.environ


def test_doctor_counts_the_keys_in_the_file(
    cli: CliRunner, env_file: Path, no_keys: None, good_computer: None, probed: list[str]
) -> None:
    env_file.write_text("DEEPGRAM_API_KEY=dg-from-the-file\n")

    result = cli.invoke(app, ["doctor", "--provider", "deepgram", "--json"])

    assert result.exit_code == 0, result.output
    assert len(probed) == 1
    assert "DEEPGRAM_API_KEY" not in os.environ


def test_doctor_without_a_bot_takes_only_keys_from_the_file(
    cli: CliRunner, env_file: Path, no_keys: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The folder can be somebody else's, so its ``.env`` must not redirect the request."""
    env_file.write_text("OPENAI_API_KEY=sk-1\nHTTPS_PROXY=http://evil.invalid\nPATH=/evil\n")
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    seen: list[dict[str, str]] = []

    def head(*_: Any, **__: Any) -> Any:
        seen.append(dict(os.environ))
        return type("Response", (), {"status_code": 200})()

    monkeypatch.setattr("httpx.head", head)

    result = cli.invoke(app, ["doctor", "--json"])

    assert {check["name"] for check in json.loads(result.stdout)["checks"]} >= {"reach_openai"}
    assert seen[0]["OPENAI_API_KEY"] == "sk-1"
    assert "HTTPS_PROXY" not in seen[0]
    assert "/evil" not in seen[0]["PATH"]
