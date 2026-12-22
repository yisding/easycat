"""The rows ``easycat doctor`` reports, and how each learned what it says."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from easycat.errors import EasyCatError

# How a check row learned what it reports. ``static`` reads declared metadata,
# environment variables, and module availability (``find_spec``); the other four
# name the resource the row actually touched, so the probe boundary the plan asks
# for is visible in ``--json`` without a new flag.
ProbeKind = Literal["static", "import", "filesystem", "network", "hardware"]

PROBE_KINDS: tuple[ProbeKind, ...] = ("static", "import", "filesystem", "network", "hardware")


@dataclass
class CheckResult:
    """One row in the doctor report."""

    name: str
    status: str  # "ok" | "fail" | "skip"
    detail: str = ""
    requirement: Literal["required", "optional", "unused", "not_applicable"] = "required"
    code: str = ""  # EASYCAT_Exxx when status == "fail"
    fix: str = ""  # one-liner suggestion shown to TTY users
    role: str = ""  # pipeline role that needs this, when a profile was selected
    field: str = ""  # the env var / install extra / manifest path at fault
    probe: ProbeKind = "static"

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
            "requirement": self.requirement,
        }
        if self.code:
            payload["code"] = self.code
        if self.fix:
            payload["fix"] = self.fix
        if self.role:
            payload["role"] = self.role
        if self.field:
            payload["field"] = self.field
        payload["probe"] = self.probe
        return payload


@dataclass(frozen=True, slots=True)
class ScaffoldRequirements:
    """Readiness requirements embedded by ``easycat init`` in pyproject.toml."""

    template: str
    required_env: tuple[str, ...]
    optional_env: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class FixResult:
    """One explicit mutation attempted by ``doctor --fix``."""

    action: Literal["create_directory"]
    target: str
    status: Literal["applied", "failed"]
    detail: str

    def as_dict(self) -> dict[str, str]:
        return {
            "action": self.action,
            "target": self.target,
            "status": self.status,
            "detail": self.detail,
        }


def _registry_fix(code: str, **context: str) -> str:
    """The registry's fix text for *code* with *context* applied, or ``""``.

    Reuses :meth:`EasyCatError.rendered_fix`'s missing-substitution guard, so a
    template whose placeholder the caller did not supply falls back to the raw
    template instead of raising.

    Only the rows whose hand-written fix DUPLICATED the registry are derived
    this way (E201, E203, E210/E604). E204/E206/E207/E208/E209 deliberately keep
    their situational fixes (``chmod u+w {path}``, ``easycat doctor --fix  #
    creates {path}``, the PortAudio install line): those name the exact local
    condition doctor just observed and are strictly better than the registry's
    generic text. ``EASYCAT_E202``'s extras row keeps ``install_fix`` for the
    same reason — it respects a Git-/path-pinned ``easycat`` dependency.
    """
    return EasyCatError(code, "", **context).rendered_fix() or ""
