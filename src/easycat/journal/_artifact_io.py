"""Descriptor-level file primitives for the filesystem artifact store.

Link checks and the no-symlink directory walk are shared with every other
sensitive runtime file and live in :mod:`easycat._internal.private_files`.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable
from pathlib import Path

from easycat._internal.private_files import write_all_fd


def _artifact_open_flags(access: int) -> int:
    """Return binary, no-follow, non-blocking open flags for *access*."""
    return (
        access
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )


_FILE_OPEN_FLAGS = _artifact_open_flags(os.O_RDONLY)
_FILE_WRITE_FLAGS = _artifact_open_flags(os.O_WRONLY)
# One reusable descriptor serves both accounting reads and rewrites.
_ACCOUNTING_OPEN_FLAGS = _artifact_open_flags(os.O_RDWR)
_FILE_CREATE_FLAGS = (
    os.O_WRONLY
    | os.O_CREAT
    | os.O_EXCL
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_BINARY", 0)
)
_DIR_FD_FUNCTIONS: set[Callable[..., object]] = getattr(os, "supports_dir_fd", set())
_FD_FUNCTIONS: set[Callable[..., object]] = getattr(os, "supports_fd", set())
_NOFOLLOW_FUNCTIONS: set[Callable[..., object]] = getattr(os, "supports_follow_symlinks", set())
_SUPPORTS_DESCRIPTOR_ARTIFACT_IO = (
    hasattr(os, "fchmod")
    and all(
        function in _DIR_FD_FUNCTIONS
        for function in (os.open, os.mkdir, os.rename, os.stat, os.unlink)
    )
    and os.scandir in _FD_FUNCTIONS
    and os.stat in _NOFOLLOW_FUNCTIONS
)

_DescriptorIdentity = tuple[int, int, int, int]


def _descriptor_identity(fd: int) -> _DescriptorIdentity:
    metadata = os.fstat(fd)
    return (fd, metadata.st_dev, metadata.st_ino, stat.S_IFMT(metadata.st_mode))


def _descriptor_matches(identity: _DescriptorIdentity) -> bool:
    try:
        return _descriptor_identity(identity[0]) == identity
    except OSError:
        return False


def _open_regular_at(directory_fd: int, name: str) -> int:
    fd = os.open(name, _FILE_OPEN_FLAGS, dir_fd=directory_fd)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(f"Refusing non-regular artifact path: {name}")
    return fd


def _read_all_fd(fd: int) -> bytes:
    chunks: list[bytes] = []
    while chunk := os.read(fd, 1024 * 1024):
        chunks.append(chunk)
    return b"".join(chunks)


def _create_exclusive_file(
    path: str | Path,
    payload: bytes,
    *,
    dir_fd: int | None = None,
) -> None:
    fd = os.open(path, _FILE_CREATE_FLAGS, 0o600, dir_fd=dir_fd)
    try:
        write_all_fd(fd, payload)
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    if not hasattr(os, "fchmod"):
        os.chmod(path, 0o600)


def _rewrite_file_fd(fd: int, payload: bytes) -> None:
    metadata = os.fstat(fd)
    if not stat.S_ISREG(metadata.st_mode):
        raise OSError("Refusing non-regular artifact accounting path")
    if metadata.st_nlink != 1:
        raise OSError("Refusing hard-linked artifact accounting path")
    os.lseek(fd, 0, os.SEEK_SET)
    write_all_fd(fd, payload)
    if metadata.st_size != len(payload):
        os.ftruncate(fd, len(payload))
    if hasattr(os, "fchmod") and metadata.st_mode & 0o777 != 0o600:
        os.fchmod(fd, 0o600)
