"""Tests for the read-only bundle annotation sidecar."""

from __future__ import annotations

import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import easycat.bundles.annotations as annotations_mod
from easycat.bundles.annotations import (
    FAILURE_TYPES,
    MAX_ANNOTATIONS,
    MAX_SIDECAR_BYTES,
    SCHEMA_VERSION,
    Annotation,
    AnnotationError,
    load_annotations,
    save_annotation,
    sidecar_path,
)


def test_save_and_load_round_trips(tmp_path: Path) -> None:
    bundle = tmp_path / "call.zip"
    record = save_annotation(
        bundle,
        Annotation(
            turn_id="t1",
            passed=False,
            failure_type="tts_cutoff",
            score=2,
            notes="bot got cut off",
        ),
    )
    assert record["passed"] is False
    assert record["failure_type"] == "tts_cutoff"
    assert record["score"] == 2
    assert record["notes"] == "bot got cut off"
    assert "updated_at" in record

    loaded = load_annotations(bundle)
    assert set(loaded) == {"t1"}
    assert loaded["t1"]["failure_type"] == "tts_cutoff"
    assert loaded["t1"]["score"] == 2

    # Sidecar lands at <bundle>.annotations.json with the schema envelope.
    sidecar = sidecar_path(bundle)
    assert sidecar.exists()
    payload = json.loads(sidecar.read_text(encoding="utf-8"))
    assert payload["schema_version"] == SCHEMA_VERSION
    assert "t1" in payload["annotations"]


def test_save_is_read_modify_write_per_turn(tmp_path: Path) -> None:
    bundle = tmp_path / "call.zip"
    save_annotation(bundle, Annotation(turn_id="t1", passed=True, score=5))
    save_annotation(bundle, Annotation(turn_id="t2", passed=False, failure_type="asr_error"))
    # Re-annotating t1 must upsert, not wipe t2.
    save_annotation(bundle, Annotation(turn_id="t1", passed=False, notes="changed my mind"))

    loaded = load_annotations(bundle)
    assert set(loaded) == {"t1", "t2"}
    assert loaded["t1"]["passed"] is False
    assert loaded["t1"]["notes"] == "changed my mind"
    assert loaded["t2"]["failure_type"] == "asr_error"


@pytest.mark.parametrize(
    "fields",
    [
        *({"failure_type": name} for name in FAILURE_TYPES),
        *({"score": score} for score in (1, 5, None)),
        *({"passed": verdict} for verdict in (True, False, None)),
        {"notes": "x" * 4000},
    ],
)
def test_a_valid_annotation(fields: dict[str, object]) -> None:
    assert Annotation(turn_id="t1", **fields).to_record().items() >= fields.items()


@pytest.mark.parametrize(
    "fields",
    [
        {"turn_id": ""},
        {"failure_type": "not_a_real_type"},
        {"score": 0},
        {"score": 6},
        {"score": True},
        {"score": 2.5},
        {"passed": "yes"},
        {"notes": "x" * 4001},
        {"notes": None},
    ],
)
def test_an_invalid_annotation(fields: dict[str, object]) -> None:
    with pytest.raises(AnnotationError, match=next(iter(fields))):
        Annotation(**{"turn_id": "t1", **fields})


@pytest.mark.parametrize(
    "content",
    [
        None,
        "{not valid json",
        "[1, 2, 3]",
        '{"annotations": "nope"}',
        '{"annotations":' + "[" * 2000 + "]" * 2000 + "}",
        " " * (MAX_SIDECAR_BYTES + 1),
        b"\xff\xfe\xfa",
    ],
    ids=["missing", "not-json", "a-list", "bad-map", "too-deep", "too-large", "not-text"],
)
def test_an_unusable_file_counts_as_no_annotations(
    tmp_path: Path, content: str | bytes | None
) -> None:
    bundle = tmp_path / "call.zip"
    if content is not None:
        data = content.encode() if isinstance(content, str) else content
        sidecar_path(bundle).write_bytes(data)
    assert load_annotations(bundle) == {}


