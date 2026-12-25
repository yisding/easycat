from __future__ import annotations

import json
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.teaching import _script_runner as script_runner
from tests.teaching._lessons import load_script

ROOT = Path(__file__).resolve().parents[2]
PROBE = ROOT / "docs" / "teaching" / "05-blocking-agent" / "gap_decomposition_probe.py"


def test_gap_decomposition_probe_accounts_for_first_audio_latency() -> None:
    completed = script_runner.run(
        [sys.executable, str(PROBE)],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    payload = json.loads(completed.stdout)

    assert payload == [
        {
            "reply_tokens": tokens,
            "end_silence_and_stt_ms": 650,
            "llm_ms": llm_ms,
            "tts_first_sound_ms": 250,
            "voice_to_voice_ms": 650 + llm_ms + 250,
        }
        for tokens, llm_ms in ((5, 500), (25, 900), (150, 3400))
    ]


def test_chapter_shows_the_waterfall_the_code_draws() -> None:
    result = script_runner.run(
        [sys.executable, str(PROBE), "--draw"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    drawing = [line for line in result.stdout.splitlines() if "ms" in line]

    assert len(drawing) == 5  # three bars, then the two totals
    readme = (PROBE.parent / "README.md").read_text(encoding="utf-8")
    assert "\n".join(drawing) in readme


def test_gap_probe_import_does_not_require_or_leak_openai(monkeypatch) -> None:
    monkeypatch.delitem(sys.modules, "openai", raising=False)
    monkeypatch.syspath_prepend(str(PROBE.parent))

    runpy.run_path(str(PROBE))

    del sys.modules["main"]  # the lesson script that the probe measures
    assert "openai" not in sys.modules


async def test_gap_probe_restores_chapter_globals_on_success_and_failure(monkeypatch) -> None:
    probe = load_script(PROBE)
    chapter = probe.chapter
    originals = (chapter.time, chapter.blocking_agent, chapter.speak)

    await probe.probe()
    assert (chapter.time, chapter.blocking_agent, chapter.speak) == originals

    async def fail_run_turn(*_args, **_kwargs) -> None:
        raise RuntimeError("scripted failure")

    monkeypatch.setattr(chapter, "run_turn", fail_run_turn)
    with pytest.raises(RuntimeError, match="scripted failure"):
        await probe.probe()
    assert (chapter.time, chapter.blocking_agent, chapter.speak) == originals


async def test_run_turn_joins_every_final_segment(monkeypatch) -> None:
    probe = load_script(PROBE)
    chapter = probe.chapter
    prompts: list[str] = []

    class TwoSegmentSTT:
        async def events(self):
            final = chapter.STTEventType.FINAL
            yield SimpleNamespace(type=final, text="What is the capital")
            yield SimpleNamespace(type=final, text=" of  France? ")

    async def scripted_agent(_client: object, text: str) -> str:
        prompts.append(text)
        return "Paris."

    async def scripted_speak(_transport: object, _text: str, *, tts=None) -> tuple[int, int]:
        return 1, 0

    monkeypatch.setattr(chapter, "blocking_agent", scripted_agent)
    monkeypatch.setattr(chapter, "speak", scripted_speak)
    await chapter.run_turn(object(), TwoSegmentSTT(), None, None, probe.ProbeJournal())

    assert prompts == ["What is the capital of France?"]
