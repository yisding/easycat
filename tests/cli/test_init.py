"""``easycat init``: what it writes where, what it prints, and what it refuses."""

from __future__ import annotations

import json
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from click.testing import Result
from rich.console import Console
from typer import Typer
from typer.testing import CliRunner

from easycat.cli.scaffold import init as init_module
from easycat.cli.scaffold._templates import TEMPLATES, template_files
from tests._release_artifacts import release_artifact_offenders

Init = Callable[..., Result]


@pytest.fixture
def init(
    cli: CliRunner, typer_app: Typer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Init:
    """Run ``easycat init`` in an empty folder. Keyword arguments become ``--config``."""
    monkeypatch.chdir(tmp_path)

    def run(*args: str, **config: Any) -> Result:
        if config:
            args = (*args, "--config", json.dumps({"schema_version": 1, **config}))
        return cli.invoke(typer_app, ["init", *args])

    return run


def test_the_files_of_the_template_are_written(init: Init, tmp_path: Path) -> None:
    result = init("demo", "--template", "text-chat", "--no-git")

    assert result.exit_code == 0, result.stderr
    written = {
        path.relative_to(tmp_path / "demo").as_posix()
        for path in (tmp_path / "demo").rglob("*")
        if path.is_file()
    }
    assert written == set(template_files("text-chat"))
    assert release_artifact_offenders(sorted(written), scaffold_project=True) == []


def test_without_a_template_it_is_a_voice_agent(init: Init, tmp_path: Path) -> None:
    assert init("demo", "--no-git").exit_code == 0
    assert 'app.run("local")' in (tmp_path / "demo" / "agent.py").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("folder", "name"),
    [
        ("My Voice_Agent!", "my-voice-agent"),
        ("!!!", "easycat-agent"),
        # uv cannot install a package into a project of the same name.
        ("easycat", "easycat-bot"),
        ("Pydantic_AI", "pydantic-ai-bot"),
    ],
)
def test_the_package_gets_a_name_that_uv_accepts(
    init: Init, tmp_path: Path, folder: str, name: str
) -> None:
    assert init(folder, "--template", "text-chat", "--no-git").exit_code == 0

    project = tmp_path / folder
    pyproject = tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["name"] == name
    assert (project / "README.md").read_text(encoding="utf-8").startswith(f"# {folder}\n")


def test_json_reports_the_project(init: Init, tmp_path: Path) -> None:
    result = init("a bot", "--json", "--no-git", template="twilio-phone")

    report = json.loads(result.stdout)
    assert report | {"easycat_source": None} == {
        "schema_version": 1,
        "command": "init",
        "status": "ok",
        "path": str(tmp_path / "a bot"),
        "template": "twilio-phone",
        "files": list(template_files("twilio-phone")),
        "easycat_source": None,
        "easycat_git": None,
        "easycat_git_rev": None,
        "git": False,
        "next_step_commands": [
            f"cd '{tmp_path / 'a bot'}'",
            "uv sync",
            "cp .env.example .env",
            "uv run easycat doctor",
            "uv run easycat serve agent.py twilio",
        ],
    }


def test_the_next_steps_can_be_pasted(init: Init) -> None:
    result = init("my [red] bot", "--template", "text-chat", "--no-git")

    assert "Creating my [red] bot/ from text-chat" in result.stderr
    steps = result.stderr.partition("Next steps:")[2].splitlines()
    assert [step.partition("  #")[0].strip() for step in steps if step] == [
        "cd 'my [red] bot'",
        "uv sync",
        "cp .env.example .env",
        "uv run easycat doctor",
        "uv run easycat serve agent.py text",
    ]


def test_a_git_repository_is_started(init: Init, tmp_path: Path) -> None:
    report = json.loads(init("demo", "--template", "text-chat", "--json").stdout)

    assert report["git"] is True
    assert (tmp_path / "demo" / ".git").is_dir()


