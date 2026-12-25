"""Compare two recordings of the same call, turn by turn, for ``easycat diff A B``.

Turn 0 of one is compared with turn 0 of the other, whatever their ids are. When one has
more turns, the rest is ``unmatched``.
"""

from __future__ import annotations

from typing import Any

from easycat.bundles.turn_timeline import (
    extract_turn_transcripts,
    turn_waterfall,
)

# A step got slower only when it lost more than 10% and more than 5 ms. Less is noise.
_REGRESSION_PCT = 10.0
_REGRESSION_ABS_MS = 5.0


def _milestone_delta(a: float | None, b: float | None) -> dict[str, Any]:
    """Compare one milestone. ``pct`` is ``None`` when there is nothing to divide by."""
    delta_ms: float | None = None
    pct: float | None = None
    regressed = False
    if a is not None and b is not None:
        delta_ms = b - a
        if a:
            pct = (delta_ms / a) * 100.0
        past_pct = pct is None or pct > _REGRESSION_PCT
        regressed = delta_ms > _REGRESSION_ABS_MS and past_pct
    return {"a": a, "b": b, "delta_ms": delta_ms, "pct": pct, "regressed": regressed}


def _transcript_cell(
    transcript_a: dict[str, Any] | None,
    transcript_b: dict[str, Any] | None,
) -> dict[str, Any]:
    """Compare what was said in one turn. A missing turn counts as a change."""
    user_a = (transcript_a or {}).get("user", "")
    user_b = (transcript_b or {}).get("user", "")
    agent_a = (transcript_a or {}).get("agent", "")
    agent_b = (transcript_b or {}).get("agent", "")
    changed = user_a != user_b or agent_a != agent_b
    return {
        "user_a": user_a,
        "user_b": user_b,
        "agent_a": agent_a,
        "agent_b": agent_b,
        "changed": changed,
    }


def diff_bundles(
    records_a: list[dict[str, Any]],
    records_b: list[dict[str, Any]],
) -> dict[str, Any]:
    """Return the milestones and transcripts of each pair of turns, and the worst slowdown."""
    waterfall_a = turn_waterfall(records_a)
    waterfall_b = turn_waterfall(records_b)
    transcripts_a = {t["turn_id"]: t for t in extract_turn_transcripts(records_a)}
    transcripts_b = {t["turn_id"]: t for t in extract_turn_transcripts(records_b)}

    turns: list[dict[str, Any]] = []
    worst: dict[str, Any] | None = None

    for index in range(max(len(waterfall_a), len(waterfall_b))):
        turn_a = waterfall_a[index] if index < len(waterfall_a) else None
        turn_b = waterfall_b[index] if index < len(waterfall_b) else None
        turn_id_a = turn_a["turn_id"] if turn_a else None
        turn_id_b = turn_b["turn_id"] if turn_b else None

        milestones_a = turn_a["milestones"] if turn_a else {}
        milestones_b = turn_b["milestones"] if turn_b else {}
        milestone_cells = {
            name: _milestone_delta(milestones_a.get(name), milestones_b.get(name))
            for name in milestones_a or milestones_b
        }

        transcript = _transcript_cell(
            transcripts_a.get(turn_id_a) if turn_id_a else None,
            transcripts_b.get(turn_id_b) if turn_id_b else None,
        )

        for name, cell in milestone_cells.items():
            if not cell["regressed"]:
                continue
            if worst is None or cell["delta_ms"] > worst["delta_ms"]:
                worst = {
                    "index": index,
                    "turn_id_a": turn_id_a,
                    "turn_id_b": turn_id_b,
                    "milestone": name,
                    "delta_ms": cell["delta_ms"],
                    "pct": cell["pct"],
                }

        turns.append(
            {
                "index": index,
                "turn_id_a": turn_id_a,
                "turn_id_b": turn_id_b,
                "unmatched": turn_a is None or turn_b is None,
                "milestones": milestone_cells,
                "transcript": transcript,
            }
        )

    return {
        "turns": turns,
        "summary": {"worst_regression": worst},
    }


__all__ = ["diff_bundles"]
