"""``easycat export --force`` must not delete the recording that it copies.

The command reads the recording into memory, then deletes what is at ``--output``, and then
writes the pack. When ``--output`` is the recording itself or a folder around it, the
recording is deleted. The pack that takes its place has no words, and audio only with
``--include-audio``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from easycat.cli._app import app
from tests.cli.recordings._bundles import event, write_bundle, write_journal

_deletes_it = pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="export --force deletes the recording when --output is or contains it",
)

_each_kind = pytest.mark.parametrize("name", ["call.zip", "call.sqlite"])

_ANSWER = [event(1, "stt_final", data={"text": "hi"})]


def _recording(folder: Path, name: str) -> Path:
    folder.mkdir(parents=True)
    write = write_journal if name.endswith(".sqlite") else write_bundle
    return write(folder / name, _ANSWER)


@_deletes_it
@_each_kind
@pytest.mark.parametrize(
    "output",
    [
        pytest.param("data/recordings/{name}", id="the recording itself"),
        pytest.param("data/recordings", id="its folder"),
        pytest.param("data", id="a folder further up"),
    ],
)
def test_force_keeps_the_recording(cli: CliRunner, tmp_path: Path, name: str, output: str) -> None:
    recording = _recording(tmp_path / "data" / "recordings", name)
    before = recording.read_bytes()
    destination = tmp_path / output.format(name=name)

    cli.invoke(app, ["export", str(recording), "--output", str(destination), "--force"])

    assert recording.is_file()
    assert recording.read_bytes() == before


@_deletes_it
@_each_kind
@pytest.mark.parametrize("start", ["data", "link"], ids=["relative path", "through a link"])
def test_force_keeps_a_recording_that_is_named_another_way(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, start: str
) -> None:
    """The two paths must be resolved before they are compared."""
    recording = _recording(tmp_path / "data" / "recordings", name)
    (tmp_path / "link").symlink_to(tmp_path / "data", target_is_directory=True)
    monkeypatch.chdir(tmp_path)
    before = recording.read_bytes()
    named = Path(start, "recordings", name)

    cli.invoke(app, ["export", str(named), "--output", str(recording.parent), "--force"])

    assert recording.is_file()
    assert recording.read_bytes() == before


@_each_kind
def test_force_still_replaces_a_folder_beside_the_recording(
    cli: CliRunner, tmp_path: Path, name: str
) -> None:
    recording = _recording(tmp_path / "recordings", name)
    before = recording.read_bytes()
    pack = recording.with_name("pack")
    pack.mkdir()
    (pack / "old.txt").write_text("old")

    result = cli.invoke(app, ["export", str(recording), "--output", str(pack), "--force"])

    assert result.exit_code == 0, result.output
    assert (pack / "summary.json").is_file()
    assert not (pack / "old.txt").exists()
    assert recording.read_bytes() == before
