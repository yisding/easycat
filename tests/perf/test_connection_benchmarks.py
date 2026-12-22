"""Smoke coverage for the standalone connection benchmarks."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

PERF = Path(__file__).resolve().parents[2] / "perf"


@pytest.mark.parametrize(
    "script",
    [
        "bench_cartesia_connection_reuse.py",
        "bench_deepgram_connection_reuse.py",
        "bench_deepgram_stt_connection_reuse.py",
        "bench_elevenlabs_connection_warmup.py",
        "bench_openai_realtime_stt_connection_reuse.py",
    ],
)
def test_connection_benchmark_runs(script: str) -> None:
    result = subprocess.run(
        [sys.executable, str(PERF / script), "--samples", "1", "--connect-delay-ms", "1"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "savings:" in result.stdout
