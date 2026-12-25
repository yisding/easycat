"""What a user gets: EasyCat from a wheel, ``easycat init``, ``uv sync``, and a bot that starts.

The other tests use the checkout. Here every program is installed from the wheel, outside the
checkout, and each project installs exactly what its own ``pyproject.toml`` asks for. That
downloads packages, so only the ``generated-app-smoke`` job of ci.yml runs it::

    uv run pytest tests/cli/e2e/test_generated_project_wheel.py -m integration_external
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from easycat._provider_registry import provider_env_vars
from easycat.cli.scaffold._templates import TEMPLATES
from tests._wheel_build import build_wheel
from tests.cli._projects import assert_offline, assert_succeeds, offline_env, run

# The first test also pays for the wheel, and each one for the packages of its project.
pytestmark = [pytest.mark.integration_external, pytest.mark.timeout(900)]

_PRINT_PROBLEMS = """
import json, tomllib
from agent import app
where = tomllib.load(open("pyproject.toml", "rb"))["tool"]["easycat"]["where"]
print(json.dumps([str(problem) for problem in app.check(where).problems]))
"""


@pytest.fixture(scope="module")
def wheel(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if shutil.which("uv") is None:
        pytest.skip("this needs uv")
    return build_wheel(tmp_path_factory.mktemp("wheel"), strict=True)


@pytest.fixture(scope="module")
def no_keys() -> dict[str, str]:
    needed = {name for template in TEMPLATES.values() for name in template.required_env}
    unwanted = {*needed, *provider_env_vars().values(), "VIRTUAL_ENV", "PYTHONPATH"}
    return {name: value for name, value in os.environ.items() if name not in unwanted}


@pytest.fixture(scope="module")
def easycat(
    wheel: Path, no_keys: dict[str, str], tmp_path_factory: pytest.TempPathFactory
) -> Path:
    """The ``easycat`` command, installed on its own as a tool."""
    venv = tmp_path_factory.mktemp("tool") / "venv"
    assert_succeeds(["uv", "venv", "--python", "3.12", venv], env=no_keys)
    assert_succeeds(["uv", "pip", "install", "--python", venv / "bin/python", wheel], env=no_keys)
    return venv / "bin/easycat"


@pytest.fixture(scope="module", params=TEMPLATES)
def project(
    request: pytest.FixtureRequest,
    easycat: Path,
    wheel: Path,
    no_keys: dict[str, str],
    tmp_path_factory: pytest.TempPathFactory,
) -> Path:
    """A project with its packages, one for each template."""
    folder = tmp_path_factory.mktemp("project") / request.param
    created = assert_succeeds(
        [easycat, "init", folder, "--template", request.param, "--no-git", "--json"], env=no_keys
    )
    assert json.loads(created)["easycat_source"] is None  # A wheel is not an editable install.
    with (folder / "pyproject.toml").open("a", encoding="utf-8") as pyproject:
        pyproject.write(f'\n[tool.uv.sources]\neasycat = {{ path = "{wheel}" }}\n')
    assert_succeeds(["uv", "sync", "--python", "3.12", "--no-progress"], cwd=folder, env=no_keys)
    return folder


def test_a_new_bot_misses_only_its_keys(project: Path, no_keys: dict[str, str]) -> None:
    template = TEMPLATES[project.name]
    print_problems = [project / ".venv/bin/python", "-c", _PRINT_PROBLEMS]
    # A wss:// address is also good enough for a key, which nobody looks at here.
    keys = dict.fromkeys(template.required_env, "wss://media.example.com")

    problems = json.loads(assert_succeeds(print_problems, project, no_keys))
    with_keys = json.loads(assert_succeeds(print_problems, project, {**no_keys, **keys}))

    # The check does not know which key an agent uses, and a text chat has nothing else.
    assert bool(problems) == (template.where != "text")
    for problem in problems:
        assert any(name in problem for name in template.required_env), problem
    assert with_keys == []


def test_the_tests_of_a_new_project_pass_and_none_is_skipped(project: Path) -> None:
    env = offline_env(OPENAI_API_KEY="")
    assert_offline(env, project / ".venv/bin/python")

    printed = assert_succeeds([project / ".venv/bin/pytest", "-q", "-rs"], cwd=project, env=env)

    assert "skipped" not in printed


@pytest.mark.parametrize("project", ["openai-agents"], indirect=True)
@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("tools=[function_tool(current_time)]", "tools=[]"),
        ("VoiceApp(agent)", 'VoiceApp(agent, stt="nobody")'),
    ],
)
def test_the_tests_of_a_new_project_notice_a_broken_app(
    project: Path, tmp_path: Path, before: str, after: str
) -> None:
    broken = tmp_path / "broken"
    shutil.copytree(project, broken, ignore=shutil.ignore_patterns(".venv"))
    agent_py = (project / "agent.py").read_text(encoding="utf-8")
    assert before in agent_py
    (broken / "agent.py").write_text(agent_py.replace(before, after), encoding="utf-8")

    tests = run([project / ".venv/bin/pytest", "-q"], cwd=broken, env=offline_env())

    assert tests.returncode == 1
    assert "::test_the_app_is_ready_to_run" in tests.stdout
