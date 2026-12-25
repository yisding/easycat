"""Lines from stdin arrive one by one, whatever the terminal or an earlier read did."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from collections.abc import Iterator
from typing import Any

import pytest

from easycat._internal.terminal_input import (
    SelectorLineReader,
    ThreadLineReader,
    create_line_reader,
)

unix_only = pytest.mark.skipif(sys.platform == "win32", reason="add_reader is a Unix path")


class _Stdin:
    """A pipe in place of stdin. It stays open, because its end would wake the reader."""

    def __init__(self) -> None:
        self.fd, self._write_fd = os.pipe()
        self.stream = os.fdopen(self.fd)

    def type(self, data: bytes) -> None:
        os.write(self._write_fd, data)

    def hang_up(self) -> None:
        if self._write_fd >= 0:
            os.close(self._write_fd)
            self._write_fd = -1


@pytest.fixture
def stdin() -> Iterator[_Stdin]:
    stdin = _Stdin()
    yield stdin
    stdin.hang_up()
    stdin.stream.close()


@contextlib.contextmanager
def _reading(stdin: _Stdin) -> Iterator[SelectorLineReader]:
    reader = create_line_reader(stdin.stream, asyncio.get_running_loop())
    assert isinstance(reader, SelectorLineReader)
    try:
        yield reader
    finally:
        reader.close()


async def _lines(reader: SelectorLineReader) -> list[str | None]:
    """The lines that are there without waiting. ``None`` stands for the end."""
    lines: list[str | None] = []
    with contextlib.suppress(TimeoutError):
        while not lines or lines[-1] is not None:
            lines.append(await asyncio.wait_for(reader.read_line(), timeout=0.1))
    return lines


@unix_only
async def test_two_quick_enters_are_two_lines(stdin: _Stdin) -> None:
    with _reading(stdin) as reader:
        stdin.type(b"\n\n")
        assert await _lines(reader) == ["", ""]


@unix_only
async def test_a_line_waits_for_its_end(stdin: _Stdin) -> None:
    with _reading(stdin) as reader:
        stdin.type(b"par")
        assert await _lines(reader) == []
        stdin.type(b"tial\n")
        assert await _lines(reader) == ["partial"]


@unix_only
async def test_the_end_of_stdin_ends_the_last_line(stdin: _Stdin) -> None:
    with _reading(stdin) as reader:
        stdin.type(b"tail")
        stdin.hang_up()
        assert await _lines(reader) == ["tail", None]


@unix_only
@pytest.mark.parametrize(
    ("typed", "lines"),
    [
        pytest.param(b"\r\r", ["", ""], id="cr"),
        pytest.param(b"\r\n\r\n", ["", ""], id="crlf"),
        pytest.param(b"a\rb\nc\r\n", ["a", "b", "c"], id="mixed"),
    ],
)
async def test_a_line_may_end_in_cr(stdin: _Stdin, typed: bytes, lines: list[str]) -> None:
    with _reading(stdin) as reader:
        stdin.type(typed)
        assert await _lines(reader) == lines


@unix_only
async def test_a_line_that_ends_in_cr_does_not_wait_for_an_lf(stdin: _Stdin) -> None:
    with _reading(stdin) as reader:
        stdin.type(b"one\r")
        assert await _lines(reader) == ["one"]
        # The LF belongs to that CR, and only the first one does.
        stdin.type(b"\ntwo\r")
        assert await _lines(reader) == ["two"]
        stdin.type(b"\n\n")
        assert await _lines(reader) == [""]


# ── What the application read before ─────────────────────────────


@unix_only
@pytest.mark.parametrize(
    ("left", "lines", "typed", "more_lines"),
    [
        pytest.param(b"one\ntwo\n", ["one", "two"], b"live\n", ["live"], id="lines"),
        pytest.param(b"part", [], b"ial\n", ["partial"], id="part-of-a-line"),
        # More than any one read takes, and less than a pipe holds.
        pytest.param(b"x\n" * 8000, ["x"] * 8000, b"live\n", ["live"], id="many"),
    ],
)
async def test_lines_that_an_earlier_read_left_in_the_stream_count(
    stdin: _Stdin, left: bytes, lines: list[str], typed: bytes, more_lines: list[str]
) -> None:
    stdin.type(b"consumed\n" + left)
    assert stdin.stream.readline() == "consumed\n"

    with _reading(stdin) as reader:
        assert await _lines(reader) == lines
        stdin.type(typed)
        assert await _lines(reader) == more_lines


@unix_only
async def test_stdin_still_blocks_afterwards(stdin: _Stdin) -> None:
    with _reading(stdin):
        assert os.get_blocking(stdin.fd)


@unix_only
async def test_a_terminal_is_never_made_non_blocking(
    stdin: _Stdin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shell reads from the same descriptor."""
    import fcntl

    changed: list[int] = []
    real_fcntl = fcntl.fcntl

    def record(fd: int, operation: int, *args: Any) -> Any:
        if operation == fcntl.F_SETFL:
            changed.append(fd)
        return real_fcntl(fd, operation, *args)

    monkeypatch.setattr(fcntl, "fcntl", record)
    monkeypatch.setattr(os, "isatty", lambda fd: fd == stdin.fd)

    with _reading(stdin):
        pass

    assert changed == []


