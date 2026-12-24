from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.teaching import _script_runner as script_runner

ROOT = Path(__file__).resolve().parents[2]
PROBE = ROOT / "docs" / "teaching" / "05-blocking-agent" / "gap_decomposition_probe.py"
_MISSING = object()


def load_probe():
    previous_main = sys.modules.pop("main", _MISSING)
    sys.path.insert(0, str(PROBE.parent))
    try:
        spec = importlib.util.spec_from_file_location("test_chapter_05_gap_probe", PROBE)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(PROBE.parent))
        if previous_main is _MISSING:
            sys.modules.pop("main", None)
        else:
            sys.modules["main"] = previous_main
    return module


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


def test_gap_probe_import_does_not_require_or_leak_openai() -> None:
    previous_openai = sys.modules.pop("openai", _MISSING)
    try:
        load_probe()
        assert "openai" not in sys.modules
    finally:
        if previous_openai is not _MISSING:
            sys.modules["openai"] = previous_openai


async def test_gap_probe_restores_chapter_globals_on_success_and_failure(monkeypatch) -> None:
    probe = load_probe()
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
    probe = load_probe()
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
