"""Chapter 11 — read the records of a debug bundle, one line per record.

    uv run python docs/teaching/11-journal/investigate.py BUNDLE
    uv run python docs/teaching/11-journal/investigate.py BUNDLE --turn ch11-bug03-turn-2
    uv run python docs/teaching/11-journal/investigate.py BUNDLE --name stt_final
    uv run python docs/teaching/11-journal/investigate.py BUNDLE --name 'ws_*'
    uv run python docs/teaching/11-journal/investigate.py BUNDLE --sequence 9

Filters combine. ``--turn`` drops every record that has no turn id. Add
``--include-session-context`` to keep those. BUNDLE can be any file that
``session.export_debug_bundle(...)`` wrote, not only this chapter's fixtures.

Dependencies:
    uv sync --group dev
"""

from __future__ import annotations

import argparse
import fnmatch
import sys
from pathlib import Path
from typing import Any

from easycat.debug.bundle import RunBundle
from easycat.debug.testing import load_bundle

# Some records carry many fields. Show the one that tells the story, or all with --raw.
HEADLINE_FIELDS = {"tts_payload_prepared": "prepared_text", "tts_audio": "duration_ms"}


def _headline(name: str, data: dict[str, Any]) -> dict[str, Any]:
    if name in HEADLINE_FIELDS:
        field = HEADLINE_FIELDS[name]
        return {field: data.get(field)}
    if name == "provider_versions":
        return {role: info.get("provider") for role, info in data.items()}
    return data


def _record_matches(
    record: dict[str, Any],
    *,
    stage: str | None = None,
    turn: str | None = None,
    sequence: int | None = None,
    name: str | None = None,
    session_context_ids: frozenset[str] = frozenset(),
) -> bool:
    data = record.get("data") or {}
    turn_matches = (
        turn is None
        or record.get("turn_id") == turn
        or (record.get("turn_id") is None and record.get("session_id") in session_context_ids)
    )
    return (
        (stage is None or data.get("stage") == stage or data.get("observed_stage") == stage)
        and turn_matches
        and (sequence is None or record.get("sequence") == sequence)
        and (name is None or fnmatch.fnmatchcase(str(record.get("name")), name))
    )


def _session_ids(records: list[dict[str, Any]]) -> frozenset[str]:
    """Return only concrete session IDs that are safe to use as join keys."""
    return frozenset(
        session_id
        for record in records
        if isinstance((session_id := record.get("session_id")), str) and session_id
    )


def query_records(
    bundle: RunBundle,
    *,
    stage: str | None = None,
    turn: str | None = None,
    sequence: int | None = None,
    name: str | None = None,
    include_session_context: bool = False,
) -> list[dict[str, Any]]:
    """Query a ``RunBundle`` through its public read-only helpers.

    Start with the most selective public operation, then apply any
    remaining filters. The opt-in session-context join scans the bundle
    because public turn filtering intentionally excludes unscoped records.
    ``RunBundle`` records are dictionaries; a live ``JournalView`` offers
    the same three helper names but returns typed ``JournalRecord`` objects.
    """
    turn_records = bundle.filter_by_turn(turn) if turn is not None else []
    session_context_ids = _session_ids(turn_records) if include_session_context else frozenset()
    if sequence is not None:
        record = bundle.lookup_by_sequence(sequence)
        records = [] if record is None else [record]
    elif turn is not None:
        records = (
            [
                record
                for record in bundle.records()
                if record.get("turn_id") == turn
                or (
                    record.get("turn_id") is None
                    and record.get("session_id") in session_context_ids
                )
            ]
            if include_session_context
            else turn_records
        )
    elif stage is not None:
        records = bundle.filter_by_stage(stage)
    else:
        records = list(bundle.records())

    return [
        record
        for record in records
        if _record_matches(
            record,
            stage=stage,
            turn=turn,
            sequence=sequence,
            name=name,
            session_context_ids=session_context_ids,
        )
    ]


