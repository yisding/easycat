"""``easycat serve TARGET [WHERE]`` finds a VoiceApp and runs it."""

from __future__ import annotations

import socket
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from easycat.app import VoiceApp

_BOT = "from easycat import VoiceApp\n\napp = VoiceApp(agent='assistant')\n"


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[list[dict[str, Any]]]:
    """Record ``VoiceApp.run`` calls, and undo the imports the command makes."""
    calls: list[dict[str, Any]] = []

    def record(self: VoiceApp, mode: str, **kwargs: Any) -> None:
        calls.append({"app": self, "mode": mode, **kwargs})

    monkeypatch.setattr(VoiceApp, "run", record)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("EASYCAT_DEV", raising=False)
    monkeypatch.delenv("EASYCAT_SERVE_TOKEN", raising=False)
    before = set(sys.modules)
    yield calls
    for name in set(sys.modules) - before:
        origin = getattr(sys.modules[name], "__file__", None)
        if origin is not None and Path(origin).is_relative_to(tmp_path):
            del sys.modules[name]


def test_serve_runs_the_app_in_a_file_in_the_browser(
    cli: CliRunner, typer_app, runs: list[dict[str, Any]], tmp_path: Path
) -> None:
    (tmp_path / "first_bot.py").write_text(_BOT, encoding="utf-8")

    result = cli.invoke(typer_app, ["serve", "first_bot.py"])

    assert result.exit_code == 0, result.output
    assert runs == [{"app": sys.modules["first_bot"].app, "mode": "browser"}]


def test_serve_imports_a_module_from_the_working_directory(
    cli: CliRunner, typer_app, runs: list[dict[str, Any]], tmp_path: Path
) -> None:
    package = tmp_path / "phone_bots"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "reception.py").write_text(_BOT.replace("app =", "desk ="), encoding="utf-8")

    result = cli.invoke(typer_app, ["serve", "phone_bots.reception:desk", "local"])

    assert result.exit_code == 0, result.output
    assert runs == [{"app": sys.modules["phone_bots.reception"].desk, "mode": "local"}]


def test_serve_file_can_import_its_neighbours(
    cli: CliRunner, typer_app, runs: list[dict[str, Any]], tmp_path: Path
) -> None:
    folder = tmp_path / "elsewhere"
    folder.mkdir()
    (folder / "greeting_text.py").write_text("NAME = 'assistant'\n", encoding="utf-8")
    (folder / "neighbour_bot.py").write_text(
        "from easycat import VoiceApp\nfrom greeting_text import NAME\n\n"
        "app = VoiceApp(agent=NAME)\n",
        encoding="utf-8",
    )

    result = cli.invoke(typer_app, ["serve", "elsewhere/neighbour_bot.py"])

    assert result.exit_code == 0, result.output
    assert len(runs) == 1


@pytest.mark.parametrize(
    ("where", "expected"),
    [
        ("browser", {"host": "0.0.0.0", "port": 9000}),
        ("websocket", {"host": "0.0.0.0", "port": 9000}),
        ("webtransport", {"host": "0.0.0.0", "port": 9000}),
        ("twilio", {"host": "0.0.0.0", "http_host": "0.0.0.0", "http_port": 9000}),
        ("telnyx", {"host": "0.0.0.0", "http_host": "0.0.0.0", "http_port": 9000}),
    ],
)
def test_serve_passes_host_and_port_to_each_place(
    cli: CliRunner,
    typer_app,
    runs: list[dict[str, Any]],
    tmp_path: Path,
    where: str,
    expected: dict[str, Any],
) -> None:
    (tmp_path / "ported_bot.py").write_text(_BOT, encoding="utf-8")

    result = cli.invoke(
        typer_app, ["serve", "ported_bot.py", where, "--host", "0.0.0.0", "--port", "9000"]
    )

    assert result.exit_code == 0, result.output
    assert runs == [{"app": sys.modules["ported_bot"].app, "mode": where, **expected}]


