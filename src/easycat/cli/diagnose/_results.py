"""One line of the report that ``easycat doctor`` prints."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Literal

from easycat.errors import EasyCatError

Status = Literal["ok", "fail", "skip"]
#: What a check did to find out. ``static`` only read settings and names of packages.
Probe = Literal["static", "import", "filesystem", "network", "hardware"]


@dataclass(frozen=True)
class CheckResult:
    """What one check found. A ``skip`` is something that is missing and may stay so."""

    name: str
    status: Status
    detail: str
    #: Whether a bot can do without it.
    requirement: Literal["required", "optional"] = "required"
    #: The ``EASYCAT_Exxx`` code of a failure, and what to do about it.
    code: str = ""
    fix: str = ""
    #: The environment variable that this is about.
    field: str = ""
    probe: Probe = "static"

    def as_dict(self) -> dict[str, Any]:
        """Return the JSON of this line, without the parts that are empty."""
        return {key: value for key, value in asdict(self).items() if value}


def fix_for(code: str, **context: str) -> str:
    """Return what ``easycat explain`` says about repairing ``code``."""
    return EasyCatError(code, "", **context).rendered_fix() or ""