def query_diagnostics(
    records: list[dict[str, Any]],
    *,
    stage: str | None = None,
    turn: str | None = None,
    sequence: int | None = None,
    name: str | None = None,
    include_session_context: bool = False,
) -> dict[str, Any]:
    """Describe filter coverage without changing the query result."""
    turn_records = (
        [record for record in records if record.get("turn_id") == turn] if turn is not None else []
    )
    session_context_ids = _session_ids(turn_records) if include_session_context else frozenset()
    filters = {
        key: value
        for key, value in {
            "stage": stage,
            "turn": turn,
            "sequence": sequence,
            "name": name,
        }.items()
        if value is not None
    }
    marginal_matches = {
        key: sum(
            _record_matches(
                record,
                **{key: value},
                session_context_ids=(session_context_ids if key == "turn" else frozenset()),
            )
            for record in records
        )
        for key, value in filters.items()
    }
    stages = sorted(
        {
            stage_name
            for record in records
            for stage_name in (
                (record.get("data") or {}).get("stage"),
                (record.get("data") or {}).get("observed_stage"),
            )
            if stage_name
        }
    )
    sequences = [record.get("sequence") for record in records]
    numeric_sequences = [value for value in sequences if isinstance(value, int)]
    return {
        "filters": filters,
        "include_session_context": include_session_context,
        "marginal_matches": marginal_matches,
        "session_context_matches": sum(
            record.get("turn_id") is None and record.get("session_id") in session_context_ids
            for record in records
        ),
        "known_turns": sorted(
            {record.get("turn_id") for record in records if record.get("turn_id")}
        ),
        "known_stages": stages,
        "known_names": sorted({record.get("name") for record in records if record.get("name")}),
        "sequence_range": (
            [min(numeric_sequences), max(numeric_sequences)] if numeric_sequences else None
        ),
        "total_records": len(records),
    }


def positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def _wall_ns(record: dict[str, Any]) -> int:
    return (record.get("timing") or {}).get("wall_ns") or 0


def print_query_result(
    records: list[dict[str, Any]],
    diagnostics: dict[str, Any],
    *,
    limit: int,
    zero_ns: int = 0,
    raw: bool = False,
) -> None:
    """Render matches plus enough coverage to interpret an empty result."""
    active = diagnostics["filters"]
    filter_text = ", ".join(f"{key}={value!r}" for key, value in active.items()) or "none"
    print(f"  filters: {filter_text}")
    print(f"  matched: {len(records)} of {diagnostics['total_records']} records")
    if diagnostics["include_session_context"]:
        included_context = sum(record.get("turn_id") is None for record in records)
        print(f"  session context: {included_context} records without a turn id, same session")

    for record in records[:limit]:
        data = record.get("data") or {}
        name = record.get("name")
        if not raw:
            data = _headline(str(name), data)
        ms = (_wall_ns(record) - zero_ns) / 1e6
        turn = record.get("turn_id") or "-"
        line = f"  #{record.get('sequence'):>3} {ms:7.0f} ms  {turn:18} {name:30} {data or ''}"
        print(line.rstrip())
    if len(records) > limit:
        print(f"  ... (showing {limit} of {len(records)} matches)")
    if records:
        return

    print("  (no records matched)")
    for key, count in diagnostics["marginal_matches"].items():
        print(f"  marginal {key}: {count} matches")
    for key, inventory_key in (
        ("turn", "known_turns"),
        ("stage", "known_stages"),
        ("name", "known_names"),
    ):
        if key in active:
            print(f"  known {key}s: {diagnostics[inventory_key]}")
    if "sequence" in active:
        print(f"  sequence range: {diagnostics['sequence_range']}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("bundle", type=Path)
    ap.add_argument("--stage", help="Filter to records where data.stage == STAGE.")
    ap.add_argument("--turn", help="Filter to records with turn_id == TURN.")
    ap.add_argument("--sequence", type=int, help="Look up one exact journal sequence.")
    ap.add_argument("--name", help="Filter by record name. Wildcards work: 'ws_*'.")
    ap.add_argument(
        "--include-session-context",
        action="store_true",
        help="With --turn, also include turn-less records from that turn's session.",
    )
    ap.add_argument("--limit", type=positive_int, default=80)
    ap.add_argument("--raw", action="store_true", help="Print every field of every record.")
    ap.add_argument(
        "--require-match",
        action="store_true",
        help="Exit non-zero when the composed query matches no records.",
    )
    args = ap.parse_args()
    if args.include_session_context and args.turn is None:
        ap.error("--include-session-context requires --turn")

    if not args.bundle.exists():
        sys.exit(
            f"{args.bundle} does not exist. Run generate_bundles.py to (re)build the fixtures."
        )

    bundle = load_bundle(args.bundle)
    print(f"=== {args.bundle.name} ===")
    all_records = list(bundle.records())

    records = query_records(
        bundle,
        stage=args.stage,
        turn=args.turn,
        sequence=args.sequence,
        name=args.name,
        include_session_context=args.include_session_context,
    )
    diagnostics = query_diagnostics(
        all_records,
        stage=args.stage,
        turn=args.turn,
        sequence=args.sequence,
        name=args.name,
        include_session_context=args.include_session_context,
    )
    zero_ns = _wall_ns(all_records[0]) if all_records else 0
    print_query_result(records, diagnostics, limit=args.limit, zero_ns=zero_ns, raw=args.raw)
    if not records and args.require_match:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
