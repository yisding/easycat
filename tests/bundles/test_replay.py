"""Unit tests for :mod:`easycat.bundles.replay`: records in order, and audio."""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from easycat.bundles.bundle import FORMAT_VERSION, BundleValidationError, RunBundle

# ── Helpers ──────────────────────────────────────────────────────


def _write_bundle(
    tmp_path: Path,
    records: list[dict],
    *,
    artifacts: dict[str, bytes] | None = None,
) -> Path:
    """Write a minimal bundle on disk for round-trip tests."""
    path = tmp_path / "b.zip"
    manifest = {"format_version": FORMAT_VERSION}
    journal_ndjson = "\n".join(json.dumps(r) for r in records)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("journal.ndjson", journal_ndjson)
        for ref, data in (artifacts or {}).items():
            zf.writestr(f"artifacts/{ref}.bin", data)
    return path


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize("sample_rate", [[16000], float("inf")])
def test_audio_replay_coerces_malformed_pcm_metadata(tmp_path, sample_rate):
    """Optional audio metadata cannot make either replay path crash."""
    audio = b"audio"
    audio_ref = _sha256(audio)
    for name, stage, ref_key, method in (
        ("stage_start", "stt", "input_ref", "replay_stt_audio"),
        ("tts_frame", "tts", "output_ref", "replay_audio"),
    ):
        bundle = RunBundle.load(
            _write_bundle(
                tmp_path,
                records=[
                    {
                        "sequence": 1,
                        "name": name,
                        "data": {"stage": stage, "sample_rate": sample_rate},
                        ref_key: audio_ref,
                    }
                ],
                artifacts={audio_ref: audio},
            )
        )

        chunks = getattr(bundle, method)()

        assert len(chunks) == 1
        assert chunks[0].sample_rate == 0


def test_tts_audio_replay_coerces_nonfinite_duration(tmp_path):
    """Duration metadata remains safe for callers that schedule replay chunks."""
    audio = b"audio"
    audio_ref = _sha256(audio)
    bundle = RunBundle.load(
        _write_bundle(
            tmp_path,
            records=[
                {
                    "sequence": 1,
                    "name": "tts_frame",
                    "data": {"stage": "tts", "duration_ms": float("inf")},
                    "output_ref": audio_ref,
                }
            ],
            artifacts={audio_ref: audio},
        )
    )

    chunks = bundle.replay_audio()

    assert chunks[0].duration_ms == 0.0


# ── RunBundle.replay ─────────────────────────────────────────────


