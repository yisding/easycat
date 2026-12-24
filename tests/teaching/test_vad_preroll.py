from __future__ import annotations

import importlib.util
import json
import re
import sys
import types
from pathlib import Path

import pytest

from tests.teaching import _script_runner as script_runner

ROOT = Path(__file__).resolve().parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "04-vad-preroll"
SMART_CHAPTER = ROOT / "docs" / "teaching" / "08-smart-turn"
TEACHING_DIR = ROOT / "docs" / "teaching"


def _load_chapter():
    spec = importlib.util.spec_from_file_location("teaching_04_vad_preroll", CHAPTER / "main.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_smart_chapter(monkeypatch):
    openai = types.ModuleType("openai")
    openai.AsyncOpenAI = object
    monkeypatch.setitem(sys.modules, "openai", openai)
    spec = importlib.util.spec_from_file_location(
        "teaching_08_smart_turn", SMART_CHAPTER / "main.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeVAD:
    def __init__(self, events_by_frame: list[list[object]]) -> None:
        self._events = iter(events_by_frame)

    async def process(self, _chunk):
        for event in next(self._events):
            yield event


class FakeSmartTurn:
    def __init__(self, probabilities: list[float]) -> None:
        self._probabilities = iter(probabilities)

    async def detect(self, _chunks):
        probability = next(self._probabilities)
        return types.SimpleNamespace(probability=probability, prediction=int(probability >= 0.5))


async def _audio(*chunks):
    for chunk in chunks:
        yield chunk


async def test_no_preroll_still_starts_turn_before_first_live_frame(monkeypatch) -> None:
    chapter = _load_chapter()
    monkeypatch.setattr(chapter, "time", types.SimpleNamespace(monotonic=lambda: 100.0))
    vad = FakeVAD(
        [
            [chapter.VADStartSpeaking()],
            [],
            [chapter.VADStopSpeaking()],
        ]
    )
    detector = chapter.MiniTurnDetector(vad, preroll_frames=0)

    events = [event async for event in detector.frames(_audio("first", "middle", "last"))]

    assert events == [
        ("speech_started", None),
        ("frame", "first"),
        ("frame", "middle"),
        ("speech_ended", 99.5),
    ]


async def test_preroll_frames_follow_single_start_event_in_order(monkeypatch) -> None:
    chapter = _load_chapter()
    monkeypatch.setattr(chapter, "time", types.SimpleNamespace(monotonic=lambda: 100.0))
    vad = FakeVAD(
        [
            [],
            [chapter.VADStartSpeaking()],
            [chapter.VADStopSpeaking()],
        ]
    )
    detector = chapter.MiniTurnDetector(vad, preroll_frames=2, silence_wait_ms=800)

    events = [event async for event in detector.frames(_audio("cached", "trigger", "last"))]

    assert events == [
        ("speech_started", None),
        ("frame", "cached"),
        ("frame", "trigger"),
        ("speech_ended", 99.2),
    ]


async def test_smart_turn_pending_frames_stay_on_open_stt_stream(monkeypatch) -> None:
    chapter = _load_smart_chapter(monkeypatch)
    vad = FakeVAD(
        [
            [chapter.VADStartSpeaking()],
            [chapter.VADStopSpeaking()],
            [],
            [chapter.VADStartSpeaking()],
            [chapter.VADStopSpeaking()],
        ]
    )
    detector = chapter.MiniTurnDetector(
        vad,
        smart_turn=FakeSmartTurn([0.1, 0.9]),
        preroll_frames=0,
    )

    events = [
        event
        async for event in detector.frames(
            _audio("first", "pause", "resuming", "continued", "last")
        )
    ]

    assert events[:-1] == [
        ("speech_started", None),
        ("frame", "first"),
        ("frame", "pause"),
        ("frame", "resuming"),
        ("frame", "continued"),
    ]
    assert events[-1][0] == "speech_ended"
    assert isinstance(events[-1][1], float)


def test_copied_turn_detectors_keep_audio_out_of_start_events() -> None:
    detector_sources = [
        path
        for path in sorted(TEACHING_DIR.glob("*/*.py"))
        if "class MiniTurnDetector" in path.read_text(encoding="utf-8")
    ]

    assert detector_sources
    stale = []
    for path in detector_sources:
        source = path.read_text(encoding="utf-8")
        start_payloads = [
            line.strip().removeprefix('yield "speech_started", ')
            for line in source.splitlines()
            if line.strip().startswith('yield "speech_started", ')
        ]
        if not start_payloads or any(payload != "None" for payload in start_payloads):
            stale.append(path.relative_to(ROOT).as_posix())

    assert not stale, "speech_started must be one state-only event in: " + ", ".join(stale)


def test_preroll_probe_shows_which_part_of_the_word_survives() -> None:
    result = script_runner.run(
        [sys.executable, str(CHAPTER / "preroll_probe.py")],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    rows = json.loads(result.stdout)
    heard = {
        name: rows[name].strip(" ").rstrip(".") for name in ("no_preroll", "300_ms", "460_ms")
    }

    assert rows["vad_sure_after_ms"] == 360
    assert rows["microphone"].strip(".") == "hhhhhheeeeeeeelllllloooooooooooo"
    assert heard == {
        "no_preroll": "llloooooooooooo",
        "300_ms": "hhhheeeeeeeelllllloooooooooooo",
        "460_ms": "......hhhhhheeeeeeeelllllloooooooooooo",
    }
    # The chapter prints these strips, so the two must not drift apart.
    readme = (CHAPTER / "README.md").read_text(encoding="utf-8")
    for name in ("microphone", "no_preroll", "300_ms", "460_ms"):
        assert rows[name].rstrip(".") in readme


def _vad_trace_rows(part: str, *options: str) -> list[str]:
    pytest.importorskip("numpy")
    pytest.importorskip("onnxruntime")
    result = script_runner.run(
        [sys.executable, str(CHAPTER / "vad_trace.py"), part, *options],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.splitlines()


def test_vad_trace_compares_loudness_with_a_real_vad() -> None:
    rows = {row[2:29].strip(): row[29:] for row in _vad_trace_rows("sounds") if row[:2] == "  "}

    assert "12 starts" in rows["12 key clicks"] and rows["12 key clicks"].endswith("none")
    assert "never stops" in rows["loud fan, nobody talking"]
    assert rows["loud fan, nobody talking"].endswith("none")
    assert rows["talking beside that fan"].endswith("start, stop")
    assert rows["ordinary talking"].endswith("start, stop")
    assert "never starts" in rows["quiet talking"]
    assert rows["quiet talking"].endswith("start, stop")
    assert rows['a clipped "no" (200 ms)'].endswith("none")


def _numbers(rows: list[str]) -> list[list[float]]:
    found = [[float(n) for n in re.findall(r"\d+(?:\.\d+)?", row)] for row in rows]
    return [numbers for numbers in found if len(numbers) == 3]


def test_vad_trace_shows_that_patience_costs_time() -> None:
    table = {wait: (lag, turns) for wait, lag, turns in _numbers(_vad_trace_rows("pause"))}

    assert sorted(table) == [50, 200, 500, 800]
    assert [table[wait][1] for wait in (50, 200, 500, 800)] == [2, 2, 1, 1]
    for wait, (lag, _turns) in table.items():
        assert 0 < lag - wait < 250


def test_vad_trace_shows_that_preroll_restores_the_front_of_the_word() -> None:
    lost = {ms: gone for ms, _first, gone in _numbers(_vad_trace_rows("preroll"))}

    assert lost[0] > 250
    assert 0 < lost[300] < 150
    assert lost[460] == lost[600] == 0


def test_chapter_defaults_wait_long_enough_for_a_thinking_pause() -> None:
    chapter = _load_chapter()

    assert chapter.END_SILENCE_MS == 500
    assert chapter.PREROLL_FRAMES * 20 >= 250 + 150
    source = (CHAPTER / "main.py").read_text(encoding="utf-8")
    assert "VADConfig(min_silence_duration_ms=args.end_silence_ms)" in source


def test_preroll_lesson_does_not_overclaim() -> None:
    readme = " ".join((CHAPTER / "README.md").read_text(encoding="utf-8").split())
    exercises = (CHAPTER / "EXERCISES.md").read_text(encoding="utf-8")

    assert "preroll_probe.py" in readme
    assert "preroll_probe.py" in exercises
    assert "chop the first ~100 ms" not in exercises
    assert "Pre-roll repairs the start of a turn and has no effect on where it ends" in readme
    assert "What the transcript does with that depends on the STT provider" in readme
