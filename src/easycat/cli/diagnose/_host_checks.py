"""Doctor checks on the interpreter, this machine, and installed packages."""

from __future__ import annotations

import importlib
import importlib.metadata
import os
import sys
from pathlib import Path

from easycat._audio_utils import resample_backend
from easycat._extras import PORTAUDIO_INSTALL_FIX
from easycat.cli.diagnose._results import CheckResult, _registry_fix


def check_python_version() -> CheckResult:
    found = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if sys.version_info < (3, 11):  # noqa: UP036 — intentional diagnostic check
        return CheckResult(
            name="python_version",
            status="fail",
            detail=f"Python {found}",
            code="EASYCAT_E201",
            fix=_registry_fix("EASYCAT_E201"),
        )
    return CheckResult(name="python_version", status="ok", detail=f"Python {found}")


def check_easycat_version() -> CheckResult:
    try:
        version = importlib.metadata.version("easycat")
    except importlib.metadata.PackageNotFoundError:
        return CheckResult(
            name="easycat_version",
            status="fail",
            detail="easycat package not found",
            code="EASYCAT_E202",
            fix="uv add easycat",
            probe="import",
        )
    # Detect which integration extras are importable — informational,
    # not fail/ok.
    # NOTE: the Deepgram/ElevenLabs/Cartesia providers talk to their HTTP
    # APIs directly via ``httpx`` and never import a vendor SDK, so there
    # is no SDK module to probe for here — their availability is gated by
    # the API-key env-var checks (E203) instead, not an importable extra.
    integrations: list[str] = []
    for module, name in (
        ("agents", "openai-agents"),
        ("pydantic_ai", "pydantic-ai"),
        ("sounddevice", "local"),
        ("onnxruntime", "smart-turn"),
    ):
        try:
            importlib.import_module(module)
            integrations.append(name)
        except (ImportError, OSError):
            pass
    detail = f"easycat {version}"
    if integrations:
        detail += f" (extras: {', '.join(integrations)})"
    return CheckResult(name="easycat_version", status="ok", detail=detail, probe="import")


def check_microphone() -> CheckResult:
    """Probe whether a default input device is available.

    Only meaningful when the ``local`` extra's ``sounddevice`` dep is
    present — server-side deployments (WebRTC, Twilio, WebSocket) don't
    need a local mic so a missing ``sounddevice`` is a skip, not a
    failure. A present Python package that cannot load the PortAudio
    runtime is a failed local setup (``EASYCAT_E209``). When
    sounddevice reports no default input, surface ``EASYCAT_E206``
    with the platform-specific permissions fix.
    """
    try:
        sd = importlib.import_module("sounddevice")
    except ImportError:
        return CheckResult(
            name="microphone",
            status="skip",
            detail="sounddevice not installed (only required for local transport)",
            requirement="optional",
            probe="hardware",
        )
    except OSError as exc:
        return CheckResult(
            name="microphone",
            status="fail",
            detail=f"sounddevice could not load PortAudio: {exc}",
            requirement="optional",
            code="EASYCAT_E209",
            fix=PORTAUDIO_INSTALL_FIX,
            probe="hardware",
        )
    try:
        # ``sd.default.device`` is a two-tuple ``(input, output)`` when
        # set, or a pair of -1 when nothing is configured.  Some
        # sounddevice builds return a single int for non-default
        # configurations; handle both shapes defensively.
        raw = sd.default.device
        default_input = raw[0] if isinstance(raw, (tuple, list)) else raw
        if default_input is None or default_input == -1:
            return CheckResult(
                name="microphone",
                status="fail",
                detail="no default input device",
                requirement="optional",
                code="EASYCAT_E206",
                fix=(
                    "macOS: grant mic access to the terminal. "
                    "Linux: check PulseAudio/PipeWire. Windows: check Sound settings."
                ),
                probe="hardware",
            )
        # Try to resolve the device name for an informative OK row.
        try:
            info = sd.query_devices(default_input, "input")
            name = info.get("name", "unknown") if isinstance(info, dict) else "unknown"
        except Exception:  # noqa: BLE001
            name = "available"
        return CheckResult(
            name="microphone",
            status="ok",
            detail=f"default input: {name}",
            requirement="optional",
            probe="hardware",
        )
    except Exception as exc:  # noqa: BLE001
        # Unexpected sounddevice errors (portaudio missing, etc.) are
        # reported as a skip because they don't invalidate the rest of
        # the doctor output — the user still has a working machine for
        # non-local transports.
        return CheckResult(
            name="microphone",
            status="skip",
            detail=f"sounddevice probe failed: {type(exc).__name__}",
            requirement="optional",
            probe="hardware",
        )


def _journal_dir() -> Path:
    """Resolve the default journal directory.

    Mirrors the fallback order the runtime uses so the check reports on
    the path the runtime will actually try to write to.
    """
    return Path(os.environ.get("EASYCAT_DATA_DIR", ".easycat")) / "journals"