class TestReplay:
    def _basic_bundle(self, tmp_path: Path) -> RunBundle:
        input_blob = b"audio-in"
        output_blob = b"audio-out"
        input_ref = _sha256(input_blob)
        output_ref = _sha256(output_blob)
        records = [
            {"sequence": 1, "kind": "event", "name": "turn_started", "turn_id": "t1"},
            {
                "sequence": 2,
                "kind": "event",
                "name": "stage_start",
                "turn_id": "t1",
                "data": {"stage": "stt"},
                "input_ref": input_ref,
            },
            {
                "sequence": 3,
                "kind": "event",
                "name": "stage_complete",
                "turn_id": "t1",
                "data": {
                    "stage": "stt",
                    "transcript": "hello world",
                    "timing": {"wall_ns": 123, "stage_ms": 42},
                },
                "output_ref": output_ref,
            },
            {"sequence": 4, "kind": "event", "name": "turn_ended", "turn_id": "t1"},
        ]
        path = _write_bundle(
            tmp_path,
            records=records,
            artifacts={input_ref: input_blob, output_ref: output_blob},
        )
        return RunBundle.load(path)

    def test_walks_records_and_attaches_blobs(self, tmp_path):
        bundle = self._basic_bundle(tmp_path)
        frames = bundle.replay()
        assert len(frames) == 4
        # Blobs are resolved via artifact_blobs.
        stt_complete = next(f for f in frames if f.sequence == 3)
        assert stt_complete.output_blob == b"audio-out"
        stt_start = next(f for f in frames if f.sequence == 2)
        assert stt_start.input_blob == b"audio-in"

    def test_frames_keep_the_recorded_data_unchanged(self, tmp_path):
        bundle = self._basic_bundle(tmp_path)
        frames = bundle.replay()
        stt_complete = next(f for f in frames if f.sequence == 3)
        assert stt_complete.data["transcript"] == "hello world"
        assert stt_complete.data["timing"]["wall_ns"] == 123
        assert stt_complete.data["timing"]["stage_ms"] == 42

    def test_stage_filter(self, tmp_path):
        records = [
            {
                "sequence": 1,
                "kind": "event",
                "name": "stage_complete",
                "data": {"stage": "stt"},
            },
            {
                "sequence": 2,
                "kind": "event",
                "name": "stage_complete",
                "data": {"stage": "tts"},
            },
        ]
        bundle = RunBundle.load(_write_bundle(tmp_path, records=records))
        frames = bundle.replay(stages=["tts"])
        assert [f.sequence for f in frames] == [2]

    def test_from_to_sequence_bounds(self, tmp_path):
        records = [{"sequence": i, "kind": "event", "name": "evt"} for i in range(1, 11)]
        bundle = RunBundle.load(_write_bundle(tmp_path, records=records))
        frames = bundle.replay(from_sequence=3, to_sequence=5)
        assert [f.sequence for f in frames] == [3, 4, 5]

    def test_rejects_records_with_malformed_sequences_before_replay(self, tmp_path):
        records = [
            {"sequence": "2", "kind": "event", "name": "bad-string"},
            {"sequence": True, "kind": "event", "name": "bad-bool"},
            {"sequence": 3, "kind": "event", "name": "ok"},
        ]

        with pytest.raises(BundleValidationError) as exc_info:
            RunBundle.load(_write_bundle(tmp_path, records=records))

        assert exc_info.value.reason_code == "INVALID_JOURNAL"

    def test_normalizes_unhashable_turn_id(self, tmp_path):
        records = [
            {
                "sequence": 1,
                "kind": "event",
                "name": "stage_complete",
                "turn_id": ["untrusted"],
                "data": {"stage": "stt", "transcript": "hello"},
            }
        ]
        bundle = RunBundle.load(_write_bundle(tmp_path, records=records))

        frames = bundle.replay()

        assert frames[0].turn_id is None
        assert frames[0].data["transcript"] == "hello"

    def test_tool_call_records_are_read_like_any_other(self, tmp_path):
        records = [
            {"sequence": 1, "kind": "event", "name": "turn_started"},
            {
                "sequence": 2,
                "kind": "framework_transition",
                "name": "tool_call",
                "data": {
                    "phase": "start",
                    "tool_name": "get_weather",
                    "tool_call_id": "c1",
                },
            },
            {
                "sequence": 3,
                "kind": "framework_transition",
                "name": "tool_call",
                "data": {
                    "phase": "result",
                    "tool_name": "get_weather",
                    "tool_call_id": "c1",
                },
            },
        ]
        bundle = RunBundle.load(_write_bundle(tmp_path, records=records))

        frames = bundle.replay()

        assert [f.sequence for f in frames] == [1, 2, 3]
        assert [f.data.get("phase") for f in frames[1:]] == ["start", "result"]

    @pytest.mark.parametrize("sequence", [None, "2", True])
    def test_tool_record_with_malformed_sequence_is_rejected(self, tmp_path, sequence):
        records = [
            {
                "sequence": sequence,
                "kind": "framework_transition",
                "name": "tool_call",
                "data": {
                    "phase": "start",
                    "tool_name": "get_weather",
                    "tool_call_id": "c1",
                },
            }
        ]

        with pytest.raises(BundleValidationError) as exc_info:
            RunBundle.load(_write_bundle(tmp_path, records=records))

        assert exc_info.value.reason_code == "INVALID_JOURNAL"


# ── Bundle.artifact_blobs round-trip ─────────────────────────────


class TestArtifactBlobsRoundTrip:
    def test_load_populates_artifact_blobs(self, tmp_path):
        blob_a = b"content-A"
        blob_b = b"content-B"
        ref_a = _sha256(blob_a)
        ref_b = _sha256(blob_b)
        bundle = RunBundle.load(
            _write_bundle(
                tmp_path,
                records=[],
                artifacts={ref_a: blob_a, ref_b: blob_b},
            )
        )
        assert bundle.artifact_blobs[ref_a] == blob_a
        assert bundle.artifact_blobs[ref_b] == blob_b
        # artifact_index is still populated with size info.
        assert bundle.artifact_index[ref_a].size_bytes == len(blob_a)
