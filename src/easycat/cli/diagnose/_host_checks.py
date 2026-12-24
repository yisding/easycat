"""Doctor checks on the interpreter, this machine, and installed packages."""

from __future__ import annotations

import importlib
import importlib.metadata
import os
import sys
from pathlib import Path

from easycat._audio_utils import resample_backend
from easycat._extras import PORTAUDIO_INSTALL_FIX
from easycat.cli.diagnose._requirements import SelectedApp, install_fix
from easycat.cli.diagnose._results import CheckResult, _registry_fix
from easycat.errors import EASYCAT_E211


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


def check_selected_extras(selected: SelectedApp | None) -> list[CheckResult]:
    """One row per DISTINCT install extra a SELECTED role needs.

    ``ProviderPlan.missing_extras`` already excludes extras whose role degrades
    gracefully, so a missing ``aec`` extra stays a warning here exactly as it
    does on ``/health/ready``. Returns ``[]`` when no profile was selected, so a
    non-manifest run's row set is unchanged. Nothing is IMPORTED here and no
    environment variable is read — detection happened in the planner via
    ``find_spec``. The one filesystem touch is on a failing row: ``install_fix``
    reads ``selected.project_root``'s ``pyproject.toml`` (``tomllib`` only) so
    the printed fix respects a Git- or path-pinned ``easycat`` dependency.
    """
    if selected is None or not selected.roles:
        return []
    results: list[CheckResult] = []
    seen: set[str] = set()
    for role in selected.roles:
        extra = role.extra
        if extra is None or extra in seen:
            continue
        seen.add(extra)
        if not role.extra_missing:
            results.append(
                CheckResult(
                    name=f"extra_{extra}",
                    status="ok",
                    detail=f"{extra} extra available for {role.role}",
                    requirement="required",
                    role=role.role,
                    field=extra,
                )
            )
        elif role.degrades_without_extra:
            consequence = (
                "the caller cannot interrupt the bot"
                if "barge_in_only" in role.capabilities
                else f"{role.role} degrades to passthrough instead of failing"
            )
            results.append(
                CheckResult(
                    name=f"extra_{extra}",
                    status="skip",
                    detail=f"{extra} extra not installed; {consequence}",
                    requirement="optional",
                    role=role.role,
                    field=extra,
                )
            )
        else:
            issue = selected.issue_for("missing_extra", extra)
            results.append(
                CheckResult(
                    name=f"extra_{extra}",
                    status="fail",
                    detail=issue.detail if issue else f"Missing required extra: {extra}",
                    requirement="required",
                    # ``code``/``detail``/``role`` come off the planner issue so
                    # the row, ``plan --json``'s ``issues`` entry, and
                    # ``require_module``'s tagged ImportError all name
                    # EASYCAT_E202 for this extra. The FIX deliberately does not:
                    # ``install_fix`` respects a Git-/path-pinned dependency
                    # source, which the registry's generic `uv add` would drop.
                    code=issue.code if issue else "EASYCAT_E202",
                    fix=install_fix(extra, project_root=selected.project_root),
                    role=issue.role if issue and issue.role else role.role,
                    field=extra,
                )
            )
    return results


def check_selected_backends(selected: SelectedApp | None) -> list[CheckResult]:
    """One ``fail`` row per SELECTED backend whose own SDK is absent.

    The peer of :func:`check_selected_extras` for the gap an extras check
    structurally cannot find: these backends declare NO pip extra (a vendor SDK
    such as Krisp ships no PyPI package), so ``EASYCAT_E202``'s
    ``uv add 'easycat[...]'`` would name an extra that does not exist — hence
    ``EASYCAT_E211`` and a fix that names the SDK instead.

    ``code`` / ``detail`` / ``fix`` / ``field`` come straight off the planner
    issue, so this row, ``easycat plan``'s coded row, and ``/plan``'s ``issues``
    entry report one cause identically. Nothing is imported here — detection
    happened in the planner via ``find_spec`` — and the row is emitted only for
    a SELECTED role, so a disabled stage's backend is never a doctor failure.
    """
    if selected is None:
        return []
    results: list[CheckResult] = []
    for role in selected.roles:
        if not role.backend_missing:
            continue
        entry = f"{role.role}:{role.provider}"
        issue = selected.issue_for("missing_backend", entry)
        if issue is None:
            # Only reachable for a hand-built ``SelectedApp``: the manifest
            # projection derives the roles and the issues from one plan.
            coded = EASYCAT_E211(role=role.role, provider=role.provider)
            code, detail, fix = coded.code, coded.message, coded.rendered_fix() or ""
        else:
            code, detail, fix = issue.code, issue.detail, issue.fix
        results.append(
            CheckResult(
                name=f"backend_{role.role}",
                status="fail",
                detail=detail,
                requirement="required",
                code=code,
                fix=fix,
                role=role.role,
                field=entry,
            )
        )
    return results


def check_selection_defects(selected: SelectedApp | None) -> list[CheckResult]:
    """One ``fail`` row per incomplete-selection defect on the chosen profile.

    ``code`` / ``detail`` / ``fix`` / ``field`` come straight off the issue, so
    doctor prints the same code and fix text the startup path raises.

    It deliberately does NOT emit rows for ``reason == "unset_reference"``: every
    manifest reference var is already in ``SelectedApp.required_env``, so
    ``check_env_vars`` emits one ``env_<var>`` row for it with
    ``code=_env_code(selected, var, fallback=...)`` -> ``"EASYCAT_E604"``.
    Emitting here too would produce two rows for one cause.
    """
    if selected is None:
        return []
    return [
        CheckResult(
            name=f"selection_{issue.reason}",
            status="fail",
            detail=issue.detail,
            requirement="required",
            code=issue.code,
            fix=issue.fix,
            role=issue.role,
            field=issue.field,
        )
        for issue in selected.issues
        if issue.reason == "incomplete_selection"
    ]
