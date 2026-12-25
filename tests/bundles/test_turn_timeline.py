"""Transcript projection from journal records (``bundles/turn_timeline``)."""

from __future__ import annotations

import pytest

from easycat.bundles.turn_timeline import (
    _delta_ms,
    extract_turn_transcripts,
    record_mono_ns,
    summarise_turns,
)


def test_a_summary_counts_what_a_turn_recorded():
    def record(sequence, name, ms, turn_id="t1", **data):
        timing = {"wall_ns": ms * 1_000_000}
        return {"sequence": sequence, "name": name, "turn_id": turn_id, "timing": timing} | (
            {"data": data} if data else {}
        )

    records = [
        record(1, "stage_start", 1, stage="stt", audio_bytes=64),
        record(2, "tts_frame", 5, stage="tts", audio_bytes=320),
        record(3, "tts_frame", 9, stage="tts", audio_bytes=640),
        {**record(4, "interruption", 9), "error": {"type": "Boom"}},
        # A bundle can hold anything where a turn id or the data belongs.
        record(5, "tts_frame", 9, turn_id=["bad"]),
        {**record(6, "tts_frame", 7), "data": "bad"},
    ]

    assert summarise_turns(records) == [
        {
            "turn_id": "t1",
            "first_sequence": 1,
            "last_sequence": 6,
            "first_wall_ns": 1_000_000,
            "last_wall_ns": 9_000_000,
            "wall_ms": 8.0,
            "stage_counts": {"stt": 1, "tts": 2},
            "stt_audio_bytes": 64,
            "tts_audio_bytes": 960,
            "interruption_count": 1,
            "error_count": 1,
        }
    ]


def test_a_transcript_has_both_sides_and_the_records_they_come_from():
    records = [
        {"sequence": 1, "name": "stt_final", "turn_id": "t1", "data": {"text": "hello"}},
        {
            "sequence": 2,
            "name": "stage_complete",
            "turn_id": "t1",
            "data": {"stage": "agent", "response": "hi there"},
        },
        {"sequence": 3, "name": "stt_final", "turn_id": {"id": "bad"}, "data": {"text": "x"}},
    ]
    assert extract_turn_transcripts(records) == [
        {"turn_id": "t1", "user": "hello", "agent": "hi there", "user_seq": 1, "agent_seq": 2}
    ]


def _delta_record(seq: int, data: dict) -> dict:
    return {"sequence": seq, "name": "agent_delta", "turn_id": "t1", "data": data}


def test_transcript_fallback_reconstructs_indexed_text_replacements():
    """Interrupted indexed-stream turns rebuild agent text with part semantics.

    Mirrors ``AgentTextStream``: ``TEXT_REPLACE`` overwrites its part, an
    indexed ``TEXT_DELTA`` appends to it, and parts join in index order.
    """
    records = [
        _delta_record(1, {"type": "TEXT_REPLACE", "text": "stale", "part_index": 0}),
        _delta_record(2, {"type": "TEXT_REPLACE", "text": "Hello", "part_index": 0}),
        _delta_record(3, {"type": "TEXT_DELTA", "text": " world", "part_index": 0}),
        _delta_record(4, {"type": "TEXT_REPLACE", "text": "!", "part_index": 1}),
    ]

    [entry] = extract_turn_transcripts(records)

    assert entry["agent"] == "Hello world!"
    assert entry["agent_seq"] == 1


def test_transcript_fallback_keeps_flat_deltas_as_appends():
    records = [
        _delta_record(1, {"type": "TEXT_DELTA", "text": "hello"}),
        _delta_record(2, {"type": "TEXT_DELTA", "text": " back"}),
    ]

    [entry] = extract_turn_transcripts(records)

    assert entry["agent"] == "hello back"
    assert entry["agent_seq"] == 1


def test_a_typed_turn_shows_what_the_agent_was_asked():
    asked = {
        "sequence": 1,
        "name": "stage_start",
        "turn_id": "t1",
        "data": {"stage": "agent", "input": "Hello?"},
    }
    heard = {"sequence": 2, "name": "stt_final", "turn_id": "t1", "data": {"text": "Hello"}}

    [typed] = extract_turn_transcripts([asked])
    [spoken] = extract_turn_transcripts([asked, heard])

    assert (typed["user"], typed["user_seq"]) == ("Hello?", 1)
    assert (spoken["user"], spoken["user_seq"]) == ("Hello", 2)


# ── Milestone deltas ──────────────────────────────────────────────


def test_delta_ms_measures_a_forward_span():
    assert _delta_ms(0, 100_000_000) == 100.0
    assert _delta_ms(5, 5) == 0.0


def test_delta_ms_reports_a_backward_wall_step_as_unmeasurable():
    assert _delta_ms(100_000_000, 0) is None
    assert _delta_ms(2, 1) is None


def test_delta_ms_passes_through_missing_endpoints():
    assert _delta_ms(None, 5) is None
    assert _delta_ms(5, None) is None


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        ({"timing": {"mono_ns": 7}}, 7),
        ({"timing": {"mono_ns": True}}, None),
        ({"timing": {"mono_ns": "5"}}, None),
        ({"timing": "bad"}, None),
        ({}, None),
    ],
)
def test_record_mono_ns_reads_nothing_else_than_a_number(record, expected):
    assert record_mono_ns(record) == expected
