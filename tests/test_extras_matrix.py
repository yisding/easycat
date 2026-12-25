"""The two scripts that install and import every extra at night."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tomllib
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_script(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _declared_extras() -> set[str]:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return set(pyproject["project"]["optional-dependencies"])


def test_every_extra_is_planned_or_excluded_by_name() -> None:
    extras_matrix = _load_script("extras_matrix")
    excluded = set(extras_matrix.EXCLUDED_EXTRAS)

    assert set(extras_matrix.planned_extras()) == _declared_extras() - excluded
    assert excluded <= _declared_extras(), "EXCLUDED_EXTRAS names an extra that does not exist"


def test_extras_matrix_main_emits_github_output_json_assignment() -> None:
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "extras_matrix.py")],
        capture_output=True,
        text=True,
        check=True,
        cwd=REPO_ROOT,
    )
    key, _, payload = result.stdout.strip().partition("=")
    cells = {cell["extra"]: cell["backend_tests"] for cell in json.loads(payload)}

    assert key == "include"
    assert cells["langgraph"].endswith("::TestRealLangGraphBridgeContract")
    assert cells["local"] == ""
    assert "ten-vad" not in cells


def test_every_agent_framework_extra_runs_its_real_sdk_contract() -> None:
    extras_matrix = _load_script("extras_matrix")
    extras_smoke = _load_script("extras_smoke")
    from tests.agents import test_real_sdk_bridge_contracts

    framework_extras = {
        extra
        for extra in extras_matrix.planned_extras()
        if any(".agents." in name for name in extras_smoke.adapter_targets(extra))
    }

    assert framework_extras <= set(extras_matrix.BACKEND_TESTS) <= _declared_extras()
    for target in extras_matrix.BACKEND_TESTS.values():
        path, _, suite = target.partition("::")
        assert (REPO_ROOT / path).is_file()
        assert not suite or hasattr(test_real_sdk_bridge_contracts, suite)


def test_smoke_imports_the_adapters_that_need_the_extra() -> None:
    extras_smoke = _load_script("extras_smoke")

    assert extras_smoke.adapter_targets("openai") == [
        "easycat.stt.openai.OpenAISTT",
        "easycat.stt.openai_realtime.OpenAIRealtimeSTT",
        "easycat.tts.openai.OpenAITTS",
    ]
    for old, new in extras_smoke.MATRIX_EXTRA_ALIASES.items():
        assert old in _declared_extras()
        assert extras_smoke.adapter_targets(old) == extras_smoke.adapter_targets(new) != []


def test_smoke_expects_only_what_the_extra_installs_here(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    extras_smoke = _load_script("extras_smoke")
    (tmp_path / "pyproject.toml").write_text(
        "[project.optional-dependencies]\n"
        """extra = ["numpy", "winonly; sys_platform == 'nowhere'"]\n""",
        encoding="utf-8",
    )
    monkeypatch.setattr(extras_smoke, "REPO_ROOT", tmp_path)

    assert [req.name for req in extras_smoke.extra_requirements("extra")] == ["numpy"]
    with pytest.raises(SystemExit, match="unknown extra"):
        extras_smoke.extra_requirements("no-such-extra")


def test_smoke_distribution_modules_map_installed_distributions() -> None:
    extras_smoke = _load_script("extras_smoke")

    assert "httpx" in extras_smoke.distribution_modules(["httpx"])
    assert extras_smoke.distribution_modules(["not-a-real-distribution"]) == []
