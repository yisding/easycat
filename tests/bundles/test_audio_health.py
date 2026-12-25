"""Finding distorted, silent, and missing audio in a recording."""

from __future__ import annotations

import math
from array import array
from typing import Any

import numpy as np
import pytest

from easycat.bundles.audio_health import (
    _MAX_ARTIFACTS_PER_SIDE,
    AUDIO_ANALYSIS_BYTE_CAP,
    RecordedAudio,
    find_clipping,
    find_dead_air,
    find_silent_callers,
    longest_clipped_run,
    rms,
)
from easycat.bundles.issues import build_issues


def _pcm16(samples: list[int]) -> bytes:
    """Little-endian int16 blob for *samples* (matches the stored artifact)."""
    return array("h", samples).tobytes()


def _clipped_blob(n: int = 200) -> bytes:
    return _pcm16([32767] * n)


def _silent_blob(n: int = 4000) -> bytes:
    return _pcm16([0] * n)


def _loud_blob(n: int = 4000) -> bytes:
    # A clean sine well above the silence floor, no clipping.
    return _pcm16([int(8000 * math.sin(i / 5.0)) for i in range(n)])


def _tts_frame(seq: int, ref: str, *, turn_id: str = "t1", **data) -> dict:
    record: dict = {
        "sequence": seq,
        "name": "tts_frame",
        "turn_id": turn_id,
        "output_ref": ref,
        "timing": {"wall_ns": 0},
        "data": {"stage": "tts", **data},
    }
    return record


def _stt_start(seq: int, ref: str, *, turn_id: str = "t1", wall_ms: float = 0.0, **data) -> dict:
    record: dict = {
        "sequence": seq,
        "name": "stage_start",
        "turn_id": turn_id,
        "input_ref": ref,
        "timing": {"wall_ns": int(wall_ms * 1_000_000)},
        "data": {"stage": "stt", **data},
    }
    return record


def _flat(level: int, n: int) -> np.ndarray:
    return np.full(n, level, np.int16)


@pytest.mark.parametrize(
    ("samples", "run"),
    [
        ([], 0),
        ([0, 100, -200, 300], 0),
        ([0, 32767, 32767, 0, -32768, -32767, -32760, 0], 3),
        ([32767, -32768], 2),
    ],
)
def test_longest_clipped_run_counts_both_sides_of_zero(samples: list[int], run: int) -> None:
    assert longest_clipped_run(np.array(samples, np.int16)) == run


def test_rms_is_zero_for_silence() -> None:
    assert rms(_flat(0, 0)) == 0.0
    assert rms(_flat(0, 3)) == 0.0
    assert rms(np.array([1000, -1000, 1000], np.int16)) == 1000.0


# ── what a record has ────────────────────────────────────────────


@pytest.mark.parametrize(
    "record",
    [
        _tts_frame(1, "bot", sample_width=1, encoding="mulaw"),
        _tts_frame(1, "bot", encoding="mulaw"),
        _tts_frame(1, "missing"),
        _tts_frame(1, "../bot"),
        _tts_frame(1, "x" * 129),
        {**_tts_frame(1, "bot"), "name": "tts_audio"},
        {**_stt_start(1, "bot"), "data": {"stage": "vad"}},
        {**_stt_start(1, "bot"), "data": None},
    ],
)
def test_a_record_without_readable_audio_has_no_samples(record: dict[str, Any]) -> None:
    def read(ref: str) -> bytes | None:
        assert ref in ("bot", "missing")
        return {"bot": _clipped_blob()}.get(ref)

    assert len(RecordedAudio(read).samples(record)) == 0


def test_only_the_start_and_the_end_of_long_audio_are_read() -> None:
    quiet, loud = _pcm16([0] * (2 * AUDIO_ANALYSIS_BYTE_CAP)), _pcm16([32767] * 10)
    for odd_byte in (b"", b"\x00"):  # the end stays on whole samples
        audio = RecordedAudio({"bot": loud + quiet + loud + odd_byte}.get)
        samples = audio.samples(_tts_frame(1, "bot"))
        assert len(samples) == AUDIO_ANALYSIS_BYTE_CAP
        assert samples[:10].tolist() == samples[-10:].tolist() == [32767] * 10


# ── finders ──────────────────────────────────────────────────────


def test_find_clipping_names_the_side_and_the_record() -> None:
    audio = RecordedAudio({"clipped": _clipped_blob(), "loud": _loud_blob()}.get)
    records = [
        _tts_frame(1, "clipped", turn_id="t1"),
        _tts_frame(2, "loud", turn_id="t1"),
        _stt_start(3, "clipped", turn_id="t2"),
    ]
    assert find_clipping(records, audio, clip_consecutive=16) == [
        ("bot", "t1", 1),
        ("caller", "t2", 3),
    ]


def test_a_caller_is_silent_only_when_the_whole_turn_is() -> None:
    audio = RecordedAudio({"quiet": _silent_blob(), "loud": _loud_blob()}.get)
    records = [
        _stt_start(1, "quiet", turn_id="silent"),
        _stt_start(2, "loud", turn_id="audible"),
        _stt_start(3, "quiet", turn_id="mixed"),
        _stt_start(4, "loud", turn_id="mixed"),
        _tts_frame(5, "quiet", turn_id="bot"),
    ]
    assert find_silent_callers(records, audio, silence_rms=200.0) == {"silent": 0.0}


