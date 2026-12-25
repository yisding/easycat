"""``easycat serve`` finds a VoiceApp and runs it."""

from __future__ import annotations

import socket
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from easycat.app import VoiceApp
from easycat.cli._app import app

pytestmark = pytest.mark.usefixtures("bot_file")


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> list[tuple[VoiceApp, str, dict[str, Any]]]:
    """Return the calls of ``VoiceApp.run``, which does nothing here."""
    calls: list[tuple[VoiceApp, str, dict[str, Any]]] = []
    monkeypatch.setattr(
        VoiceApp, "run", lambda self, where, **options: calls.append((self, where, options))
    )
    return calls


def _refusal(cli: CliRunner, *arguments: str) -> tuple[int, str]:
    result = cli.invoke(app, ["serve", *arguments])
    return result.exit_code, " ".join(result.stderr.replace("│", " ").split())


def test_a_file_runs_in_the_browser(cli: CliRunner, runs: list[Any]) -> None:
    result = cli.invoke(app, ["serve", "bot.py"])

    assert result.exit_code == 0, result.output
    assert runs == [(sys.modules["bot"].app, "browser", {})]


def test_a_module_and_the_name_of_its_app(cli: CliRunner, runs: list[Any], bot_file: Path) -> None:
    package = bot_file.with_name("phone_bots")
    package.mkdir()
    (package / "__init__.py").touch()
    bot_file.rename(package / "reception.py")

    result = cli.invoke(app, ["serve", "phone_bots.reception:hosted", "local"])

    assert result.exit_code == 0, result.output
    assert runs == [(sys.modules["phone_bots.reception"].hosted, "local", {})]


def test_a_file_can_import_its_neighbours(cli: CliRunner, runs: list[Any], tmp_path: Path) -> None:
    folder = tmp_path / "elsewhere"
    folder.mkdir()
    (folder / "greeting_text.py").write_text("NAME = 'assistant'\n")
    (folder / "neighbour_bot.py").write_text(
        "from easycat import VoiceApp\nfrom greeting_text import NAME\n\napp = VoiceApp(NAME)\n"
    )

    result = cli.invoke(app, ["serve", "elsewhere/neighbour_bot.py"])

    assert result.exit_code == 0, result.output
    assert len(runs) == 1


@pytest.mark.parametrize("where", ["browser", "websocket", "webtransport", "twilio", "telnyx"])
def test_a_server_gets_the_address(where: str, cli: CliRunner, runs: list[Any]) -> None:
    result = cli.invoke(app, ["serve", "bot.py", where, "--host", "0.0.0.0", "--port", "9000"])

    assert result.exit_code == 0, result.output
    assert runs == [(sys.modules["bot"].app, where, {"host": "0.0.0.0", "port": 9000})]


@pytest.mark.parametrize(
    ("arguments", "problem", "next_step"),
    [
        (["gone.py"], "No such file: gone.py", "easycat serve bot.py"),
        (["gone.bot"], "No module named 'gone.bot'", "path/to/bot.py"),
        (["."], "No module named '.'", "path/to/bot.py"),
        ([""], "No module named ''", "path/to/bot.py"),
        (["odd.py"], "is not a VoiceApp. Its type is str", "easycat serve odd.py:desk"),
        (["odd.py:unset"], "Its type is NoneType", "easycat serve odd.py:desk"),
        (["odd.py:nope"], "has no attribute 'nope'", "easycat serve odd.py:desk"),
        (["empty.py"], "has no attribute 'app'", "app = VoiceApp(agent)"),
        (["bot.py", "local", "--port", "1"], "local is not a server", "no --host or --port"),
        (["bot.py", "fax"], "'fax' is not one of", "'telnyx'"),
        ([], "Name the file of your bot", "easycat serve bot.py"),
    ],
)
def test_a_refusal_names_the_problem_and_the_next_step(
    arguments: list[str],
    problem: str,
    next_step: str,
    cli: CliRunner,
    runs: list[Any],
    tmp_path: Path,
) -> None:
    (tmp_path / "odd.py").write_text(
        "from easycat import VoiceApp\n\n"
        "app = 'hello'\nunset = None\ndesk = VoiceApp('assistant')\n"
    )
    (tmp_path / "empty.py").touch()

    exit_code, message = _refusal(cli, *arguments)

    assert exit_code == 2
    assert problem in message
    assert next_step in message
    assert runs == []


