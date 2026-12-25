"""Tests for the measurement helpers in ``tests/e2e/_samples.py``."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest

from tests.e2e._samples import EventLoopLagSampler, append_sample, p95_over_budget


async def test_event_loop_lag_sampler_measures_blocking_call() -> None:
    sampler = EventLoopLagSampler()
    await sampler.start()
    # Yield once so the sampler task can take its first tick.
    await asyncio.sleep(0.02)
    time.sleep(0.05)  # noqa: ASYNC251 blocking the loop is the point
    lag_ms = await sampler.stop()
    assert 30.0 <= lag_ms < 500.0


def test_append_sample_adds_one_json_line_per_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "samples" / "e2e.jsonl"
    monkeypatch.setenv("EASYCAT_E2E_SAMPLES_PATH", str(path))

    append_sample("baseline", total_ms=812.5)
    append_sample("baseline", total_ms=None, failure="TimeoutError")

    assert [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] == [
        {"condition": "baseline", "total_ms": 812.5},
        {"condition": "baseline", "total_ms": None, "failure": "TimeoutError"},
    ]


def test_append_sample_is_off_unless_a_file_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("EASYCAT_E2E_SAMPLES_PATH", raising=False)
    monkeypatch.chdir(tmp_path)

    append_sample("baseline", total_ms=812.5)

    assert list(tmp_path.iterdir()) == []


def test_p95_over_budget_names_only_the_stages_that_are_too_slow() -> None:
    samples = {"llm_ttft_ms": [900.0, 2600.0], "tts_ttfb_ms": [300.0, 400.0], "cutoff_ms": []}
    budgets = {"llm_ttft_ms": 2500.0, "tts_ttfb_ms": 1500.0, "cutoff_ms": 400.0}

    assert p95_over_budget(samples, budgets) == ["llm_ttft_ms p95 2600 ms > budget 2500 ms"]