def test_save_does_not_touch_the_bundle(tmp_path: Path) -> None:
    bundle = tmp_path / "call.zip"
    bundle.write_bytes(b"ORIGINAL BUNDLE BYTES")
    before = bundle.read_bytes()
    save_annotation(bundle, Annotation(turn_id="t1", passed=True))
    assert bundle.read_bytes() == before


def test_load_annotations_rejects_over_count_cap_sidecar(tmp_path: Path) -> None:
    bundle = tmp_path / "call.zip"
    annotations = {f"t{i}": {"passed": True} for i in range(MAX_ANNOTATIONS + 1)}
    sidecar_path(bundle).write_text(
        json.dumps({"schema_version": SCHEMA_VERSION, "annotations": annotations}),
        encoding="utf-8",
    )
    assert load_annotations(bundle) == {}
    # And the next save writes a new file, instead of failing on the limit forever.
    save_annotation(bundle, Annotation(turn_id="fresh", passed=True))
    assert set(load_annotations(bundle)) == {"fresh"}


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="this system has no named pipes")
def test_a_pipe_does_not_block_the_reader(tmp_path: Path) -> None:
    bundle = tmp_path / "call.zip"
    os.mkfifo(sidecar_path(bundle))

    assert load_annotations(bundle) == {}


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot refuse a link when it opens a file")
def test_a_link_is_not_followed(tmp_path: Path) -> None:
    bundle, other = tmp_path / "call.zip", tmp_path / "other.zip"
    save_annotation(other, Annotation(turn_id="t1", passed=True))
    sidecar_path(bundle).symlink_to(sidecar_path(other))

    assert load_annotations(bundle) == {}


def test_two_reviewers_at_once_keep_both_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = tmp_path / "call.zip"
    both_loaded = threading.Barrier(2)
    real_load = annotations_mod.load_annotations

    def slow_load(bundle_path: str | Path) -> dict[str, dict[str, object]]:
        loaded = real_load(bundle_path)
        try:
            both_loaded.wait(timeout=0.2)
        except threading.BrokenBarrierError:
            pass  # The other one waits for its turn, as it should.
        return loaded

    monkeypatch.setattr(annotations_mod, "load_annotations", slow_load)
    with ThreadPoolExecutor() as pool:
        list(pool.map(lambda turn: save_annotation(bundle, Annotation(turn)), ["t1", "t2"]))

    assert set(real_load(bundle)) == {"t1", "t2"}


def test_serve_run_bundle_propagates_annotation_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from easycat.bundles.bundle import RunBundle
    from easycat.debugger import server

    captured = []
    monkeypatch.setattr(server, "_serve", lambda source, **_kwargs: captured.append(source))

    bundle_path = tmp_path / "call.zip"
    server.serve_run_bundle(
        RunBundle(),
        label="call.zip",
        annotate_path=bundle_path,
        open_browser=False,
    )

    assert captured[0]._annotate_path == bundle_path


def test_save_annotation_rejects_unknown_allowed_turn(tmp_path: Path) -> None:
    bundle = tmp_path / "call.zip"
    with pytest.raises(AnnotationError, match="does not exist"):
        save_annotation(bundle, Annotation(turn_id="missing"), allowed_turn_ids={"known"})


def test_save_annotation_caps_record_count(tmp_path: Path) -> None:
    bundle = tmp_path / "call.zip"
    annotations = {f"t{i}": {"passed": True} for i in range(MAX_ANNOTATIONS)}
    sidecar_path(bundle).write_text(
        json.dumps({"schema_version": SCHEMA_VERSION, "annotations": annotations}),
        encoding="utf-8",
    )
    with pytest.raises(AnnotationError, match="limited"):
        save_annotation(bundle, Annotation(turn_id="too-many"))
    # Existing turns can still be updated at the cap.
    save_annotation(bundle, Annotation(turn_id="t0", notes="updated"))
    assert load_annotations(bundle)["t0"]["notes"] == "updated"


def test_save_annotation_caps_serialized_sidecar_size(tmp_path: Path, monkeypatch) -> None:
    bundle = tmp_path / "call.zip"
    monkeypatch.setattr(annotations_mod, "MAX_SIDECAR_BYTES", 200)
    with pytest.raises(AnnotationError, match="bytes"):
        save_annotation(bundle, Annotation(turn_id="t1", notes="x" * 180))
