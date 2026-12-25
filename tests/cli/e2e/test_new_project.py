"""A project that ``easycat init`` just wrote passes its own checks, without a key or a network."""

from __future__ import annotations

import importlib.util
import shutil
import sys
from pathlib import Path

import pytest

from easycat.cli.scaffold._templates import TEMPLATES
from tests.cli._projects import assert_offline, assert_succeeds, offline_env, render, run, write

pytestmark = pytest.mark.integration_local

# Not `python -m pytest`, which puts the working directory on sys.path. `uv run pytest` does
# not, so the project's own settings have to.
_PYTEST = [Path(sys.executable).parent / "pytest", "-q", "-rsf", "-p", "no:cacheprovider"]


@pytest.fixture(scope="module")
def offline() -> dict[str, str]:
    env = offline_env(OPENAI_API_KEY="")
    assert_offline(env)
    return env


@pytest.mark.parametrize("template", TEMPLATES)
def test_ruff_is_happy_with_a_new_project(tmp_path: Path, template: str) -> None:
    project = write(tmp_path, render(template))
    ruff = [sys.executable, "-m", "ruff"]

    assert_succeeds([*ruff, "check", "--no-cache", "."], cwd=project)
    assert_succeeds([*ruff, "format", "--no-cache", "--check", "."], cwd=project)


@pytest.mark.parametrize("template", TEMPLATES)
def test_the_tests_of_a_new_project_need_no_key_and_no_network(
    tmp_path: Path, template: str, offline: dict[str, str]
) -> None:
    project = write(tmp_path, render(template))

    assert_succeeds(_PYTEST, cwd=project, env=offline)


@pytest.mark.parametrize("template", TEMPLATES)
def test_the_tests_of_a_new_project_do_not_use_a_key_that_is_set(
    tmp_path: Path, template: str, offline: dict[str, str]
) -> None:
    project = write(tmp_path, render(template))

    printed = assert_succeeds(
        _PYTEST,
        cwd=project,
        env={**offline, "OPENAI_API_KEY": "sk-a-real-key", "DEEPGRAM_API_KEY": "another"},
    )

    assert "sk-a-real-key" not in printed


def test_the_tests_of_a_new_project_accept_any_agent_text(
    tmp_path: Path, offline: dict[str, str]
) -> None:
    project = write(
        tmp_path,
        render(
            "openai-agents",
            agent_name='Billing "Bot" \\ $9',
            agent_instructions="Quote prices in $USD and explain fees.",
        ),
    )

    assert_succeeds(_PYTEST, cwd=project, env=offline)


@pytest.mark.parametrize(
    ("template", "before", "after", "failing"),
    [
        (
            "openai-agents",
            'strftime("%H:%M")',
            'strftime("%H hours")',
            ["test_current_time_tool_speaks_hh_mm", "test_two_turns_share_one_session"],
        ),
        (
            "pydantic-ai-workflow",
            'return "technical" if ',
            'return "billing" if ',
            ["test_pick_specialist_routes_by_keyword", "test_two_turns_share_one_session"],
        ),
    ],
)
def test_the_tests_of_a_new_project_notice_a_broken_tool(
    tmp_path: Path,
    offline: dict[str, str],
    template: str,
    before: str,
    after: str,
    failing: list[str],
) -> None:
    files = render(template)
    assert before in files["tools.py"]
    project = write(tmp_path, {**files, "tools.py": files["tools.py"].replace(before, after)})

    tests = run(_PYTEST, cwd=project, env=offline)

    assert tests.returncode == 1
    for name in failing:
        assert f"::{name}" in tests.stdout


@pytest.mark.skipif(
    importlib.util.find_spec("agents") is not None, reason="this is about a missing agent SDK"
)
def test_a_test_that_needs_the_agent_sdk_says_how_to_install_it(
    tmp_path: Path, offline: dict[str, str]
) -> None:
    project = write(tmp_path, render("openai-agents"))

    printed = assert_succeeds(_PYTEST, cwd=project, env=offline)

    assert "1 skipped" in printed
    assert "run `uv sync` to install the agent SDK" in printed


@pytest.mark.parametrize("template", ["provider-stt", "provider-tts"])
def test_the_live_tests_of_a_provider_package_run_only_when_asked(
    tmp_path: Path, template: str, offline: dict[str, str]
) -> None:
    live_test = (
        "import pytest\n\n\n"
        "@pytest.mark.integration_live\n"
        "def test_the_real_service() -> None:\n"
        "    raise AssertionError\n"
    )
    project = write(tmp_path, {**render(template), "tests/test_live.py": live_test})

    printed = assert_succeeds(_PYTEST, cwd=project, env=offline)

    assert "1 deselected" in printed
    assert run([*_PYTEST, "-m", "integration_live"], cwd=project, env=offline).returncode == 1


@pytest.mark.integration_external
@pytest.mark.parametrize("template", TEMPLATES)
def test_uv_finds_every_package_of_a_new_project(tmp_path: Path, template: str) -> None:
    if shutil.which("uv") is None:
        pytest.skip("this needs uv")
    checkout = Path(__file__).parents[3]
    project = tmp_path / "bot"

    assert_succeeds(
        [Path(sys.executable).parent / "easycat", "init", project, "--template", template]
        + ["--easycat-source", checkout, "--no-git"]
    )
    assert_succeeds(["uv", "lock", "--no-progress"], cwd=project)

    assert str(checkout) in (project / "uv.lock").read_text(encoding="utf-8")