@pytest.mark.parametrize(("value", "dev"), [(None, False), ("0", False), ("1", True)])
def test_serve_dev_mode_comes_from_the_environment(
    cli: CliRunner,
    typer_app,
    runs: list[dict[str, Any]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    value: str | None,
    dev: bool,
) -> None:
    (tmp_path / "dev_bot.py").write_text(_BOT, encoding="utf-8")
    if value is not None:
        monkeypatch.setenv("EASYCAT_DEV", value)

    result = cli.invoke(typer_app, ["serve", "dev_bot.py"])

    assert result.exit_code == 0, result.output
    assert runs[0]["app"].dev is dev


@pytest.mark.parametrize(
    ("args", "problem", "next_step"),
    [
        (["missing_bot.py"], "No such file: missing_bot.py", "easycat serve bot.py"),
        (["missing_package.bot"], "No module named 'missing_package.bot'", "path/to/bot.py"),
        (["odd_bot.py:nope"], "has no attribute 'nope'", "easycat serve odd_bot.py:desk"),
        (["."], "No module named '.'", "path/to/bot.py"),
        ([""], "No module named ''", "path/to/bot.py"),
        (["odd_bot.py"], "is not a VoiceApp. Its type is str", "easycat serve odd_bot.py:desk"),
        (["odd_bot.py:unset"], "Its type is NoneType", "easycat serve odd_bot.py:desk"),
        (["empty_bot.py"], "has no attribute 'app'", "app = VoiceApp(agent=...)"),
        (["odd_bot.py:desk", "local", "--port", "1"], "--port do not apply", "microphone"),
        (["odd_bot.py:desk", "fax"], "'fax' is not one of", "'telnyx'"),
        ([], "Missing argument 'TARGET'", "easycat serve -h"),
    ],
)
def test_serve_errors_name_the_problem_and_the_next_step(
    cli: CliRunner,
    typer_app,
    runs: list[dict[str, Any]],
    tmp_path: Path,
    args: list[str],
    problem: str,
    next_step: str,
) -> None:
    (tmp_path / "odd_bot.py").write_text(
        "from easycat import VoiceApp\n\n"
        "app = 'hello'\nunset = None\ndesk = VoiceApp(agent='assistant')\n",
        encoding="utf-8",
    )
    (tmp_path / "empty_bot.py").write_text("", encoding="utf-8")

    result = cli.invoke(typer_app, ["serve", *args])

    assert result.exit_code == 2, result.output
    message = " ".join(result.output.replace("│", " ").split())
    assert problem in message
    assert next_step in message
    assert runs == []


def test_serve_leaves_errors_inside_the_target_alone(
    cli: CliRunner, typer_app, runs: list[dict[str, Any]], tmp_path: Path
) -> None:
    (tmp_path / "broken_bot.py").write_text("import not_installed_anywhere\n", encoding="utf-8")

    result = cli.invoke(typer_app, ["serve", "broken_bot"])

    assert isinstance(result.exception, ModuleNotFoundError)
    assert result.exception.name == "not_installed_anywhere"


@pytest.fixture
def real_bot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A bot file whose real ``VoiceApp.run`` is used."""
    bot = tmp_path / "real_bot.py"
    bot.write_text(_BOT, encoding="utf-8")
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.delenv("EASYCAT_SERVE_TOKEN", raising=False)
    monkeypatch.delenv("EASYCAT_DEBUG", raising=False)
    monkeypatch.setenv("EASYCAT_DEBUGGER_DISABLE", "1")
    yield str(bot)
    sys.modules.pop("real_bot", None)


def test_serve_reports_a_public_bind_without_a_token(
    cli: CliRunner, typer_app, real_bot: str
) -> None:
    result = cli.invoke(typer_app, ["serve", real_bot, "--host", "0.0.0.0"])

    assert result.exit_code == 2, result.output
    assert "Refusing to bind '0.0.0.0' without a token" in result.output
    assert "EASYCAT_SERVE_TOKEN" in result.output


def test_serve_names_the_extra_that_a_place_needs(
    cli: CliRunner, typer_app, real_bot: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "easycat._internal.extras._module_is_missing", lambda name: name == "aiohttp.web"
    )

    result = cli.invoke(typer_app, ["serve", real_bot, "browser"])

    assert result.exit_code == 4, result.output
    assert "EASYCAT_E202" in result.output
    assert "uv add 'easycat[browser]'" in result.output


def test_serve_leaves_an_import_error_without_a_code_alone(
    cli: CliRunner, typer_app, real_bot: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_factory(self: VoiceApp, mode: str, **_kwargs: Any) -> None:
        import not_installed_anywhere  # noqa: F401

    monkeypatch.setattr(VoiceApp, "run", broken_factory)

    result = cli.invoke(typer_app, ["serve", real_bot])

    assert isinstance(result.exception, ModuleNotFoundError)


@pytest.mark.integration_socket
def test_serve_reports_a_port_that_is_in_use(cli: CliRunner, typer_app, real_bot: str) -> None:
    with socket.socket() as other_program:
        other_program.bind(("127.0.0.1", 0))
        other_program.listen()
        port = str(other_program.getsockname()[1])

        result = cli.invoke(typer_app, ["serve", real_bot, "websocket", "--port", port])

    assert result.exit_code == 2, result.output
    message = " ".join(result.output.split())
    assert port in message
    assert "pass another --port" in message
