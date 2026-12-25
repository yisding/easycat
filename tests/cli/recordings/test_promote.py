"""``easycat promote`` saves one turn as a bundle, and prints a test for it."""

from __future__ import annotations

import ast
import json
import runpy
from pathlib import Path

import pytest
from typer.testing import CliRunner

from easycat.bundles.bundle import RunBundle
from easycat.cli._app import app
from easycat.cli.recordings.promote import _test_for
from easycat.testing import load_bundle
from tests.cli.recordings._bundles import event, write_bundle, write_journal


@pytest.fixture
def call(tmp_path: Path) -> Path:
    """One answered turn, and a turn in which the agent called a tool."""
    return _call(tmp_path, answer="hello there")


def _call(folder: Path, *, answer: str) -> Path:
    return write_bundle(
        folder / "call.zip",
        [
            event(1, "turn_started"),
            event(2, "agent_final", data={"stage": "agent", "text": answer}),
            event(3, "turn_ended"),
            event(4, "tool_call_started", turn_id="t2", data={"tool_name": "send_email"}),
        ],
    )


def test_the_printed_test_passes(cli: CliRunner, call: Path, tmp_path: Path) -> None:
    out = tmp_path / "new-folder" / "t1.zip"

    result = cli.invoke(app, ["promote", str(call), "t1", "--out", str(out)])

    assert result.exit_code == 0, result.output
    assert [r["name"] for r in RunBundle.load(out).records()] == [
        "turn_started",
        "agent_final",
        "turn_ended",
    ]
    assert "expected='hello there'" in result.stdout
    printed = tmp_path / "test_printed.py"
    printed.write_text(result.stdout)
    test_t1 = runpy.run_path(str(printed))["test_t1"]
    test_t1(lambda name: load_bundle(out.parent / name))


def test_the_json_output_has_the_test(cli: CliRunner, call: Path, tmp_path: Path) -> None:
    out = str(tmp_path / "t1.zip")

    result = cli.invoke(app, ["promote", str(call), "t1", "--out", out, "--json"])

    promoted = json.loads(result.stdout)
    assert (promoted["turn_id"], promoted["out"], promoted["records"]) == ("t1", out, 3)
    assert "def test_t1(easycat_bundle):" in promoted["test"]


def test_an_answer_with_a_secret_is_not_in_the_test(cli: CliRunner, tmp_path: Path) -> None:
    call = _call(tmp_path, answer="token=tok-123456789012")

    result = cli.invoke(app, ["promote", str(call), "t1", "--out", str(tmp_path / "t1.zip")])

    assert result.exit_code == 0, result.output
    assert "tok-123456789012" not in result.output
    assert "# TODO: write the answer that you expect." in result.stdout


def test_a_turn_id_cannot_add_code_to_the_test() -> None:
    turn_id = "x(easycat_bundle):\n    __import__('os').system('touch pwned')\n    #"

    test = _test_for("turn.zip", turn_id, None)

    [function] = [node for node in ast.parse(test).body if isinstance(node, ast.FunctionDef)]
    assert function.name == "test_x_easycat_bundle___import___os_system_touch_pwned"
    assert f"assert_turn_completed(bundle, {turn_id!r})" in test


def test_a_turn_with_a_tool_call(cli: CliRunner, call: Path, tmp_path: Path) -> None:
    out = tmp_path / "t2.zip"

    result = cli.invoke(app, ["promote", str(call), "t2", "--out", str(out)])

    assert result.exit_code == 0, result.output
    assert [record["name"] for record in RunBundle.load(out).records()] == ["tool_call_started"]


@pytest.mark.parametrize("turn_id", ["no-such-turn", "bad id!"])
def test_a_turn_that_is_not_there(
    turn_id: str, cli: CliRunner, call: Path, tmp_path: Path
) -> None:
    out = tmp_path / "out.zip"

    result = cli.invoke(app, ["promote", str(call), turn_id, "--out", str(out)])

    assert result.exit_code == 5
    assert "This recording has no turn" in result.stderr
    assert not out.exists()


def test_a_turn_whose_audio_is_gone(cli: CliRunner, tmp_path: Path) -> None:
    journal = write_journal(tmp_path / "s1.sqlite", [event(1, "tts_frame", output_ref="a" * 64)])

    result = cli.invoke(app, ["promote", str(journal), "t1", "--out", str(tmp_path / "t1.zip")])

    assert result.exit_code == 6
    assert "missing artifact" in result.stderr
    assert list(tmp_path.iterdir()) == [journal]


def test_an_existing_file_is_replaced_only_with_force(
    cli: CliRunner, call: Path, tmp_path: Path
) -> None:
    out = tmp_path / "t1.zip"
    out.write_text("already here")
    command = ["promote", str(call), "t1", "--out", str(out)]

    refused = cli.invoke(app, command)
    kept = out.read_text()
    forced = cli.invoke(app, [*command, "--force"])

    assert (refused.exit_code, kept) == (101, "already here")
    assert forced.exit_code == 0, forced.output
    assert {record["turn_id"] for record in RunBundle.load(out).records()} == {"t1"}


def test_a_file_that_appears_meanwhile_is_kept(
    cli: CliRunner, call: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "t1.zip"
    save = RunBundle.save

    def save_while_another_program_writes(self: RunBundle, path: Path) -> None:
        out.write_text("from another program")
        save(self, path)

    monkeypatch.setattr(RunBundle, "save", save_while_another_program_writes)

    result = cli.invoke(app, ["promote", str(call), "t1", "--out", str(out)])

    assert result.exit_code == 101
    assert out.read_text() == "from another program"
    assert set(tmp_path.iterdir()) == {call, out}


def test_force_does_not_delete_a_folder(cli: CliRunner, call: Path, tmp_path: Path) -> None:
    folder = tmp_path / "regressions"
    folder.mkdir()
    (folder / "keep.txt").write_text("keep")

    result = cli.invoke(app, ["promote", str(call), "t1", "--out", str(folder), "--force"])

    assert result.exit_code == 2
    assert "is a folder" in result.stderr
    assert (folder / "keep.txt").exists()
