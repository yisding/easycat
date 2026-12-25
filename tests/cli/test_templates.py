"""What each project template of ``easycat init`` contains."""

from __future__ import annotations

import ast
import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet

from easycat import VoiceApp, _provider_registry
from easycat.app import AppCheck
from easycat.cli.scaffold import _templates
from easycat.cli.scaffold._templates import TEMPLATES, template_files
from easycat.testing import ScriptedAgent
from tests.cli._projects import load_agent_py, render, write

_VOICE = [name for name, template in TEMPLATES.items() if template.takes_settings]


@pytest.fixture
def load_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Return the ``app`` of a new project, with an agent that needs no SDK."""

    def load(template: str, **choices: Any) -> VoiceApp:
        project = write(tmp_path, render(template, **choices))
        app = load_agent_py(project, monkeypatch)["app"]
        return app.replace(agent=ScriptedAgent)

    return load


@pytest.fixture
def bare_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    """No key is set and none of the optional packages is installed."""
    needed = {name for template in TEMPLATES.values() for name in template.required_env}
    for name in {*needed, *_provider_registry.provider_env_vars().values()}:
        monkeypatch.delenv(name, raising=False)
    for module in ("easycat.session._resolve", "easycat.telephony._voice_server"):
        monkeypatch.setattr(f"{module}.is_installed", lambda _name: False)


def _extras(pyproject: str) -> set[str]:
    [requirement] = tomllib.loads(pyproject)["project"]["dependencies"]
    return Requirement(requirement).extras


def _missing_extras(check: AppCheck) -> set[str]:
    return {
        problem.error.context["extra"]
        for problem in check.problems + check.warnings
        if problem.kind == "missing-extra"
    }


def test_every_template_has_an_entry_and_a_folder() -> None:
    folders = {path.name for path in _templates._ROOT.iterdir() if path.is_dir()}

    assert set(TEMPLATES) == {name for name in folders if not name.startswith("_")}


@pytest.mark.parametrize("name", TEMPLATES)
def test_the_project_installs_all_that_its_bot_needs(
    name: str, load_app: Any, bare_machine: None
) -> None:
    app = load_app(name)

    check = app.check(TEMPLATES[name].where)

    extras = _extras(render(name)["pyproject.toml"])
    assert _missing_extras(check) <= extras
    # `check` does not see which SDK an agent is from.
    assert extras - _missing_extras(check) <= {"openai-agents", "pydantic-ai"}


@pytest.mark.parametrize("name", TEMPLATES)
def test_the_project_names_every_variable_that_its_bot_needs(
    name: str, load_app: Any, bare_machine: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = render(name)
    required = tomllib.loads(files["pyproject.toml"])["tool"]["easycat"]["required_env"]
    for variable in required:
        value = "wss://media.example.com" if variable.endswith("_URL") else "a-value"
        monkeypatch.setenv(variable, value)

    check = load_app(name).check(TEMPLATES[name].where)

    assert {problem.kind for problem in check.problems} <= {"missing-extra"}, str(check)
    assert set(required) <= set(re.findall(r"^(\w+)=", files[".env.example"], re.MULTILINE))


@pytest.mark.parametrize("name", TEMPLATES)
def test_the_project_asks_for_a_python_that_onnxruntime_has_wheels_for(name: str) -> None:
    project = tomllib.loads(render(name)["pyproject.toml"])["project"]
    supported = SpecifierSet(project["requires-python"])

    assert [minor for minor in range(9, 17) if f"3.{minor}" in supported] == [11, 12, 13, 14]


@pytest.mark.parametrize("name", TEMPLATES)
def test_the_project_file_says_how_to_run_the_bot(name: str) -> None:
    files = render(name)
    settings = tomllib.loads(files["pyproject.toml"])["tool"]["easycat"]
    command = f"uv run easycat serve {settings['app']} {settings['where']}"

    assert settings["app"] in files
    assert settings["where"] == TEMPLATES[name].where
    assert settings["required_env"] == list(TEMPLATES[name].required_env)
    assert command in files["README.md"]
    assert command in files["AGENTS.md"]


@pytest.mark.parametrize("name", TEMPLATES)
@pytest.mark.parametrize("run_name", ["agent", "__main__"])
def test_only_running_agent_py_starts_the_bot(
    name: str, run_name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[str] = []
    monkeypatch.setattr(VoiceApp, "run", lambda _app, where: ran.append(where))

    load_agent_py(write(tmp_path, render(name)), monkeypatch, run_name=run_name)

    assert ran == ([TEMPLATES[name].where] if run_name == "__main__" else [])


@pytest.mark.parametrize("name", _VOICE)
def test_the_chosen_providers_reach_the_app(name: str, load_app: Any) -> None:
    app = load_app(
        name, stt="deepgram/flux", tts="elevenlabs", mcp_servers=["https://mcp.example.com"]
    )

    assert (app.stt, app.tts) == ("deepgram/flux", "elevenlabs")
    assert app.mcp_servers == ["https://mcp.example.com"]


@pytest.mark.parametrize("name", _VOICE)
def test_the_chosen_providers_are_installed_and_their_keys_named(name: str) -> None:
    files = render(name, stt="deepgram/flux", tts="cartesia")
    extras = _provider_registry.provider_extras()

    assert {extras[name] for name in ("deepgram", "cartesia") if name in extras} <= _extras(
        files["pyproject.toml"]
    )
    assert "\nCARTESIA_API_KEY=\nDEEPGRAM_API_KEY=\n" in files[".env.example"]


@pytest.mark.parametrize("name", TEMPLATES)
def test_the_agent_gets_the_name_and_instructions_as_they_were_typed(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    typed = 'Say "hi" for $USD 5 \\ \n \N{SNOWMAN} \ud83d'

    agent_py = render(name, agent_name=typed, agent_instructions=typed)["agent.py"]

    agent_py.encode("utf-8")
    texts = [
        node.value for node in ast.walk(ast.parse(agent_py)) if isinstance(node, ast.Constant)
    ]
    assert typed in texts


@pytest.mark.parametrize("name", TEMPLATES)
def test_no_placeholder_is_left_in_the_project(name: str) -> None:
    for path, text in render(name).items():
        assert re.findall(r"\$\{?[A-Z_]{3,}", text) == [], path


@pytest.mark.parametrize("name", TEMPLATES)
def test_no_key_is_written_into_the_code(name: str) -> None:
    for path, text in render(name).items():
        if path.endswith(".py"):
            assert "api_key=" not in text and "sk-" not in text, path


@pytest.mark.parametrize("name", ["pydantic-ai", "pydantic-ai-workflow"])
def test_a_pydantic_ai_agent_is_made_when_a_call_starts(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Making one needs the key, so that must not happen on import, nor in the project's tests."""
    names = load_agent_py(write(tmp_path, render(name)), monkeypatch)
    agent = names["app"].agent

    assert callable(agent)
    assert agent is names["make_agent" if name == "pydantic-ai" else "SupportWorkflow"]


