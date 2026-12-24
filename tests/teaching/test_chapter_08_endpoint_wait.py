"""Keep Chapter 8's comparison of endpointing rules exact."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

from tests.teaching import _script_runner as script_runner

ROOT = Path(__file__).resolve().parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "08-smart-turn"
PROBE = CHAPTER / "endpoint_wait_probe.py"


def _run(*args: str) -> str:
    return script_runner.run(
        [sys.executable, str(PROBE), *args],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _load(name: str, monkeypatch):
    """Load a script that imports its sibling ``main.py``, leaving no trace behind."""
    monkeypatch.setitem(sys.modules, "openai", types.SimpleNamespace(AsyncOpenAI=object))
    monkeypatch.syspath_prepend(str(CHAPTER))
    sys.modules.pop("main", None)
    spec = importlib.util.spec_from_file_location(f"teaching_08_{name}", CHAPTER / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sys.modules.pop("main", None)
    return module


def test_probe_decomposes_the_three_ways_a_turn_ends() -> None:
    paths = json.loads(_run())["three_ways_a_turn_ends"]

    assert paths == {
        "silence_only": {
            "wait_ms": 800,
            "reason": "vad_timeout",
            "silence_ms": 800,
            "model_ms": 0,
            "pending_ms": 0,
        },
        "model_says_done": {
            "wait_ms": 240,
            "reason": "smart_turn",
            "silence_ms": 200,
            "model_ms": 40,
            "pending_ms": 0,
        },
        "model_says_not_done": {
            "wait_ms": 1040,
            "reason": "fallback",
            "silence_ms": 200,
            "model_ms": 40,
            "pending_ms": 800,
        },
    }


def test_no_silence_length_avoids_both_mistakes() -> None:
    policies = json.loads(_run())["policies"]
    mistakes = {
        name: (row["cut_off_mid_sentence"], row["average_wait_after_the_end_ms"])
        for name, row in policies.items()
    }

    assert mistakes == {
        "silence 200": (6, 200),
        "silence 500": (4, 500),
        "silence 800": (1, 800),
        "smart-turn": (2, 373),
    }


def test_table_shows_the_models_own_mistakes() -> None:
    rows = {line.strip().split("  ")[0]: line for line in _run("--table").splitlines()}

    assert rows["It is at twelve High Street"].endswith("ok      CUT OFF")
    assert rows["I think so"].endswith("800 ms      1040 ms")


def test_fallback_deadline_starts_after_the_verdict(monkeypatch) -> None:
    probe = _load("endpoint_wait_probe", monkeypatch)
    sample = {"user_was_done": True, "pause_ms": None, "probability": 0.1}

    result = asyncio.run(probe.run_case(sample, silence_ms=200, smart=True, inference_ms=120))

    assert result["model_ms"] == 120
    assert result["pending_ms"] == 800
    assert result["wait_ms"] == 1120


@pytest.mark.parametrize(("pause_ms", "cut_off"), [(780, False), (820, True)])
def test_resumed_speech_has_to_be_confirmed_before_the_fallback(
    pause_ms: int, cut_off: bool, monkeypatch
) -> None:
    """The VAD needs 260 ms of speech, so 1,040 ms of patience forgives a 780 ms pause."""
    probe = _load("endpoint_wait_probe", monkeypatch)
    sample = {"user_was_done": False, "pause_ms": pause_ms, "probability": 0.1}

    result = asyncio.run(probe.run_case(sample, silence_ms=200, smart=True))

    assert result["cut_off"] is cut_off


async def test_listen_prints_verdicts_and_turn_ends(monkeypatch, capsys) -> None:
    listen = _load("listen", monkeypatch)

    class Detector:
        async def frames(self, _audio):
            yield "speech_started", None
            yield "frame", "chunk"
            yield "speech_ended", 4.0

    monkeypatch.setattr(listen, "time", types.SimpleNamespace(monotonic=lambda: 4.24))
    await listen.report_turns(Detector(), None)

    assert capsys.readouterr().out == (
        "you are talking\n  turn over, 240 ms after your last sound\n\n"
    )
