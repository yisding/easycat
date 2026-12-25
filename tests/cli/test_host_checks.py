"""What ``easycat doctor`` says about this computer, and that it leaves it as it was."""

from __future__ import annotations

import importlib
import sys
from collections import namedtuple
from pathlib import Path
from typing import Any

import pytest

from easycat.cli.diagnose import _host_checks as host
from easycat.errors import REGISTRY

_VersionInfo = namedtuple("_VersionInfo", ["major", "minor", "micro"])


def test_an_old_python(monkeypatch: pytest.MonkeyPatch) -> None:
    good = host.check_python_version()
    monkeypatch.setattr(
        "easycat.cli.diagnose._host_checks.sys.version_info", _VersionInfo(3, 10, 1)
    )
    old = host.check_python_version()

    assert good.status == "ok"
    assert (old.status, old.code, old.detail) == ("fail", "EASYCAT_E201", "Python 3.10.1")
    assert "uv python install" in old.fix


def test_the_extras_that_are_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host, "get_package_version", lambda _: "0.1.0")
    monkeypatch.setattr(host, "is_installed", lambda module: module == "agents")

    assert host.check_easycat_version().detail == "easycat 0.1.0 (extras: openai-agents)"


class _SoundDevice:
    """The parts of ``sounddevice`` that the check uses."""

    PortAudioError = type("PortAudioError", (Exception,), {})

    def __init__(self, device: dict[str, Any] | None) -> None:
        self._device = device

    def query_devices(self, *, kind: str) -> dict[str, Any]:
        assert kind == "input"
        if self._device is None:
            raise self.PortAudioError("Error querying device -1")
        return self._device


def test_a_microphone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "sounddevice", _SoundDevice({"name": "Headset"}))

    assert host.check_microphone().detail == "default input: Headset"


def test_no_microphone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "sounddevice", _SoundDevice(None))

    result = host.check_microphone()

    assert (result.status, result.code) == ("fail", "EASYCAT_E206")


def test_no_audio_package(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "sounddevice", None)

    assert host.check_microphone().status == "skip"


def test_no_audio_library(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_: str) -> None:
        raise OSError("PortAudio library not found")

    monkeypatch.setattr(importlib, "import_module", broken)

    result = host.check_microphone()

    assert (result.status, result.code) == ("fail", "EASYCAT_E209")
    assert "sudo apt-get install libportaudio2" in result.fix
    assert "brew install portaudio" in result.fix


class TestTheFolderForJournals:
    @pytest.fixture(autouse=True)
    def data(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        monkeypatch.setenv("EASYCAT_DATA_DIR", str(tmp_path / "data"))
        return tmp_path / "data"

    def test_it_does_not_have_to_exist(self, data: Path) -> None:
        result = host.check_journal_writable()

        assert result.status == "ok"
        assert result.detail == f"{data / 'journals'}, made when a call needs it"
        assert not data.exists()

    def test_what_is_in_it_stays_as_it_is(self, data: Path) -> None:
        journals = data / "journals"
        journals.mkdir(parents=True)
        changed = journals.stat().st_mtime_ns

        result = host.check_journal_writable()

        assert (result.status, result.detail) == ("ok", str(journals))
        assert journals.stat().st_mtime_ns == changed

    def test_a_file_is_in_the_way(self, data: Path) -> None:
        data.write_text("a file")

        result = host.check_journal_writable()

        assert (result.status, result.code) == ("fail", "EASYCAT_E207")
        assert "is not a folder" in result.detail
        assert data.read_text() == "a file"

    def test_nobody_may_write_there(self, data: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("os.access", lambda *_: False)

        result = host.check_journal_writable()

        assert (result.status, result.code) == ("fail", "EASYCAT_E207")
        assert "is not writable" in result.detail


@pytest.mark.parametrize(("free_mb", "status"), [(499, "fail"), (500, "ok")])
def test_disk_space(free_mb: int, status: str, monkeypatch: pytest.MonkeyPatch) -> None:
    usage = namedtuple("usage", ["free"])
    monkeypatch.setattr("shutil.disk_usage", lambda _: usage(free_mb * 1024 * 1024))

    result = host.check_disk_space()

    assert result.status == status
    assert f"{free_mb}MB free" in result.detail
    assert result.code == ("EASYCAT_E208" if status == "fail" else "")


def test_the_errors_name_the_folder_that_journals_really_go_to() -> None:
    entries = [REGISTRY["EASYCAT_E207"], REGISTRY["EASYCAT_E208"]]

    assert ".easycat/journals" in entries[0].cause + entries[0].fix
    assert all("EASYCAT_DATA_DIR" in entry.fix for entry in entries)