@pytest.mark.parametrize("target", ["bot", "bot.py"])
def test_an_error_of_the_bot_keeps_its_traceback(
    target: str, cli: CliRunner, bot_file: Path
) -> None:
    bot_file.write_text("import not_installed_anywhere\n")

    result = cli.invoke(app, ["serve", target])

    assert isinstance(result.exception, ModuleNotFoundError)
    assert result.exception.name == "not_installed_anywhere"


class TestInAProject:
    """``easycat init`` writes ``[tool.easycat]``, so there is nothing to name."""

    @pytest.fixture(autouse=True)
    def project(self, bot_file: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        monkeypatch.delenv("SUPPORT_DESK_URL", raising=False)
        bot_file.with_name("pyproject.toml").write_text(
            '[tool.easycat]\napp = "bot.py"\nwhere = "text"\nrequired_env = ["SUPPORT_DESK_URL"]\n'
        )
        return bot_file.parent

    def test_it_runs_when_every_variable_is_set(
        self, cli: CliRunner, runs: list[Any], project: Path
    ) -> None:
        (project / ".env").write_text("SUPPORT_DESK_URL=https://desk.example.com\n")

        result = cli.invoke(app, ["serve"])

        assert result.exit_code == 0, result.output
        assert [(where, options) for _, where, options in runs] == [("text", {})]

    @pytest.mark.parametrize("line", ["", "SUPPORT_DESK_URL=wss://your-public-host.example\n"])
    def test_a_variable_that_is_missing_or_still_an_example(
        self, line: str, cli: CliRunner, runs: list[Any], project: Path
    ) -> None:
        (project / ".env").write_text(line)

        exit_code, message = _refusal(cli)

        assert exit_code == 3
        assert "EASYCAT_E210" in message
        assert "SUPPORT_DESK_URL" in message
        assert runs == []

    def test_another_bot_does_not_need_them(self, cli: CliRunner, runs: list[Any]) -> None:
        result = cli.invoke(app, ["serve", "bot.py:hosted"])

        assert result.exit_code == 0, result.output
        assert [where for _, where, _ in runs] == ["browser"]

    @pytest.mark.parametrize(
        ("table", "problem"),
        [
            ('[tool.easycat]\napp = "bot.py"\n', "needs app, the file of your bot; where, one of"),
            (
                '[tool.easycat]\napp = "bot.py"\nwhere = "fax"\nrequired_env = []\n',
                "one of browser",
            ),
            ("[tool.easycat\n", "Cannot read pyproject.toml"),
        ],
    )
    def test_a_table_with_a_mistake(
        self, table: str, problem: str, cli: CliRunner, project: Path
    ) -> None:
        (project / "pyproject.toml").write_text(table)

        exit_code, message = _refusal(cli)

        assert exit_code == 2
        assert problem in message


class TestWithTheRealRun:
    @pytest.fixture(autouse=True)
    def quiet(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("EASYCAT_SERVE_TOKEN", raising=False)
        monkeypatch.delenv("EASYCAT_DEBUG", raising=False)
        monkeypatch.setenv("EASYCAT_DEBUGGER_DISABLE", "1")

    def test_a_public_address_needs_a_token(
        self, cli: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("easycat.session._resolve.is_installed", lambda _module: True)

        exit_code, message = _refusal(cli, "bot.py", "--host", "0.0.0.0")

        assert exit_code == 2
        assert "Refusing to listen on '0.0.0.0' without a token" in message
        assert "EASYCAT_SERVE_TOKEN" in message

    def test_a_missing_extra(self, cli: CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("easycat.session._resolve.is_installed", lambda name: name != "aiortc")

        exit_code, message = _refusal(cli, "bot.py", "browser")

        assert exit_code == 4
        assert "EASYCAT_E202" in message
        assert "uv add 'easycat[browser]'" in message

    def test_a_key_from_an_example_is_refused(
        self, cli: CliRunner, no_keys: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("easycat.session._resolve.is_installed", lambda _module: True)
        monkeypatch.setenv("DEEPGRAM_API_KEY", "your-deepgram-key")
        monkeypatch.setenv("CARTESIA_API_KEY", "ck-1")

        exit_code, message = _refusal(cli, "bot.py:hosted")

        assert exit_code == 3
        assert "Missing API key: DEEPGRAM_API_KEY" in message

    @pytest.mark.integration_socket
    def test_a_port_that_is_in_use(self, cli: CliRunner) -> None:
        with socket.socket() as other_program:
            other_program.bind(("127.0.0.1", 0))
            other_program.listen()
            port = str(other_program.getsockname()[1])

            exit_code, message = _refusal(cli, "bot.py", "websocket", "--port", port)

        assert exit_code == 2
        assert port in message
        assert "pass another --port" in message
