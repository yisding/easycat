"""Transcript projection from journal records (``bundles/turn_timeline``)."""

from __future__ import annotations

import pytest

from easycat.bundles.turn_timeline import _delta_ms, extract_turn_transcripts, record_mono_ns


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


# ── Milestone deltas (gh 1106) ────────────────────────────────────


def test_delta_ms_measures_a_forward_span():
    assert _delta_ms(0, 100_000_000) == 100.0
    assert _delta_ms(5, 5) == 0.0


def test_delta_ms_reports_a_backward_wall_step_as_unmeasurable():
    """A negative delta is ``None``, not a negative latency (gh 1106).

    A backward wall-clock step between two records of the same turn (an NTP
    correction, a suspend/resume) used to produce a negative milestone, which
    ``LatencyPercentileStats.from_values`` rejects with a ``ValueError`` — and
    ``@cli_command`` only maps ``EasyCatError``, so one bad turn aborted the
    whole ``easycat latency`` summary with a raw traceback.
    """
    assert _delta_ms(100_000_000, 0) is None
    assert _delta_ms(2, 1) is None


def test_delta_ms_passes_through_missing_endpoints():
    assert _delta_ms(None, 5) is None
    assert _delta_ms(5, None) is None


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        ({"timing": {"mono_ns": 7}}, 7),
        ({"mono_ns": 9}, 9),
        ({"timing": {"mono_ns": 7}, "mono_ns": 9}, 7),
        ({"timing": {"mono_ns": True}, "mono_ns": 9}, 9),
        ({"mono_ns": True}, None),
        ({"mono_ns": "5"}, None),
        ({"timing": "bad"}, None),
        ({}, None),
    ],
)
def test_record_mono_ns_reads_bundle_and_crash_journal_records(record, expected):
    assert record_mono_ns(record) == expected
