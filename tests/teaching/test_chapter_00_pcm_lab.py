"""Keep Chapter 0's arithmetic about PCM true and runnable without audio hardware."""

from __future__ import annotations

import json
import sys
import wave
from pathlib import Path

import pytest

from tests.teaching import _script_runner as script_runner

pytest.importorskip("numpy")

ROOT = Path(__file__).resolve().parents[2]
PROBE = ROOT / "docs" / "teaching" / "00-hello-audio" / "pcm_lab.py"


def _run(*args: str) -> dict[str, dict]:
    completed = script_runner.run(
        [sys.executable, str(PROBE), *args],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(completed.stdout)


def test_pcm_lab_shows_what_goes_wrong_between_bytes_and_ears() -> None:
    facts = _run()

    assert set(facts["1_bytes"].values()) == {96_000}

    loudness = facts["2_loudness_dbfs"]
    assert loudness["barely_there"] < -60 < -25 < loudness["comfortable"] < loudness["clipped"] < 0
    assert loudness["clipped_samples_percent"] > 25

    halved = facts["3_halving_the_rate_of_a_6000_hz_tone"]
    assert halved["skip_every_second_sample"]["you_hear_hz"] == 2_000
    assert halved["skip_every_second_sample"]["dbfs"] > -15
    assert halved["filter_first_then_skip"] == {"you_hear_hz": None, "dbfs": -90.3}

    phone = facts["4_through_an_8000_hz_phone_line_dbfs"]
    assert phone["ah"]["after"] == pytest.approx(phone["ah"]["before"], abs=0.5)
    assert phone["s"]["after"] < phone["s"]["before"] - 50

    assert facts["5_24000_hz_audio_played_as_16000_hz"] == {
        "one_second_lasts_s": 1.5,
        "a_440_hz_tone_becomes_hz": 293,
    }
    slip = facts["6_one_byte_lost"]
    assert slip["after_dbfs"] > slip["before_dbfs"] + 10


def test_pcm_lab_can_save_the_signals_for_listening(tmp_path: Path) -> None:
    paths = [Path(path) for path in _run("--write-wavs", str(tmp_path / "wavs"))["wavs"]]

    assert len(paths) == 7
    with wave.open(str(tmp_path / "wavs" / "5-tone-wrong-rate.wav"), "rb") as wrong:
        assert (wrong.getframerate(), wrong.getnframes()) == (16_000, 24_000)