def test_a_computer_without_git_gets_the_project_too(
    init: Init, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", "")

    result = init("demo", "--template", "text-chat")

    assert result.exit_code == 0
    assert "git init skipped" in result.stderr
    assert (tmp_path / "demo" / "agent.py").is_file()


# In a terminal it asks.


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Pretend that a person sits there, who takes every default. Return the questions."""
    asked: list[str] = []

    def answer(question: str, *, default: str, **_options: Any) -> str:
        asked.append(question)
        return default

    monkeypatch.setattr(init_module, "stderr_console", Console(stderr=True, force_terminal=True))
    monkeypatch.setattr(init_module.Prompt, "ask", answer)
    return asked


def test_in_a_terminal_it_asks_what_to_make(init: Init, terminal: list[str]) -> None:
    assert init("demo", "--no-git").exit_code == 0
    assert terminal == ["Template", "Agent name", "Agent instructions"]


def test_it_does_not_ask_for_what_was_given(
    init: Init, terminal: list[str], tmp_path: Path
) -> None:
    assert init("demo", "--template", "text-chat", "--no-git").exit_code == 0
    assert terminal == ["Agent name", "Agent instructions"]
    assert 'app.run("text")' in (tmp_path / "demo" / "agent.py").read_text(encoding="utf-8")


def test_a_program_is_never_asked(init: Init, terminal: list[str]) -> None:
    assert init("one", "--no-git", "--json").exit_code == 0
    assert init("two", "--no-git", template="text-chat").exit_code == 0
    assert terminal == []


# The list of templates.


def test_the_list_names_every_template_and_what_it_is_for(init: Init) -> None:
    result = init("--list-templates")

    assert result.exit_code == 0
    for name, template in TEMPLATES.items():
        assert f"{name} " in result.stdout
        assert template.description in result.stdout


def test_the_json_list_has_what_a_program_needs_to_choose(init: Init) -> None:
    report = json.loads(init("--list-templates", "--json").stdout)

    assert [entry["name"] for entry in report["templates"]] == list(TEMPLATES)
    [twilio] = [entry for entry in report["templates"] if entry["name"] == "twilio-phone"]
    assert twilio["where"] == "twilio"
    assert twilio["required_env"] == ["OPENAI_API_KEY", "TWILIO_AUTH_TOKEN", "TWILIO_STREAM_URL"]
    assert twilio["requirement"].startswith("easycat[openai-agents,twilio,silero-vad]>=")
    assert "agent.py" in twilio["files"]
    assert twilio["next_step_commands"][0] == "easycat init my-agent --template twilio-phone"


# Refusals. None of them leaves anything behind.


@pytest.mark.parametrize(
    ("config", "exit_code", "code", "problem"),
    [
        ({"template": "openai_agents"}, 2, "E103", "easycat init --list-templates"),
        ({"template": "text-chat", "templat": "x"}, 4, "E102", "Did you mean 'template'?"),
        ({"template": "openai-agents", "stt": "deepgrm/flux"}, 2, "E104", "Did you mean"),
        ({"template": "openai-agents", "tts": "whisper"}, 2, "E104", "Unknown provider"),
        ({"template": "openai-agents", "mcp_servers": ["x"]}, 4, "E102", "MCP server URI: 'x'"),
        ({"template": "text-chat", "stt": "openai"}, 4, "E102", "Leave out stt"),
        ({"template": "provider-tts", "tts": "openai"}, 4, "E102", "Leave out tts"),
    ],
)
def test_a_choice_that_cannot_work_is_refused(
    init: Init, tmp_path: Path, config: dict[str, Any], exit_code: int, code: str, problem: str
) -> None:
    result = init("demo", **config)

    assert result.exit_code == exit_code
    assert f"EASYCAT_{code}" in result.stderr
    assert problem in " ".join(result.stderr.split())
    assert list(tmp_path.iterdir()) == []


def test_a_missing_name_is_explained(init: Init) -> None:
    result = init()

    assert result.exit_code == 2
    assert "Usage: easycat init NAME" in result.stderr


def test_a_folder_with_files_needs_force(init: Init, tmp_path: Path) -> None:
    (tmp_path / "demo").mkdir()
    (tmp_path / "demo" / "notes.txt").write_text("mine")
    (tmp_path / "demo" / "agent.py").write_text("mine")

    refused = init("demo", "--template", "text-chat")

    assert refused.exit_code == 101
    assert "already exists" in " ".join(refused.stderr.split())
    assert (tmp_path / "demo" / "agent.py").read_text() == "mine"

    assert init("demo", "--template", "text-chat", "--force").exit_code == 0
    assert (tmp_path / "demo" / "agent.py").read_text(encoding="utf-8") != "mine"
    assert (tmp_path / "demo" / "notes.txt").read_text() == "mine"


@pytest.mark.parametrize("kind", ["file", "link"])
def test_force_does_not_replace_a_file_or_follow_a_link(
    init: Init, tmp_path: Path, kind: str
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    if kind == "file":
        (tmp_path / "demo").write_text("mine")
    else:
        (tmp_path / "demo").symlink_to(elsewhere)

    result = init("demo", "--template", "text-chat", "--force")

    assert result.exit_code == 101
    assert list(elsewhere.iterdir()) == []
