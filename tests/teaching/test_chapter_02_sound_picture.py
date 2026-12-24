"""Keep Chapter 2's text spectrogram readable without a microphone."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from tests.teaching import _script_runner as script_runner

pytest.importorskip("numpy")

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "docs" / "teaching" / "02-transcribe" / "sound_picture.py"


def test_the_hiss_is_at_the_top_and_the_vowel_below_it() -> None:
    completed = script_runner.run(
        [sys.executable, str(SCRIPT)], cwd=ROOT, check=True, capture_output=True, text=True
    )
    rows = [line.split("|")[1] for line in completed.stdout.splitlines() if " Hz |" in line]
    top, bottom = rows[0], rows[-1]

    assert len(rows) == 12
    # First 100 ms: "s". From 200 to 350 ms: "ah". From 430 to 480 ms: the pause.
    assert top[:10].strip() and not bottom[:10].strip()
    assert bottom[20:35].strip() and not top[20:35].strip()
    assert not any(row[43:48].strip() for row in rows)
