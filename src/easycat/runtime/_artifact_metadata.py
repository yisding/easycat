"""Persisted sidecar formats for the filesystem artifact store: accounting, epoch, retirement."""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass

_ACCOUNTING_FILENAME = ".easycat-artifact-bytes-v1.json"
_ACCOUNTING_VERSION = 1
_MAX_ACCOUNTING_FILE_BYTES = 4096
_ARTIFACT_EPOCH_FILENAME = ".easycat-artifact-epoch-v1.json"
_ARTIFACT_EPOCH_VERSION = 1
_ARTIFACT_RETIREMENT_FILENAME = ".easycat-artifact-retirement-v1.json"
_ARTIFACT_RETIREMENT_VERSION = 1
_MANAGED_ARTIFACT_SUFFIX = ".owner"
_MAX_ARTIFACT_EPOCH_FILE_BYTES = 256


class _UnsupportedArtifactAccountingVersion(ValueError):
    pass


def _is_sha256_ref(ref: str) -> bool:
    return len(ref) == 64 and all(char in "0123456789abcdef" for char in ref)


def _is_cleanup_token(token: str) -> bool:
    return len(token) == 32 and all(char in "0123456789abcdef" for char in token)


def _artifact_epoch_payload(epoch: str | None) -> bytes:
    return (
        json.dumps(
            {"epoch": epoch, "version": _ARTIFACT_EPOCH_VERSION},
            separators=(",", ":"),
            sort_keys=True,
        )
        + "\n"
    ).encode("ascii")


