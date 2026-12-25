"""Write what a session recorded to a bundle, a ``.zip`` that can be shared and replayed."""

from __future__ import annotations

import hashlib
import json
import math
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from easycat._internal.private_files import replace_file
from easycat.bundles._models import _ARTIFACT_SIZE_CAP
from easycat.bundles.bundle import (
    FORMAT_VERSION,
    ArtifactEntry,
    BundleExists,
    BundleValidationError,
    DebugCaptureDisabledError,
    Manifest,
    RunBundle,
)
from easycat.bundles.serialize import record_to_dict, safe_config_snapshot_from_session
from easycat.errors import EASYCAT_E401, _attach_error_code
from easycat.journal.artifacts import is_artifact_ref
from easycat.journal.base import JournalView
from easycat.journal.sanitize import DEV_BUNDLE_BANNER
from easycat.providers import provider_version_info

_JOURNAL_PAGE_SIZE = 1_000


def export_debug_bundle(
    session: object,
    path: str | Path,
    *,
    overwrite: bool = False,
) -> None:
    """Write the journal, artifacts and settings of a session to *path*.

    The session may still run, or be stopped.  Any object with a ``journal`` will do.
    When the write fails, an older bundle at *path* stays as it was.
    """
    path = Path(path)
    journal = _journal_of(session)
    level = getattr(session, "_debug", None)
    if level == "off" or (level is None and journal is None):
        raise DebugCaptureDisabledError("Debug capture is disabled (debug='off')")
    if path.exists() and not overwrite:
        raise BundleExists(f"Bundle already exists: {path}. Use overwrite=True to replace.")

    try:
        # The session goes on while this writes, and a full buffer drops records with their
        # artifacts.
        journal = _frozen(journal)
        artifacts = _frozen(getattr(session, "_artifact_store", None))
        manifest = Manifest(
            format_version=FORMAT_VERSION,
            provider_versions=_collect_provider_versions(session),
            config_snapshot=safe_config_snapshot_from_session(session),
            journal_dropped_records=getattr(journal, "dropped_records", 0),
            sharing_banner=DEV_BUNDLE_BANNER,
        )
        with (
            replace_file(path) as temporary,
            zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as archive,
        ):
            archive.writestr("manifest.json", json.dumps(vars(manifest), indent=2))
            refs = _write_journal(archive, journal)
            _write_artifacts(archive, refs, artifacts)
    except Exception as exc:
        _attach_error_code(
            exc,
            EASYCAT_E401(path=str(path), detail=str(exc)),
        )
        raise


def _journal_of(session: object) -> Any:
    journal = getattr(session, "_journal", None)
    if journal is None:
        journal = getattr(session, "journal", None)
    return journal._journal if isinstance(journal, JournalView) else journal


def _frozen(store: Any) -> Any:
    """Return a copy of what is kept in memory. Files stay, so they are read from the store."""
    snapshot = getattr(store, "snapshot", None)
    return snapshot() if callable(snapshot) else store


def _write_journal(archive: zipfile.ZipFile, journal: Any) -> set[str]:
    """Write one line for each record, and return the artifacts that the records name."""
    refs: set[str] = set()
    written = 0
    with archive.open("journal.ndjson", "w", force_zip64=True) as member:
        for record in _records(journal):
            line = json.dumps(record, default=str).encode("utf-8")
            if written:
                line = b"\n" + line
            written += len(line)
            if written > _ARTIFACT_SIZE_CAP:
                raise BundleValidationError(
                    "Journal exceeds 500MB cap", reason_code="SIZE_EXCEEDED"
                )
            member.write(line)
            for ref_key in ("input_ref", "output_ref"):
                ref = record.get(ref_key)
                if ref is None:
                    continue
                if not is_artifact_ref(ref):
                    raise BundleValidationError(
                        f"Journal {ref_key} must be a SHA-256 artifact ref or null",
                        reason_code="INVALID_REF",
                    )
                refs.add(ref)
    return refs


def _records(journal: Any) -> Iterator[dict[str, Any]]:
    """Read the journal in pages, up to the record that is the last one now."""
    if journal is None:
        return
    last = getattr(journal, "latest_sequence", math.inf)
    start = 0
    while True:
        page = [record_to_dict(r) for r in journal.read(start=start, limit=_JOURNAL_PAGE_SIZE)]
        for record in page:
            if record["sequence"] > last:
                return
            yield record
        if len(page) < _JOURNAL_PAGE_SIZE:
            return
        start = page[-1]["sequence"] + 1


def _write_artifacts(archive: zipfile.ZipFile, refs: set[str], store: Any) -> None:
    total_size = 0
    for ref in sorted(refs):
        data = None if store is None else store.get(ref)
        if data is None:
            raise BundleValidationError(
                f"Journal references missing artifact {ref}", reason_code="MISSING_ARTIFACT"
            )
        total_size += len(data)
        if total_size > _ARTIFACT_SIZE_CAP:
            raise BundleValidationError(
                "Total artifact size exceeds 500MB cap", reason_code="SIZE_EXCEEDED"
            )
        if hashlib.sha256(data).hexdigest() != ref:
            raise BundleValidationError(
                f"Artifact checksum does not match ref {ref!r}", reason_code="CHECKSUM_MISMATCH"
            )
        archive.writestr(f"artifacts/{ref}.bin", data)


def slice_bundle_by_turn(bundle: RunBundle, turn_id: str) -> RunBundle:
    """Return a bundle with only the records of one turn and the artifacts they name.

    The manifest stays that of the whole call. Raises ``ValueError`` for an unknown turn.
    """
    sliced_records = bundle.filter_by_turn(turn_id)
    if not sliced_records:
        raise ValueError(f"No journal records found for turn {turn_id!r}")

    referenced_refs: set[str] = set()
    for record in sliced_records:
        for ref_key in ("input_ref", "output_ref"):
            ref = record.get(ref_key)
            if isinstance(ref, str) and ref:
                referenced_refs.add(ref)

    artifact_index: dict[str, ArtifactEntry] = {}
    artifact_blobs: dict[str, bytes] = {}
    for ref in referenced_refs:
        blob = bundle.artifact_blobs.get(ref)
        if blob is None:
            continue
        artifact_blobs[ref] = blob
        artifact_index[ref] = ArtifactEntry(ref=ref, size_bytes=len(blob))

    journal_ndjson = "\n".join(
        json.dumps(record, default=str) for record in sliced_records
    ).encode("utf-8")

    return RunBundle(
        format_version=bundle.format_version,
        manifest=bundle.manifest,
        journal_ndjson=journal_ndjson,
        artifact_index=artifact_index,
        artifact_blobs=artifact_blobs,
        sharing_banner=bundle.manifest.sharing_banner or bundle.sharing_banner,
    )


def export_turn_bundle(source: RunBundle, turn_id: str, path: str | Path) -> None:
    """Write one turn of a bundle to a bundle of its own at *path*."""
    slice_bundle_by_turn(source, turn_id).save(path)


def _collect_provider_versions(session: object) -> dict[str, Any]:
    versions: dict[str, Any] = {}
    for attr in (
        "stt",
        "tts",
        "transport",
        "vad",
        "noise_reducer",
        "echo_canceller",
        "agent",
    ):
        provider = getattr(session, attr, None)
        if provider is not None:
            try:
                versions[attr] = provider_version_info(provider)
            except Exception:  # noqa: BLE001, S110 intentional boundary or best-effort cleanup
                pass
    return versions
