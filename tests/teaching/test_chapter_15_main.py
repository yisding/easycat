"""Chapter 15's script: one call in a ``SessionManager``, and its journal afterwards."""

from __future__ import annotations

import asyncio
import shlex
import sys
from pathlib import Path
from types import ModuleType

import pytest

from easycat import Session, SessionManager
from easycat.events import BotStoppedSpeaking
from easycat.testing import ScriptedTransport, scripted_session
from tests.teaching._lessons import TEACHING, load_script, run_printed_command

CHAPTER = TEACHING / "15-operate-in-production"


class OpenLine(ScriptedTransport):
    async def receive_audio(self):
        while True:
            for chunk in self._chunks:
                yield chunk
            await asyncio.sleep(0.02)


async def test_ctrl_c_ends_the_call_and_the_journal_stays_readable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    chapter = load_script(CHAPTER / "main.py")
    monkeypatch.setattr(chapter, "RUNS_DIR", tmp_path / "runs with spaces")
    replied = asyncio.Event()

    class App:
        def session(self, where: str) -> Session:
            assert where == "local"
            session = scripted_session(transcript="hi there", transport=OpenLine())
            session.on(BotStoppedSpeaking, lambda _event: replied.set())
            return session

    manager: SessionManager = SessionManager()
    call = asyncio.create_task(chapter.take_call(App(), manager))
    await asyncio.wait_for(replied.wait(), timeout=10)
    assert len(manager.active_keys()) == 1
    call.cancel()  # what asyncio.run() does at the first Ctrl-C

    chapter.report(await call)

    assert manager.active_keys() == ()
    output = capsys.readouterr().out
    assert "You: hi there" in output
    assert "Bot: Echo: hi there" in output
    assert "vad_start_speaking" in output or "turn_state_changed" in output
    latency, debug = map(shlex.split, output.splitlines()[-2:])
    assert "turn-0001" in run_printed_command(latency)

    opened: list[str] = []
    monkeypatch.setattr(
        "easycat.debugger.serve_run_bundle",
        lambda bundle, **options: opened.append(options["label"]),
    )
    # The debugger is replaced, so its server package need not be installed.
    monkeypatch.setitem(sys.modules, "aiohttp", ModuleType("aiohttp"))
    run_printed_command(debug)
    assert opened == [Path(debug[-1]).name]