def test_find_dead_air_flags_large_gap_only() -> None:
    records = [
        _tts_frame(1, "ref", turn_id="gap"),
    ]
    records[0]["timing"]["wall_ns"] = 0
    records.append(_tts_frame(2, "ref", turn_id="gap"))
    records[1]["timing"]["wall_ns"] = 4_000 * 1_000_000  # 4s gap
    flagged = find_dead_air(records, dead_air_ms=3_000.0)
    assert set(flagged) == {"gap"}
    assert flagged["gap"] == 4_000.0


def test_find_dead_air_ignores_small_gap() -> None:
    records = [
        _tts_frame(1, "ref", turn_id="ok"),
        _tts_frame(2, "ref", turn_id="ok"),
    ]
    records[0]["timing"]["wall_ns"] = 0
    records[1]["timing"]["wall_ns"] = 1_000 * 1_000_000  # 1s gap
    flagged = find_dead_air(records, dead_air_ms=3_000.0)
    assert flagged == {}


def test_find_dead_air_counts_reply_audio_for_as_long_as_it_plays() -> None:
    """TTS hands over eight seconds of speech in an instant; that is not a gap."""

    def _audio(wall_ms: int, duration_ms: float) -> dict[str, Any]:
        return {
            "name": "tts_audio",
            "turn_id": "t1",
            "timing": {"wall_ns": wall_ms * 1_000_000},
            "data": {"duration_ms": duration_ms},
        }

    reply = [_audio(0, 4_000.0), _audio(100, 4_000.0)]
    assert find_dead_air([*reply, _audio(8_500, 20.0)], dead_air_ms=3_000.0) == {}
    assert find_dead_air([*reply, _audio(12_000, 20.0)], dead_air_ms=3_000.0) == {"t1": 4_000.0}


# ── build_issues integration ─────────────────────────────────────


def test_build_issues_no_resolver_skips_audio_cards() -> None:
    records = [_tts_frame(1, "bot")]
    report = build_issues(records)  # no artifact_resolver
    codes = {issue["code"] for issue in report["issues"]}
    assert not (codes & {"clipping_bot", "clipping_caller", "near_silent_capture", "dead_air"})
    assert report["total"] == 0


def test_build_issues_clipping_bot_card() -> None:
    blobs = {"bot": _clipped_blob()}
    records = [_tts_frame(1, "bot")]
    report = build_issues(records, artifact_resolver=blobs.get)
    cards = [i for i in report["issues"] if i["code"] == "clipping_bot"]
    assert len(cards) == 1
    assert cards[0]["severity"] == "warning"
    assert cards[0]["stage"] == "tts"
    assert report["summary"]["warning"] >= 1


def test_build_issues_near_silent_capture_card() -> None:
    blobs = {"q": _silent_blob()}
    records = [_stt_start(1, "q", turn_id="quiet")]
    report = build_issues(records, artifact_resolver=blobs.get)
    cards = [i for i in report["issues"] if i["code"] == "near_silent_capture"]
    assert len(cards) == 1
    assert cards[0]["turn_id"] == "quiet"
    assert cards[0]["stage"] == "stt"


def test_build_issues_dead_air_card_for_four_second_gap() -> None:
    records = [
        _tts_frame(1, "a", turn_id="gap"),
        _tts_frame(2, "b", turn_id="gap"),
    ]
    records[0]["timing"]["wall_ns"] = 0
    records[1]["timing"]["wall_ns"] = 4_000 * 1_000_000
    # No clipping/silence blobs -> resolver returns None, only dead air fires.
    report = build_issues(records, artifact_resolver=lambda _ref: None)
    cards = [i for i in report["issues"] if i["code"] == "dead_air"]
    assert len(cards) == 1
    assert cards[0]["severity"] == "info"
    assert report["summary"]["info"] >= 1


def test_build_issues_one_second_gap_is_not_dead_air() -> None:
    records = [
        _tts_frame(1, "a", turn_id="ok"),
        _tts_frame(2, "b", turn_id="ok"),
    ]
    records[0]["timing"]["wall_ns"] = 0
    records[1]["timing"]["wall_ns"] = 1_000 * 1_000_000
    report = build_issues(records, artifact_resolver=lambda _ref: None)
    assert [i for i in report["issues"] if i["code"] == "dead_air"] == []


def test_build_issues_caches_audio_artifacts_across_collectors() -> None:
    blob = _silent_blob()
    calls: list[str] = []

    def resolver(ref: str) -> bytes | None:
        calls.append(ref)
        return blob

    records = [
        _stt_start(1, "shared", turn_id="quiet"),
        _stt_start(2, "shared", turn_id="quiet"),
    ]
    report = build_issues(records, artifact_resolver=resolver)
    assert [issue for issue in report["issues"] if issue["code"] == "near_silent_capture"]
    assert calls == ["shared"]


def test_build_issues_bot_clipping_refs_do_not_starve_silence_budget() -> None:
    """The number of artifacts to read is limited for each side, so a long reply cannot hide a
    silent caller.
    """

    def resolver(ref: str) -> bytes | None:
        if ref == "quiet":
            return _silent_blob()
        return _pcm16([0, 0])  # tiny bot blob: counts toward budget, no clipping

    # Enough distinct bot-output refs to fill a single shared budget, followed
    # by one quiet caller turn that must still be flagged.
    records: list[dict] = [
        _tts_frame(seq, f"tts{seq}", turn_id=f"t{seq}") for seq in range(_MAX_ARTIFACTS_PER_SIDE)
    ]
    records.append(_stt_start(_MAX_ARTIFACTS_PER_SIDE, "quiet", turn_id="quiet"))

    report = build_issues(records, artifact_resolver=resolver)
    flagged = [i["turn_id"] for i in report["issues"] if i["code"] == "near_silent_capture"]
    assert flagged == ["quiet"]
