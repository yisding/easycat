"""One owner at a time for a journal file or an artifact directory, across processes."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from easycat._internal.file_lock import locked_file

_LOCK_BUCKET_COUNT = 256


def _lock_path(target: Path, namespace: Literal["journal", "artifact"]) -> Path:
    """Return the lock file of *target*, which is in the same directory.

    Lock files are never deleted, so many targets share one of 256 files. Two spellings of
    one path must give the same file: Windows ignores case, and spaces and periods at the end
    of a name. The same rule everywhere makes some different files share a lock, which is safe.
    """
    # The target itself is not resolved. When it is a link, the lock must not end up elsewhere.
    parent = os.path.realpath(target.absolute().parent)
    normalized = os.path.normcase(os.path.join(parent, target.name.rstrip(" ."))).casefold()
    digest = hashlib.sha256(os.fsencode(normalized)).digest()
    bucket = int.from_bytes(digest[:2], "big") % _LOCK_BUCKET_COUNT
    return Path(parent) / f".easycat-{namespace}-{bucket:03d}.lock"


@contextmanager
def journal_file_claim(db_path: Path, *, blocking: bool) -> Iterator[bool]:
    """Claim a journal file for the block, and yield whether this process has it.

    A new session holds the claim until its ``live_pid`` marker is committed. The sweeps for
    crashed and old journals take it before their last look at that marker, so they cannot
    remove a journal that a session has just opened.
    """
    with locked_file(_lock_path(db_path, "journal"), blocking=blocking) as claimed:
        yield claimed


@contextmanager
def artifact_directory_claim(directory: Path) -> Iterator[None]:
    """Claim the artifact directory of a session for the block. This waits for the claim."""
    with locked_file(_lock_path(directory, "artifact")):
        yield
