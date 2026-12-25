"""The pytest settings and the hooks in conftest.py that every test run relies on."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path

import coverage
import pytest

from tests.conftest import _MAX_AUTO_XDIST_WORKERS, _xdist_auto_worker_count

REPO_ROOT = Path(__file__).resolve().parents[1]


def _ini_options() -> dict:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return pyproject["tool"]["pytest"]["ini_options"]


def test_xdist_allows_one_replacement_without_a_restart_cycle() -> None:
    """A test that times out ends its worker. By default xdist would start four new ones
    for each worker, and each could wait for the whole timeout again."""
    assert "--max-worker-restart=1" in shlex.split(_ini_options()["addopts"])


def test_bare_pytest_excludes_live_external_and_serial_tests() -> None:
    """Otherwise a plain ``pytest`` calls paid providers."""
    addopts = shlex.split(_ini_options()["addopts"])
    marker_expression = addopts[addopts.index("-m") + 1]

    assert marker_expression == "not integration_live and not integration_external and not serial"


def test_xdist_auto_workers_are_capped_on_large_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYTEST_XDIST_AUTO_NUM_WORKERS", raising=False)
    monkeypatch.setattr("tests.conftest.os.cpu_count", lambda: 128)

    assert _xdist_auto_worker_count() == _MAX_AUTO_XDIST_WORKERS


def test_xdist_auto_workers_respect_explicit_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "3")

    assert _xdist_auto_worker_count() == 3


@pytest.mark.parametrize("override", ["four", "", "2.5", "0", "-1"])
def test_xdist_auto_workers_reject_invalid_overrides(
    monkeypatch: pytest.MonkeyPatch, override: str
) -> None:
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", override)

    with pytest.raises(pytest.UsageError, match="positive integer"):
        _xdist_auto_worker_count()


@pytest.mark.parametrize(("flags", "exit_code"), [([], 0), (["--fail-on-skip"], 1)])
def test_fail_on_skip_turns_a_skipped_test_into_a_failed_run(
    tmp_path: Path, flags: list[str], exit_code: int
) -> None:
    (tmp_path / "test_skipped.py").write_text(
        "import pytest\n\n\n@pytest.mark.skip\ndef test_it() -> None: ...\n", encoding="utf-8"
    )
    config = tmp_path / "pytest.ini"
    config.write_text("[pytest]\n", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "tests.conftest", "-c", config, tmp_path, *flags],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert "1 skipped" in result.stdout
    assert result.returncode == exit_code, result.stdout


@pytest.mark.parametrize(("profile", "expected"), [("dev", "True 100"), ("ci", "False 500")])
def test_the_nightly_property_tests_try_new_examples(profile: str, expected: str) -> None:
    program = (
        "import tests.conftest, hypothesis\n"
        "settings = hypothesis.settings.default\n"
        "print(settings.derandomize, settings.max_examples)"
    )
    result = subprocess.run(
        [sys.executable, "-c", program],
        cwd=REPO_ROOT,
        env={**os.environ, "CI": "true", "HYPOTHESIS_PROFILE": profile},
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.strip() == expected


def test_sync_tests_do_not_start_an_asyncio_runner(request: pytest.FixtureRequest) -> None:
    assert "_function_scoped_runner" not in request.fixturenames
    assert "fail_on_leaked_asyncio_tasks" not in request.fixturenames


@pytest.mark.asyncio
async def test_async_tests_enable_task_leak_check(request: pytest.FixtureRequest) -> None:
    assert "_function_scoped_runner" in request.fixturenames
    assert "fail_on_leaked_asyncio_tasks" in request.fixturenames


def test_coverage_counts_a_function_with_an_ellipsis_in_its_signature(tmp_path: Path) -> None:
    module = tmp_path / "module.py"
    module.write_text("def first(items: tuple[int, ...]) -> int:\n    return items[0]\n")
    report = coverage.Coverage(config_file=str(REPO_ROOT / "pyproject.toml"), data_file=None)

    _, statements, excluded, _, _ = report.analysis2(str(module))

    assert (statements, excluded) == ([1, 2], [])