def check_journal_writable() -> CheckResult:
    """Verify an existing journal directory is writable without creating it.

    A silently read-only journal dir is the highest-pain failure mode
    because the session looks healthy but loses every record; catching
    this at ``doctor`` time is the whole point of having E207 in the
    registry. A missing directory is reported as an unverified skip: the
    read-only default never mutates the checkout, while ``doctor --fix``
    explicitly creates it and re-runs this probe.
    """
    path = _journal_dir()
    if not path.exists():
        existing_parent = path.parent
        while not existing_parent.exists() and existing_parent != existing_parent.parent:
            existing_parent = existing_parent.parent
        if not existing_parent.is_dir():
            return CheckResult(
                name="journal_writable",
                status="fail",
                detail=f"cannot create {path}: {existing_parent} is not a directory",
                code="EASYCAT_E207",
                fix=f"choose a directory for EASYCAT_DATA_DIR, then mkdir -p {path}",
                probe="filesystem",
            )
        return CheckResult(
            name="journal_writable",
            status="skip",
            detail=f"{path} does not exist; writable state was not probed",
            code="EASYCAT_E207",
            fix=f"easycat doctor --fix  # creates {path}",
            probe="filesystem",
        )
    if not path.is_dir():
        return CheckResult(
            name="journal_writable",
            status="fail",
            detail=f"{path} exists but is not a directory",
            code="EASYCAT_E207",
            fix=f"set EASYCAT_DATA_DIR to a writable directory; refusing to replace {path}",
            probe="filesystem",
        )
    # Keep the default diagnostic observational: permission inspection can
    # produce a useful readiness answer without creating and deleting a probe
    # file in a user's journal. ``--fix`` remains the only mutating path.
    if not os.access(path, os.W_OK | os.X_OK):
        return CheckResult(
            name="journal_writable",
            status="fail",
            detail=f"{path} is not writable by the current process",
            code="EASYCAT_E207",
            fix=f"chmod u+w {path}",
            probe="filesystem",
        )
    return CheckResult(name="journal_writable", status="ok", detail=str(path), probe="filesystem")


def check_disk_space(min_free_mb: int = 500) -> CheckResult:
    """Warn before the journal dir runs out of space.

    ``min_free_mb`` matches the threshold documented in the
    ``EASYCAT_E208`` registry entry.
    """
    import shutil as _shutil

    path = _journal_dir()
    # Walk up to the nearest existing parent so the check works even if
    # the journal dir hasn't been created yet.
    probe_path = path
    while not probe_path.exists() and probe_path != probe_path.parent:
        probe_path = probe_path.parent
    try:
        usage = _shutil.disk_usage(probe_path)
    except OSError as exc:
        return CheckResult(
            name="disk_space",
            status="skip",
            detail=f"cannot stat {probe_path}: {exc}",
            probe="filesystem",
        )
    free_mb = usage.free // (1024 * 1024)
    if free_mb < min_free_mb:
        return CheckResult(
            name="disk_space",
            status="fail",
            detail=f"{free_mb}MB free at {probe_path} (need >= {min_free_mb}MB)",
            code="EASYCAT_E208",
            fix="Free up disk space or set EASYCAT_DATA_DIR to a larger filesystem.",
            probe="filesystem",
        )
    return CheckResult(
        name="disk_space",
        status="ok",
        detail=f"{free_mb}MB free at {probe_path}",
        probe="filesystem",
    )


def check_onnxruntime() -> CheckResult:
    """Report whether onnxruntime is importable.

    Smart Turn endpoint detection is optional; a missing onnxruntime
    should surface as a *skip* (informational) rather than a failure.
    ``EASYCAT_E205`` still exists for the code path that tries to
    activate Smart Turn without onnxruntime available — that failure
    happens at config time, not at doctor time.
    """
    try:
        import onnxruntime  # noqa: F401
    except ImportError:
        return CheckResult(
            name="onnxruntime",
            status="skip",
            detail="onnxruntime not installed (smart-turn extra is optional)",
            requirement="optional",
            probe="import",
        )
    return CheckResult(
        name="onnxruntime",
        status="ok",
        detail="onnxruntime importable",
        requirement="optional",
        probe="import",
    )


def check_resampling_backend() -> CheckResult:
    """Report whether high-quality audio resampling is available."""
    backend = resample_backend()
    if backend == "linear":
        return CheckResult(
            name="audio_resampling",
            status="skip",
            detail=(
                "filtered linear fallback; install an audio extra such as "
                "easycat[quickstart] for SoXR"
            ),
            requirement="optional",
            probe="import",
        )
    return CheckResult(
        name="audio_resampling",
        status="ok",
        detail=f"{backend} high-quality backend",
        requirement="optional",
        probe="import",
    )
