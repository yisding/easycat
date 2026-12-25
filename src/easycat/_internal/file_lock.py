"""One process at a time: an advisory lock on a small file."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast


@contextmanager
def locked_file(path: Path, *, blocking: bool = True) -> Iterator[bool]:
    """Hold the lock at *path* for the block, and yield whether this process has it.

    With ``blocking=False`` that is ``False`` when the lock cannot be taken right away. The
    file stays afterwards: deleting it would race with a process that opens it just then.
    """
    fd: int | None = None
    try:
        fd = _open_and_lock(path, blocking=blocking)
    except OSError:
        if blocking:
            raise
    try:
        yield fd is not None
    finally:
        if fd is not None:
            _unlock_and_close(fd)


def _open_and_lock(path: Path, *, blocking: bool) -> int:
    # Without O_NONBLOCK, a named pipe at this path would block the open.
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"Lock is not a regular file: {path}")
        _lock(fd, blocking=blocking)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _unlock_and_close(fd: int) -> None:
    try:
        _unlock(fd)
    except OSError:
        pass  # Closing the file unlocks it too.
    finally:
        os.close(fd)


if os.name == "nt":
    import msvcrt

    _msvcrt = cast(Any, msvcrt)

    def _lock(fd: int, *, blocking: bool) -> None:
        # Windows locks a range of bytes, so the file needs one.
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
        os.lseek(fd, 0, os.SEEK_SET)
        _msvcrt.locking(fd, _msvcrt.LK_LOCK if blocking else _msvcrt.LK_NBLCK, 1)

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _lock(fd: int, *, blocking: bool) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)
