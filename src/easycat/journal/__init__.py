"""Writing down what happens in a conversation, while it happens.

A journal is an ordered list of records: every provider call, every turn, every
error. ``memory`` keeps it in a ring buffer and ``sqlite`` keeps it on disk.
``artifacts`` stores the audio next to it, ``sanitize`` keeps secrets out of it,
and ``retention`` and ``crash_sweep`` tidy up what older sessions left behind.
docs/observability.md says what survives a crash.
"""

from easycat.journal.artifacts import (
    ArtifactStore,
    FilesystemArtifactStore,
    InMemoryArtifactStore,
)
from easycat.journal.base import ExecutionJournal, JournalView
from easycat.journal.crash_sweep import sweep_crashed_journals
from easycat.journal.memory import InMemoryRingBuffer
from easycat.journal.records import (
    ErrorInfo,
    JournalRecord,
    JournalRecordKind,
    TimingInfo,
)
from easycat.journal.retention import run_retention
from easycat.journal.sqlite import SqliteJournal
from easycat.journal.views import FrozenJournalSnapshot, ReadonlySqliteJournal

__all__ = [
    "ArtifactStore",
    "ErrorInfo",
    "ExecutionJournal",
    "FilesystemArtifactStore",
    "FrozenJournalSnapshot",
    "InMemoryArtifactStore",
    "InMemoryRingBuffer",
    "JournalRecord",
    "JournalRecordKind",
    "JournalView",
    "ReadonlySqliteJournal",
    "SqliteJournal",
    "TimingInfo",
    "run_retention",
    "sweep_crashed_journals",
]
