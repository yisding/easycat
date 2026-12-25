#!/usr/bin/env python3
"""Measure how long the journal takes to write a record, in memory and in SQLite.

EasyCat writes a record for everything that happens in a call, so a slow write delays
the call itself. A partial transcript is the most frequent record.

Run:
  uv run python perf/bench_journal.py
"""

from __future__ import annotations

import argparse
import json
import tempfile
import time
from pathlib import Path
from typing import Any

from easycat.bundles.percentiles import LatencyPercentileStats
from easycat.journal import InMemoryRingBuffer, SqliteJournal
from easycat.journal.records import JournalRecordKind


def _append_us(journal: InMemoryRingBuffer | SqliteJournal, records: int) -> dict[str, Any]:
    """Return the percentiles of one append, in microseconds."""
    samples = []
    for number in range(records):
        started = time.perf_counter_ns()
        journal.append(
            kind=JournalRecordKind.EVENT,
            name="stt_partial",
            session_id="benchmark",
            data={"text": f"partial transcript word {number}", "is_final": False},
        )
        samples.append((time.perf_counter_ns() - started) / 1_000)
    return LatencyPercentileStats.from_values(samples).to_dict()


def run(*, records: int) -> dict[str, Any]:
    """Measure both journals."""
    results = {"in_memory_append_us": _append_us(InMemoryRingBuffer(capacity=100_000), records)}
    with tempfile.TemporaryDirectory() as folder:
        journal = SqliteJournal("benchmark", data_dir=folder)
        try:
            results["sqlite_append_us"] = _append_us(journal, records)
        finally:
            journal.close()
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--records", type=int, default=20_000)
    parser.add_argument("--output", type=Path, help="write the result here instead of printing it")
    args = parser.parse_args()
    if args.records < 1:
        parser.error("--records must be positive")

    result = json.dumps(run(records=args.records), indent=2)
    if args.output is None:
        print(result)
    else:
        args.output.write_text(result + "\n")


if __name__ == "__main__":
    main()
