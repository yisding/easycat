"""The numbers of one recording, for ``show`` and for the pack that ``export`` writes."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from easycat.bundles.bundle import RunBundle
from easycat.bundles.issues import build_issues
from easycat.bundles.summary import summarise_annotations, summarise_bundle_records
from easycat.bundles.turn_timeline import turn_waterfall


def summarise(
    recording: RunBundle, *, annotations: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Count and time what happened. Nothing that was said is in here.

    ``annotations`` are the verdicts that a reviewer saved next to the bundle.
    """
    records = list(recording.records())
    return {
        **summarise_bundle_records(records).to_dict(),
        "turns": turn_waterfall(records),
        "issues": build_issues(records, artifact_resolver=recording.artifact_blobs.get),
        "annotations": summarise_annotations(annotations or {}).to_dict(),
        "provider_versions": dict(recording.manifest.provider_versions),
        "journal_dropped_records": recording.manifest.journal_dropped_records,
        "artifact_count": len(recording.artifact_index),
    }
