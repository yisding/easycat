"""What the debugger shows: a recording, or a session that is running."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from easycat.bundles.audio_health import AUDIO_ANALYSIS_BYTE_CAP
from easycat.bundles.bundle import RunBundle
from easycat.bundles.export import export_debug_bundle, slice_bundle_by_turn
from easycat.bundles.replay import ReplayFrame
from easycat.bundles.serialize import record_to_dict, safe_config_snapshot_from_session

if TYPE_CHECKING:
    from easycat.session import Session

# The most frames in one answer of /api/replay. A typical call has a few thousand records.
# The page says when it does not show all of them.
_REPLAY_FRAME_LIMIT = 5000


class DebuggerSource:
    """What the page reads. This one has nothing in it, like dev mode before the first call."""

    label = "no session"
    #: Whether more can be recorded. Then the page follows ``latest_sequence``.
    is_live = False
    #: The bundle file. The verdicts of a reviewer are saved next to it.
    annotate_path: Path | None = None

    def manifest(self) -> dict[str, Any]:
        """Return what the page says about the source, and which buttons it shows."""
        return {
            "source": "session",
            "session_id": "",
            "is_live": self.is_live,
            "supports_replay": False,
            "supports_export": False,
            "supports_annotate": self.annotate_path is not None,
        }

    def records(self) -> list[dict[str, Any]]:
        return []

    def latest_sequence(self) -> int:
        """Return the number of the last record, without reading the journal."""
        return 0

    def records_after(self, sequence: int, limit: int) -> list[dict[str, Any]]:
        """Return the next *limit* records, without reading the others."""
        return []

    def artifact(self, ref: str) -> bytes | None:
        return None

    def artifact_for_analysis(self, ref: str) -> bytes | None:
        """Return the start and the end of an artifact that is too long to check as a whole."""
        return self.artifact(ref)

    def replay(self, **options: Any) -> dict[str, Any]:
        """Return the frames of :meth:`RunBundle.replay` as JSON."""
        raise NotImplementedError

    def export(self, path: Path, turn_id: str | None = None) -> None:
        """Write a bundle of everything, or of one turn. An unknown turn is a ValueError."""
        raise NotImplementedError


class RecordingSource(DebuggerSource):
    """A recording, which does not change."""

    def __init__(self, bundle: RunBundle, *, label: str, annotate_path: Path | None = None):
        self.label = label
        self.annotate_path = annotate_path
        self._bundle = bundle
        self._records = list(bundle.records())

    def manifest(self) -> dict[str, Any]:
        bundle = self._bundle
        return {
            **super().manifest(),
            "source": "bundle",
            "name": self.label,
            "format_version": bundle.format_version,
            "provider_versions": bundle.manifest.provider_versions,
            "config_snapshot": bundle.manifest.config_snapshot,
            "journal_dropped_records": bundle.manifest.journal_dropped_records,
            "sharing_banner": bundle.sharing_banner,
            "record_count": len(self._records),
            "artifact_count": len(bundle.artifact_blobs),
            "supports_replay": True,
            "supports_export": True,
        }

    def records(self) -> list[dict[str, Any]]:
        return self._records

    def artifact(self, ref: str) -> bytes | None:
        return self._bundle.artifact_blobs.get(ref)

    def replay(self, **options: Any) -> dict[str, Any]:
        frames = self._bundle.replay(**options)
        shown = frames[:_REPLAY_FRAME_LIMIT]
        return {
            "frame_count": len(shown),
            "total_frames": len(frames),
            "frames_truncated": len(frames) > len(shown),
            "frames": [_frame_to_json(frame) for frame in shown],
        }

    def export(self, path: Path, turn_id: str | None = None) -> None:
        bundle = self._bundle
        if turn_id is not None:
            bundle = slice_bundle_by_turn(bundle, turn_id)
        bundle.save(path)


class SessionSource(DebuggerSource):
    """A session that is running. Everything is read from it when the page asks."""

    is_live = True

    def __init__(self, session: Session) -> None:
        self.label = f"session {session.session_id}"
        self._session = session

    def manifest(self) -> dict[str, Any]:
        session = self._session
        return {
            **super().manifest(),
            "session_id": session.session_id,
            "is_running": session.is_running,
            "turn_state": str(session.turn_state),
            "config_snapshot": safe_config_snapshot_from_session(session),
            "journal_dropped_records": getattr(session._journal, "dropped_records", 0),
            "supports_export": session.journal is not None,
        }

    def records(self) -> list[dict[str, Any]]:
        return self._read()

    def records_after(self, sequence: int, limit: int) -> list[dict[str, Any]]:
        return self._read(start=sequence + 1, limit=limit)

    def _read(self, **part: int) -> list[dict[str, Any]]:
        journal = self._session.journal
        return [record_to_dict(r) for r in journal.read(**part)] if journal else []

    def latest_sequence(self) -> int:
        journal = self._session.journal
        return journal.latest_sequence if journal else 0

    def artifact(self, ref: str) -> bytes | None:
        store = self._session._artifact_store
        return store.get(ref) if store else None

    def artifact_for_analysis(self, ref: str) -> bytes | None:
        store = self._session._artifact_store
        if store is None:
            return None
        # Both parts start on a whole 16-bit sample.
        return store.get_head_tail(ref, byte_cap=AUDIO_ANALYSIS_BYTE_CAP, align=2)

    def export(self, path: Path, turn_id: str | None = None) -> None:
        export_debug_bundle(self._session, path, overwrite=True)
        if turn_id is not None:
            slice_bundle_by_turn(RunBundle.load(path), turn_id).save(path)


def _frame_to_json(frame: ReplayFrame) -> dict[str, Any]:
    """Return a frame with the size of its audio. The page loads the audio when it needs it."""
    return {
        "sequence": frame.sequence,
        "stage": frame.stage,
        "kind": frame.kind,
        "name": frame.name,
        "turn_id": frame.turn_id,
        "data": frame.data,
        "input_ref": frame.input_ref,
        "output_ref": frame.output_ref,
        "input_blob_size": len(frame.input_blob or b""),
        "output_blob_size": len(frame.output_blob or b""),
        "error": frame.error,
    }
