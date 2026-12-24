"""Chapter 11: Kill a process in the middle of a call and see what is left.

A second Python process writes a journal the way a session with ``debug="full"``
does. This one kills it without warning, then opens what it left on disk.

Dependencies:
    uv sync --group dev

Run:
    uv run python docs/using-easycat/11-production-ops/crash.py
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from easycat.journal import (
    JournalRecordKind,
    ReadonlySqliteJournal,
    SqliteJournal,
    sweep_crashed_journals,
)

SESSION_ID = "call-1"
RECORD_NAME = "something_happened"
RECORD_EVERY_S = 0.01
KILL_AFTER = 157  # records


def take_a_call(data_dir: Path) -> None:
    """Runs in the second process. It writes records until somebody kills it."""
    journal = SqliteJournal(SESSION_ID, data_dir=data_dir)
    number = 0
    while True:
        number += 1
        journal.append(
            kind=JournalRecordKind.EVENT,
            name=RECORD_NAME,
            session_id=SESSION_ID,
            data={"number": number},
        )
        print(number, flush=True)
        time.sleep(RECORD_EVERY_S)


def main() -> None:
    with TemporaryDirectory(prefix="easycat-crash-") as folder:
        data_dir = Path(folder)
        written = 0
        with subprocess.Popen(
            [sys.executable, __file__, "take-a-call", folder],
            stdout=subprocess.PIPE,
            text=True,
        ) as call:
            for line in call.stdout:
                written = int(line)
                if written == KILL_AFTER:
                    call.kill()
                    break

        # EasyCat does this by itself when the next debug="full" session starts.
        rescued = sweep_crashed_journals(data_dir)
        dump = data_dir / "crash-dumps" / f"{SESSION_ID}.sqlite"
        numbers = [
            record.data["number"]
            for record in ReadonlySqliteJournal(dump).read()
            if record.name == RECORD_NAME
        ]
        assert numbers == list(range(1, len(numbers) + 1)), "a record is missing in the middle"

        print(f"records written before the kill  {written}")
        print(f"records on disk afterwards       {len(numbers)}")
        lost_ms = max(0, written - len(numbers)) * RECORD_EVERY_S * 1000
        print(f"lost from the end                about {lost_ms:.0f} ms")
        print(f"crashed calls set aside          {rescued}, in {dump.relative_to(data_dir)}")


if __name__ == "__main__":
    if sys.argv[1:2] == ["take-a-call"]:
        take_a_call(Path(sys.argv[2]))
    else:
        main()
