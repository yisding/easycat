"""Optional dependencies: import one or say which extra installs it, and read its version."""

from __future__ import annotations

import importlib
import importlib.util
import sys
from types import ModuleType

PORTAUDIO_INSTALL_FIX = (
    "Install PortAudio first (Debian/Ubuntu: `sudo apt-get install libportaudio2`; "
    "macOS: `brew install portaudio`), then retry."
)


def install_hint(*extras: str) -> str:
    """Say how to install ``extras``, next to those that are there already."""
    options = " ".join(f"--extra {extra}" for extra in extras)
    # Without ``--inexact``, ``uv sync`` removes every extra that it does not name.
    return (
        f"Install with: uv add 'easycat[{','.join(extras)}]'. "
        f"From the EasyCat repo, use: uv sync --inexact {options}."
    )


def _extra_install_hint(extra: str | None) -> str:
    return "" if extra is None else f" {install_hint(extra)}"


def _coded_extra_error(exc: ImportError, extra: str | None) -> ImportError:
    """Tag a missing-extra ``ImportError`` with ``EASYCAT_E202`` (type unchanged).

    The message and the exception TYPE are untouched, so every ``except
    ImportError`` keeps working. Unlike ``SystemExit``, ``ImportError`` has no
    load-bearing ``.code``, so :func:`~easycat.errors._attach_error_code` is the
    right mechanism here. ``easycat.errors`` is a stdlib-only leaf and the
    import lives in the failure branch, so ``import easycat._internal.extras`` gains no
    weight.

    Untagged when no extra is named (there is nothing to install) and for the
    PortAudio ``OSError`` branch, where the extra IS installed and the system
    library is not — doctor reports that condition as ``EASYCAT_E209``.
    """
    if extra is not None:
        from easycat.errors import EASYCAT_E202, _attach_error_code

        _attach_error_code(exc, EASYCAT_E202(extra=extra))
    return exc


def is_installed(module_name: str) -> bool:
    """Return whether a module's top-level package can be found, without importing it."""
    try:
        return importlib.util.find_spec(module_name.partition(".")[0]) is not None
    except ValueError:  # A module that is loaded and has no spec, such as a test double.
        return True


def _module_is_missing(module_name: str) -> bool:
    """Return whether ``module_name`` (or a parent package of it) is not installed.

    ``importlib.util.find_spec("pkg.sub")`` imports ``pkg`` first, so a missing
    parent raises ``ModuleNotFoundError`` instead of returning ``None``. That
    counts as missing only when the module it names is ``module_name`` itself
    or one of its parents; any other import failure (a broken transitive
    dependency of an installed parent) is left to :func:`require_module`'s
    import step, which reports it as a dependency that failed to load.
    """
    if module_name in sys.modules:
        return False
    try:
        return importlib.util.find_spec(module_name) is None
    except ModuleNotFoundError as exc:
        missing = exc.name
        return missing is not None and (
            module_name == missing or module_name.startswith(f"{missing}.")
        )
    except (ImportError, ValueError):
        return False


def require_module(
    module_name: str,
    *,
    extra: str | None = None,
    purpose: str | None = None,
) -> ModuleType:
    """Import and return a module or raise a clear missing-extra error."""
    if _module_is_missing(module_name):
        hint = _extra_install_hint(extra)
        label = purpose or module_name
        raise _coded_extra_error(
            ImportError(f"{label} requires the {module_name} package.{hint}"), extra
        )
    try:
        return importlib.import_module(module_name)
    except ImportError as exc:
        # The package itself is present (find_spec found it above) but importing it
        # failed because one of its own dependencies is missing or broken. This is
        # common for optional extras that pull native/transitive deps.
        hint = _extra_install_hint(extra)
        label = purpose or module_name
        raise _coded_extra_error(
            ImportError(
                f"{label} could not import {module_name} "
                f"(a dependency failed to load): {exc}.{hint}"
            ),
            extra,
        ) from exc
    except OSError as exc:
        portaudio = module_name == "sounddevice"
        hint = f" {PORTAUDIO_INSTALL_FIX}" if portaudio else _extra_install_hint(extra)
        label = purpose or module_name
        raise _coded_extra_error(
            ImportError(f"{label} could not load {module_name}: {exc}.{hint}"),
            None if portaudio else extra,
        ) from exc


def get_package_version(package: str) -> str:
    """Return the installed version of *package*, or ``"unknown"``."""
    from importlib.metadata import version

    try:
        return version(package)
    except Exception:  # a broken install must not break version reporting
        return "unknown"


def make_version_info(
    provider: str,
    *,
    model: str = "unknown",
    api_version: str = "unknown",
    package: str | None = None,
) -> dict[str, str]:
    """Build what ``version_info()`` of a provider returns.

    *package* is the client library, and its installed version goes into the record.
    """
    return {
        "provider": provider,
        "model": model,
        "api_version": api_version,
        "sdk_version": get_package_version(package) if package else "unknown",
    }
