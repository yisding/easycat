"""Dependency policy guards for optional extras and security-sensitive pins."""

from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.version import Version

REPO_ROOT = Path(__file__).resolve().parents[1]


def _pyproject() -> dict:
    return tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _locked_packages(name: str) -> list[dict]:
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    return [package for package in lock["package"] if package["name"] == name]


def _locked_package_names() -> set[str]:
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    return {package["name"] for package in lock["package"]}


def _requirement(deps: list[str], name: str) -> str:
    for dep in deps:
        if Requirement(dep).name == name:
            return dep
    raise AssertionError(f"{name!r} not declared in {deps}")


def test_funasr_vad_extra_uses_in_tree_runtime_dependencies() -> None:
    """FunASR VAD must not reintroduce the stale funasr-onnx dependency."""
    extras = _pyproject()["project"]["optional-dependencies"]
    deps = extras["funasr-vad"]
    names = {Requirement(dep).name for dep in deps}

    assert "kaldi-native-fbank>=1.22.3" in deps
    assert "numpy>=1.24.0" in deps
    # Reuse the canonical in-tree onnxruntime constraint shared by the sibling
    # ONNX VAD extras instead of pinning a divergent version.
    assert _requirement(deps, "onnxruntime") == _requirement(extras["silero-vad"], "onnxruntime")
    for package_name in ("funasr-onnx", "modelscope", "jieba", "onnx"):
        assert package_name not in names


def test_lockfile_does_not_keep_removed_funasr_onnx_dependency_tree() -> None:
    locked_names = _locked_package_names()

    for package_name in ("funasr-onnx", "modelscope", "jieba", "onnx"):
        assert package_name not in locked_names


def test_all_extra_includes_funasr_runtime_frontend_dependency() -> None:
    deps = _pyproject()["project"]["optional-dependencies"]["all"]

    assert "kaldi-native-fbank>=1.22.3" in deps


def test_all_extra_is_union_of_non_conflicting_extras() -> None:
    """``all`` must be the union of every extra except four deliberate exclusions."""
    extras = _pyproject()["project"]["optional-dependencies"]
    # ten-vad: non-permissive license. pydantic-ai / pydantic-ai-v2:
    # mutually exclusive. langchain-v0: conflicts with the v1 packages in all.
    excluded = {"ten-vad", "pydantic-ai", "pydantic-ai-v2", "langchain-v0"}

    # Stale-exclusion guard (mirrors scripts/extras_matrix.py contract).
    assert excluded <= set(extras), "exclusion set names an extra pyproject no longer declares"

    union: set[str] = set()
    for name, deps in extras.items():
        if name == "all" or name in excluded:
            continue
        union |= set(deps)

    assert set(extras["all"]) == union


def test_each_phone_extra_can_run_its_generated_fastapi_server() -> None:
    extras = _pyproject()["project"]["optional-dependencies"]
    twilio = {Requirement(dep).name for dep in extras["twilio"]}
    telnyx = {Requirement(dep).name for dep in extras["telnyx"]}

    server = {"aiohttp", "fastapi", "phonenumberslite", "uvicorn"}
    assert twilio == server | {"python-multipart", "twilio"}
    assert telnyx == server | {"cryptography"}


def test_declared_dependency_floors() -> None:
    """The minimum-dependencies job in ci.yml installs exactly these floors."""
    project = _pyproject()["project"]
    extras = project["optional-dependencies"]

    assert _requirement(project["dependencies"], "httpx") == "httpx>=0.27"
    assert _requirement(project["dependencies"], "rich") == "rich>=13.8"
    assert _requirement(project["dependencies"], "typer") == "typer>=0.27.1"
    assert _requirement(project["dependencies"], "websockets") == "websockets>=14.0,<18"
    assert _requirement(extras["langchain"], "langchain-core") == ("langchain-core>=1.5.3,<2.0.0")
    assert _requirement(extras["langchain-v0"], "langchain-core") == (
        "langchain-core>=0.3.85,<1.0.0"
    )
    assert _requirement(extras["twilio"], "aiohttp") == "aiohttp>=3.13.3"


def test_langchain_major_lines_are_complete_and_mutually_exclusive() -> None:
    pyproject = _pyproject()
    extras = pyproject["project"]["optional-dependencies"]

    assert extras["langchain"] == [
        "langchain>=1.3.14,<2.0.0",
        "langchain-core>=1.5.3,<2.0.0",
        "langchain-openai>=1.4.0,<2.0.0",
    ]
    assert extras["langchain-v0"] == [
        "langchain>=0.3.30,<1.0.0",
        "langchain-core>=0.3.85,<1.0.0",
        "langchain-openai>=0.3.35,<1.0.0",
    ]

    conflict_sets = [
        {entry["extra"] for entry in conflict} for conflict in pyproject["tool"]["uv"]["conflicts"]
    ]
    for expected in (
        {"langchain", "langchain-v0"},
        {"langchain-v0", "langgraph"},
        {"langchain-v0", "all"},
    ):
        assert expected in conflict_sets


def test_default_off_rnnoise_backend_stays_out_of_quickstart() -> None:
    extras = _pyproject()["project"]["optional-dependencies"]
    quickstart_names = {Requirement(dep).name for dep in extras["quickstart"]}
    rnnoise_names = {Requirement(dep).name for dep in extras["rnnoise"]}
    all_names = {Requirement(dep).name for dep in extras["all"]}

    assert {"pyrnnoise", "requests"} <= rnnoise_names
    assert {"pyrnnoise", "requests"}.isdisjoint(quickstart_names)
    assert rnnoise_names <= all_names


def test_every_install_ships_high_quality_resampling() -> None:
    dependencies = _pyproject()["project"]["dependencies"]

    assert _requirement(dependencies, "soxr") == "soxr>=1.0.0"


def test_lockfile_does_not_pin_vulnerable_onnx() -> None:
    onnx_packages = _locked_packages("onnx")
    vulnerable = [
        package["version"]
        for package in onnx_packages
        if Version(package["version"]) < Version("1.21.0")
    ]
    assert not vulnerable, "uv.lock pins vulnerable ONNX versions: " + ", ".join(vulnerable)


def test_project_declares_license_metadata() -> None:
    project = _pyproject()["project"]

    assert project["license"] == "BSD-2-Clause"
    assert project["license-files"] == ["LICENSE"]
    assert (REPO_ROOT / "LICENSE").exists()


def test_ruff_bans_task_uncancel(tmp_path: Path) -> None:
    fixture = tmp_path / "qualified_uncancel.py"
    fixture.write_text(
        "import asyncio\n\nqualified_uncancel = asyncio.Task.uncancel\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ruff",
            "check",
            # One-shot probe: keep ruff from dropping .ruff_cache into the
            # repo root, which races with checkout-hygiene assertions
            # elsewhere in the suite under xdist.
            "--no-cache",
            "--config",
            str(REPO_ROOT / "pyproject.toml"),
            "--select",
            "TID251",
            str(fixture),
        ],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert "TID251" in result.stdout
    assert "easycat._internal.concurrency cancellation accounting" in result.stdout
