"""Write bundle files by hand, so that a test can also write a damaged one."""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path
from typing import Any

from easycat.bundles.bundle import FORMAT_VERSION


def ref_of(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def write_bundle(
    folder: Path,
    *records: dict[str, Any],
    manifest: Any = None,
    journal: bytes | None = None,
    artifacts: tuple[bytes, ...] = (),
    members: dict[str, bytes] | None = None,
) -> Path:
    """Write a bundle with *records*. *journal* and *members* go in as they are."""
    if manifest is None:
        manifest = {"format_version": FORMAT_VERSION}
    if journal is None:
        journal = "\n".join(json.dumps(record) for record in records).encode()
    path = folder / "written.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "manifest.json", manifest if isinstance(manifest, bytes) else json.dumps(manifest)
        )
        archive.writestr("journal.ndjson", journal)
        for payload in artifacts:
            archive.writestr(f"artifacts/{ref_of(payload)}.bin", payload)
        for name, payload in (members or {}).items():
            archive.writestr(name, payload)
    return path
