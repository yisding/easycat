"""Reading and writing the files of the artifact store, without following a link.

Where the system allows it, a path is opened one folder at a time, so a folder that somebody
swaps for a link is never entered. Windows cannot do that. There every part of the path is
checked first, and the data folder itself has to be trusted.
"""

from __future__ import annotations

import os
import stat
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from easycat._internal.private_files import (
    PRIVATE_DIR_MODE,
    PRIVATE_FILE_MODE,
    metadata_is_link_or_reparse,
    mkdir_private,
    open_directory_chain,
    path_has_link_or_reparse,
    write_all_fd,
)

_DIR_FD_FUNCTIONS: set[Callable[..., object]] = getattr(os, "supports_dir_fd", set())
_OPENS_BY_FOLDER = hasattr(os, "fchmod") and all(
    function in _DIR_FD_FUNCTIONS for function in (os.open, os.mkdir, os.rename, os.unlink)
)
_SAFE_OPEN = (
    getattr(os, "O_BINARY", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
)
# Without O_NONBLOCK, a named pipe at this path would block the open.
_READ_FLAGS = os.O_RDONLY | _SAFE_OPEN | getattr(os, "O_NONBLOCK", 0)
_CREATE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _SAFE_OPEN


@contextmanager
def _folder_of(path: Path, *, create: bool = False) -> Iterator[tuple[Path, int | None]]:
    """Yield the folder of *path* as the ``os`` functions take it: a prefix and a ``dir_fd``."""
    if _OPENS_BY_FOLDER:
        folder = open_directory_chain(path.parent, create=create)
        try:
            if create:
                os.fchmod(folder, PRIVATE_DIR_MODE)
            yield Path(), folder
        finally:
            os.close(folder)
        return
    if create:
        mkdir_private(path.parent)
    if path_has_link_or_reparse(path):
        raise OSError(f"Refusing a link in the artifact path: {path}")
    yield path.parent, None


def open_file(path: Path) -> int:
    """Open a regular file for reading, and raise ``OSError`` for anything else."""
    with _folder_of(path) as (prefix, folder):
        fd = os.open(prefix / path.name, _READ_FLAGS, dir_fd=folder)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(f"Not a regular file: {path}")
    return fd


def write_file(path: Path, payload: bytes) -> None:
    """Write a file for its owner only. Nobody sees a part of it."""
    with _folder_of(path, create=True) as (prefix, folder):
        temporary = prefix / f".{path.name}.{uuid.uuid4().hex}.tmp"
        fd = os.open(temporary, _CREATE_FLAGS, PRIVATE_FILE_MODE, dir_fd=folder)
        try:
            try:
                write_all_fd(fd, payload)
            finally:
                os.close(fd)
            os.replace(temporary, prefix / path.name, src_dir_fd=folder, dst_dir_fd=folder)
        except BaseException:
            os.unlink(temporary, dir_fd=folder)
            raise


def delete_file(path: Path) -> None:
    with _folder_of(path) as (prefix, folder):
        os.unlink(prefix / path.name, dir_fd=folder)


def bytes_below(folder: Path, suffix: str) -> int:
    """Add up the files below *folder* with this ending. 0 when there is no such folder."""
    if path_has_link_or_reparse(folder):
        raise OSError(f"Refusing a link in the artifact path: {folder}")
    total = 0
    pending = [folder] if folder.exists() else []
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                metadata = entry.stat(follow_symlinks=False)
                if metadata_is_link_or_reparse(metadata):
                    continue
                if stat.S_ISDIR(metadata.st_mode):
                    pending.append(Path(entry.path))
                elif stat.S_ISREG(metadata.st_mode) and entry.name.endswith(suffix):
                    total += metadata.st_size
    return total