def _artifact_epoch_from_bytes(payload: bytes) -> str | None:
    if len(payload) > _MAX_ARTIFACT_EPOCH_FILE_BYTES:
        raise ValueError("artifact epoch file is too large")
    try:
        value = json.loads(payload.decode("ascii"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid artifact epoch JSON") from exc
    if not isinstance(value, dict) or set(value) != {"epoch", "version"}:
        raise ValueError("invalid artifact epoch shape")
    if value["version"] != _ARTIFACT_EPOCH_VERSION:
        raise ValueError("unsupported artifact epoch version")
    epoch = value["epoch"]
    if epoch is not None and (not isinstance(epoch, str) or not _is_cleanup_token(epoch)):
        raise ValueError("invalid artifact epoch")
    return epoch


def _artifact_retirement_payload(
    retiring_epoch: str | None,
    replacement_epoch: str,
) -> bytes:
    return (
        json.dumps(
            {
                "replacement_epoch": replacement_epoch,
                "retiring_epoch": retiring_epoch,
                "version": _ARTIFACT_RETIREMENT_VERSION,
            },
            separators=(",", ":"),
            sort_keys=True,
        )
        + "\n"
    ).encode("ascii")


def _artifact_retirement_from_bytes(payload: bytes) -> tuple[str | None, str]:
    if len(payload) > _MAX_ARTIFACT_EPOCH_FILE_BYTES:
        raise ValueError("artifact retirement intent is too large")
    try:
        value = json.loads(payload.decode("ascii"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid artifact retirement JSON") from exc
    if not isinstance(value, dict) or set(value) != {
        "replacement_epoch",
        "retiring_epoch",
        "version",
    }:
        raise ValueError("invalid artifact retirement shape")
    if value["version"] != _ARTIFACT_RETIREMENT_VERSION:
        raise ValueError("unsupported artifact retirement version")
    retiring_epoch = value["retiring_epoch"]
    if retiring_epoch is not None and (
        not isinstance(retiring_epoch, str) or not _is_cleanup_token(retiring_epoch)
    ):
        raise ValueError("invalid retiring artifact epoch")
    replacement_epoch = value["replacement_epoch"]
    if not isinstance(replacement_epoch, str) or not _is_cleanup_token(replacement_epoch):
        raise ValueError("invalid replacement artifact epoch")
    if retiring_epoch == replacement_epoch:
        raise ValueError("artifact retirement epochs must differ")
    return retiring_epoch, replacement_epoch


@dataclass(frozen=True, slots=True)
class _ArtifactAccounting:
    """Checksummed same-boot byte coordination and optional delete intent."""

    total_bytes: int
    revision: int = 0
    pending_delete_ref: str | None = None
    pending_delete_before_bytes: int = 0

    def to_bytes(self) -> bytes:
        pending = (
            None
            if self.pending_delete_ref is None
            else {
                "before_bytes": self.pending_delete_before_bytes,
                "kind": "delete",
                "ref": self.pending_delete_ref,
            }
        )
        accounting_fields = {
            "pending": pending,
            "revision": self.revision,
            "total_bytes": self.total_bytes,
            "version": _ACCOUNTING_VERSION,
        }
        canonical = json.dumps(
            accounting_fields,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("ascii")
        payload = {
            "checksum": hashlib.sha256(canonical).hexdigest(),
            **accounting_fields,
        }
        return (json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n").encode("ascii")

    @classmethod
    def from_bytes(  # noqa: C901, PLR0912 - strict persisted-schema validation
        cls,
        payload: bytes,
    ) -> _ArtifactAccounting:
        if len(payload) > _MAX_ACCOUNTING_FILE_BYTES:
            raise ValueError("artifact accounting file is too large")
        try:
            value = json.loads(payload.decode("ascii"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("invalid artifact accounting JSON") from exc
        if not isinstance(value, dict):
            raise ValueError("invalid artifact accounting shape")  # noqa: TRY004 domain-specific validation error
        version = value.get("version")
        if isinstance(version, bool) or not isinstance(version, int):
            raise ValueError("invalid artifact accounting version")  # noqa: TRY004 domain-specific validation error
        if version != _ACCOUNTING_VERSION:
            raise _UnsupportedArtifactAccountingVersion(
                f"unsupported artifact accounting version: {version}"
            )
        if set(value) != {
            "checksum",
            "pending",
            "revision",
            "total_bytes",
            "version",
        }:
            raise ValueError("invalid artifact accounting shape")
        total_bytes = value["total_bytes"]
        if isinstance(total_bytes, bool) or not isinstance(total_bytes, int) or total_bytes < 0:
            raise ValueError("invalid artifact byte total")
        revision = value["revision"]
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
            raise ValueError("invalid artifact accounting revision")
        pending = value["pending"]
        checksum = value["checksum"]
        if not isinstance(checksum, str) or not _is_sha256_ref(checksum):
            raise ValueError("invalid artifact accounting checksum")
        canonical = json.dumps(
            {
                "pending": pending,
                "revision": revision,
                "total_bytes": total_bytes,
                "version": version,
            },
            separators=(",", ":"),
            sort_keys=True,
        ).encode("ascii")
        expected_checksum = hashlib.sha256(canonical).hexdigest()
        if not hmac.compare_digest(checksum, expected_checksum):
            raise ValueError("artifact accounting checksum mismatch")
        if pending is None:
            return cls(total_bytes=total_bytes, revision=revision)
        if not isinstance(pending, dict) or set(pending) != {
            "before_bytes",
            "kind",
            "ref",
        }:
            raise ValueError("invalid pending artifact delete")
        if pending["kind"] != "delete":
            raise ValueError("unsupported pending artifact accounting mutation")
        ref = pending["ref"]
        before_bytes = pending["before_bytes"]
        if not isinstance(ref, str) or not _is_sha256_ref(ref):
            raise ValueError("invalid pending artifact ref")
        if (
            isinstance(before_bytes, bool)
            or not isinstance(before_bytes, int)
            or before_bytes < 0
            or before_bytes > total_bytes
        ):
            raise ValueError("invalid pending artifact byte count")
        return cls(
            total_bytes=total_bytes,
            revision=revision,
            pending_delete_ref=ref,
            pending_delete_before_bytes=before_bytes,
        )
