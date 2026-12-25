"""``easycat tail`` prints the records of a call while it goes on."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner

from easycat.cli._app import app
from easycat.journal import SqliteJournal
from easycat.journal.records import ErrorInfo, JournalRecordKind
from easycat.journal.views import ReadonlySqliteJournal
from tests.cli.recordings._bundles import write_bundle

CTRL_C = 130


class _Clock:
    """Runs a step each time that ``tail`` waits for more, and presses Ctrl+C after the last."""

    def __init__(self) -> None:
        self.now = 0.0
        self.steps: list[Callable[[], None]] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        if not self.steps:
            raise KeyboardInterrupt
        self.steps.pop(0)()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    clock = _Clock()
    monkeypatch.setattr("easycat.cli.recordings.tail.time", clock)
    return clock


class _RunningCall:
    def __init__(self, folder: Path) -> None:
        self.path = folder / "journals" / "s1.sqlite"
        self._journal = SqliteJournal("s1", data_dir=folder)

    def write(self, name: str, **fields: object) -> None:
        kind = JournalRecordKind.EVENT
        self._journal.append(kind=kind, name=name, session_id="s1", **fields)
        self._journal.flush()

    def end(self) -> None:
        self._journal.close()


@pytest.fixture
def call(tmp_path: Path):
    call = _RunningCall(tmp_path)
    call.write("turn_started", turn_id="t1")
    yield call
    call.end()


def _names(cli: CliRunner, call: _RunningCall, *options: str) -> list[str]:
    result = cli.invoke(app, ["tail", str(call.path), *options, "--json"])
    assert result.exit_code == CTRL_C, result.output
    return [json.loads(line)["name"] for line in result.stdout.splitlines()]


def test_only_what_is_new(cli: CliRunner, call: _RunningCall, clock: _Clock) -> None:
    clock.steps = [lambda: call.write("stt_final"), lambda: call.write("agent_final")]

    assert _names(cli, call) == ["stt_final", "agent_final"]


def test_the_whole_call(cli: CliRunner, call: _RunningCall, clock: _Clock) -> None:
    clock.steps = [lambda: call.write("stt_final")]

    assert _names(cli, call, "--from-sequence", "0") == ["turn_started", "stt_final"]


def test_one_turn_or_only_errors(cli: CliRunner, call: _RunningCall, clock: _Clock) -> None:
    call.write("stt_final", turn_id="t2")
    call.write("tool_call_failed", turn_id="t2", error=ErrorInfo(type="Boom", message="no"))

    everything = ("--from-sequence", "0")
    assert _names(cli, call, *everything, "--turn", "t2") == ["stt_final", "tool_call_failed"]
    assert _names(cli, call, *everything, "--errors") == ["tool_call_failed"]


def test_a_line_shows_when_the_first_sound_came(
    cli: CliRunner, call: _RunningCall, clock: _Clock
) -> None:
    for _ in range(2):
        call.write("tts_frame", turn_id="t1", data={"stage": "tts", "audio_bytes": 2048})

    result = cli.invoke(app, ["tail", str(call.path), "--from-sequence", "1"])

    first, second = result.stdout.splitlines()[-2:]
    assert first.endswith(
        "turn=t1 name=tts_frame stage=tts milestone=tts_first_byte audio=2048B ▮▮"
    )
    assert second.endswith("turn=t1 name=tts_frame stage=tts audio=2048B ▮▮")


def test_a_locked_file_repeats_and_skips_nothing(
    cli: CliRunner, call: _RunningCall, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = ReadonlySqliteJournal.read

    def locked_after_the_first(self: ReadonlySqliteJournal, **options: int):
        yield next(iter(read(self, **options)))
        monkeypatch.undo()
        monkeypatch.setattr("easycat.cli.recordings.tail.time", clock)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(ReadonlySqliteJournal, "read", locked_after_the_first)
    call.write("stt_final")
    clock.steps = [lambda: call.write("agent_final")]

    names = _names(cli, call, "--from-sequence", "0")

    assert names == ["turn_started", "stt_final", "agent_final"]


def test_it_waits_for_a_session_that_has_only_just_started(
    cli: CliRunner, tmp_path: Path, clock: _Clock
) -> None:
    path = tmp_path / "journals" / "s1.sqlite"
    path.parent.mkdir()
    path.touch()
    calls: list[_RunningCall] = []

    def start() -> None:
        calls.append(_RunningCall(tmp_path))
        calls[0].write("turn_started")

    clock.steps = [lambda: None, start]
    result = cli.invoke(app, ["tail", str(path), "--json"])
    calls[0].end()

    assert result.exit_code == CTRL_C
    assert json.loads(result.stdout)["name"] == "turn_started"


def test_a_database_that_never_gets_a_journal(
    cli: CliRunner, tmp_path: Path, clock: _Clock
) -> None:
    path = tmp_path / "other.sqlite"
    path.touch()
    clock.steps = [lambda: None] * 100

    result = cli.invoke(app, ["tail", str(path), "--json"])

    problem = json.loads(result.stdout)
    assert (result.exit_code, problem["command"], problem["code"]) == (5, "tail", "EASYCAT_E404")
    assert problem["context"]["detail"] == "no such table: journal"


def test_a_file_that_is_not_a_database(cli: CliRunner, tmp_path: Path) -> None:
    path = tmp_path / "call.sqlite"
    path.write_bytes(b"garbage")

    result = cli.invoke(app, ["tail", str(path), "--json"])

    assert result.exit_code == 5
    assert "not a database" in json.loads(result.stdout)["context"]["detail"]


def test_a_bundle_cannot_grow(cli: CliRunner, tmp_path: Path) -> None:
    result = cli.invoke(app, ["tail", str(write_bundle(tmp_path / "call.zip", []))])

    assert result.exit_code == 2
    assert "easycat show PATH" in result.stderr


def test_a_journal_that_does_not_exist(cli: CliRunner, tmp_path: Path) -> None:
    result = cli.invoke(app, ["tail", str(tmp_path / "gone.sqlite")])

    assert result.exit_code == 5
    assert "No such journal" in result.stderr
