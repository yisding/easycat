"""Checks on Python, on what is installed, and on this computer. None of them changes anything."""

from __future__ import annotations

import importlib
import os
import shutil
import sys
from pathlib import Path

from easycat._internal.env import data_root
from easycat._internal.extras import get_package_version
from easycat.cli.diagnose._results import CheckResult, Status, fix_for

_MIN_FREE_MB = 500


def check_python_version() -> CheckResult:
    """The version of Python that runs this command."""
    found = f"Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if sys.version_info >= (3, 11):  # noqa: UP036 what this function is for
        return CheckResult("python_version", "ok", found)
    return CheckResult(
        "python_version", "fail", found, code="EASYCAT_E201", fix=fix_for("EASYCAT_E201")
    )


def check_easycat_version() -> CheckResult:
    """The version of EasyCat."""
    return CheckResult("easycat_version", "ok", f"easycat {get_package_version('easycat')}")


def check_onnxruntime() -> CheckResult:
    """The library that runs the speech models. Its import can fail although it is installed."""
    status: Status
    try:
        import onnxruntime  # noqa: F401
    except ImportError:
        status, detail = "skip", "not installed; the extras silero-vad and smart-turn have it"
    else:
        status, detail = "ok", "works"
    return CheckResult("onnxruntime", status, detail, "optional", probe="import")


def check_microphone() -> CheckResult:
    """The microphone that the place ``"local"`` would use."""
    status: Status
    try:
        sounddevice = importlib.import_module("sounddevice")
    except ImportError:
        status, code = "skip", ""
        detail = "sounddevice not installed (only required for local transport)"
    except OSError as error:
        status, code = "fail", "EASYCAT_E209"
        detail = f"sounddevice could not load PortAudio: {error}"
    else:
        try:
            device = sounddevice.query_devices(kind="input")
        except (sounddevice.PortAudioError, ValueError) as error:
            status, code, detail = "fail", "EASYCAT_E206", f"no default input device: {error}"
        else:
            status, code, detail = "ok", "", f"default input: {device['name']}"
    return CheckResult(
        "microphone",
        status,
        detail,
        "optional",
        code=code,
        fix=fix_for(code) if code else "",
        probe="hardware",
    )


def check_journal_writable() -> CheckResult:
    """The folder for journals. A session that cannot write there loses its recording."""
    folder = data_root() / "journals"
    existing = _nearest_existing(folder)
    if existing.is_dir() and os.access(existing, os.W_OK | os.X_OK):
        detail = str(folder) if existing == folder else f"{folder}, made when a call needs it"
        return CheckResult("journal_writable", "ok", detail, probe="filesystem")
    problem = "is not writable" if existing.is_dir() else "is not a folder"
    return CheckResult(
        "journal_writable",
        "fail",
        f"{folder}: {existing} {problem}",
        code="EASYCAT_E207",
        fix=fix_for("EASYCAT_E207"),
        probe="filesystem",
    )


def check_disk_space() -> CheckResult:
    """The space that is left for recordings."""
    folder = _nearest_existing(data_root())
    free_mb = shutil.disk_usage(folder).free // (1024 * 1024)
    enough = free_mb >= _MIN_FREE_MB
    return CheckResult(
        "disk_space",
        "ok" if enough else "fail",
        f"{free_mb}MB free at {folder}" + ("" if enough else f" (need >= {_MIN_FREE_MB}MB)"),
        code="" if enough else "EASYCAT_E208",
        fix="" if enough else fix_for("EASYCAT_E208"),
        probe="filesystem",
    )


def _nearest_existing(path: Path) -> Path:
    """Return ``path``, or the closest folder above it that exists."""
    path = path.absolute()
    while not path.exists():
        path = path.parent
    return path