# ── Reads that fail ──────────────────────────────────────────────


@unix_only
async def test_nothing_to_read_after_all_is_no_failure(
    stdin: _Stdin, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_read = os.read
    failures = [BlockingIOError()]

    def read(fd: int, size: int) -> bytes:
        if failures:
            raise failures.pop()
        return real_read(fd, size)

    with _reading(stdin) as reader:
        monkeypatch.setattr("easycat._internal.terminal_input.os.read", read)
        stdin.type(b"\n")
        assert await _lines(reader) == [""]
    assert not failures


@unix_only
async def test_a_failing_descriptor_fails_the_read(
    stdin: _Stdin, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = RuntimeError("stdin failed")

    def read(fd: int, size: int) -> bytes:
        raise error

    with _reading(stdin) as reader:
        monkeypatch.setattr("easycat._internal.terminal_input.os.read", read)
        stdin.type(b"x")
        with pytest.raises(RuntimeError) as failure:
            await asyncio.wait_for(reader.read_line(), timeout=1)
    assert failure.value is error


# ── A stdin that the loop cannot watch ───────────────────────────


class _Unwatchable:
    """A stream without a descriptor, as in a notebook."""

    def __init__(self, *lines: str | Exception) -> None:
        self._lines = list(lines)

    def fileno(self) -> int:
        raise ValueError("no descriptor")

    def readline(self) -> str:
        line = self._lines.pop(0) if self._lines else ""
        if isinstance(line, Exception):
            raise line
        return line


async def test_a_thread_reads_a_stream_without_a_descriptor() -> None:
    reader = create_line_reader(
        _Unwatchable("one\n", "\n"),  # type: ignore[arg-type]
        asyncio.get_running_loop(),
    )

    assert isinstance(reader, ThreadLineReader)
    assert [await reader.read_line() for _ in range(3)] == ["one", "", None]


async def test_a_failing_stream_fails_the_read_in_the_thread() -> None:
    error = RuntimeError("stdin failed")
    reader = create_line_reader(
        _Unwatchable(error),  # type: ignore[arg-type]
        asyncio.get_running_loop(),
    )

    with pytest.raises(RuntimeError) as failure:
        await asyncio.wait_for(reader.read_line(), timeout=1)
    assert failure.value is error


@unix_only
async def test_a_thread_reads_when_the_loop_cannot_watch(
    stdin: _Stdin, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.get_running_loop()

    def add_reader(_fd: int, _callback: object) -> None:
        raise NotImplementedError

    monkeypatch.setattr(loop, "add_reader", add_reader)

    assert isinstance(create_line_reader(stdin.stream, loop), ThreadLineReader)