@pytest.mark.parametrize("stage", ["stt", "tts", "vad"])
def test_the_entry_point_of_a_provider_package_registers_its_name(
    stage: str, load_app: Any
) -> None:
    pyproject = tomllib.loads(render(f"provider-{stage}")["pyproject.toml"])
    [(name, target)] = pyproject["project"]["entry-points"][f"easycat.{stage}_providers"].items()
    module, _, function = target.partition(":")

    assert getattr(load_app(f"provider-{stage}"), stage) == name
    assert pyproject["tool"]["setuptools"]["py-modules"] == [module]
    assert f"def {function}()" in render(f"provider-{stage}")[f"{module}.py"]


@pytest.mark.parametrize("stage", ["stt", "tts", "vad"])
def test_a_provider_package_runs_the_contract_suite(stage: str) -> None:
    tests = render(f"provider-{stage}")[f"tests/test_custom_{stage}.py"]

    assert f"({stage.upper()}ProviderContractSuite):" in tests


@pytest.mark.parametrize("name", TEMPLATES)
def test_the_project_keeps_keys_and_recordings_out_of_git(name: str) -> None:
    ignored = render(name)[".gitignore"].splitlines()

    assert {".env", ".env.*", "!.env.example", ".easycat/", "*.pem", "*.key"} <= set(ignored)


def test_what_running_a_template_leaves_behind_is_not_copied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    leftovers = [
        ".env",
        ".env.local",
        "server.pem",
        ".venv/bin/python",
        ".easycat/journals/call.sqlite",
        "__pycache__/agent.cpython-312.pyc",
        "tests/__pycache__/test_agent.cpython-312.pyc",
        "custom_vad.egg-info/PKG-INFO",
        ".coverage",
        "htmlcov/index.html",
        "coverage.xml",
        "dist/demo.whl",
    ]
    files = ["agent.py", ".env.example", "tests/test_agent.py"]
    write(tmp_path / "bot", dict.fromkeys([*files, *leftovers], ""))
    monkeypatch.setattr(_templates, "_ROOT", tmp_path)

    assert template_files("bot").keys() - {".gitignore", "AGENTS.md"} == set(files)
