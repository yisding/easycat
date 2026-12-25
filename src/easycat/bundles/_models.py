"""Value types and errors shared by bundle readers and writers."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

FORMAT_VERSION = 1
_ARTIFACT_SIZE_CAP = 500_000_000
_SHA256_REF = re.compile(r"^[a-f0-9]{64}$")


class BundleError(RuntimeError): ...


class BundleExists(BundleError): ...


class BundleVersionError(BundleError): ...


class BundleValidationError(BundleError):
    def __init__(self, message: str, *, reason_code: str = "UNKNOWN") -> None:
        super().__init__(message)
        self.reason_code = reason_code


class BundleInUseError(BundleError): ...


class BundleRecoveryError(BundleError): ...


class DebugCaptureDisabledError(BundleError): ...


@dataclass(frozen=True)
class ArtifactEntry:
    ref: str
    size_bytes: int = 0


def checkpoint_id(sequence: int) -> str:
    """Convert a monotonic journal sequence to its public checkpoint id.

    ``stage_error`` records and exported context packs use ``cp_<sequence>`` to
    name another record. The journal itself orders records by the integer.
    """
    if sequence < 0:
        raise ValueError(f"checkpoint sequence must be non-negative, got {sequence}")
    return f"cp_{sequence}"


@dataclass(frozen=True)
class Manifest:
    format_version: int = FORMAT_VERSION
    provider_versions: dict[str, Any] = field(default_factory=dict)
    config_snapshot: dict[str, Any] = field(default_factory=dict)
    env_metadata: dict[str, str] = field(default_factory=dict)
    journal_dropped_records: int = 0
    sharing_banner: str = ""
