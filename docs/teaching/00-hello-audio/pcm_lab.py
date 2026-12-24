"""Chapter 0 — six facts about PCM you can check with arithmetic.

No microphone, speaker, or key: every signal is computed with NumPy.

    uv run python docs/teaching/00-hello-audio/pcm_lab.py

Add ``--write-wavs DIR`` to save the signals and listen to them:

    uv run python docs/teaching/00-hello-audio/pcm_lab.py --write-wavs /tmp/pcm-lab
"""

from __future__ import annotations

import argparse
import json
import math
import wave
from pathlib import Path

import numpy as np

RATE = 16_000
FULL_SCALE = 32_768  # the largest magnitude a 16-bit sample can hold


def tone(hz: float, *, peak: float, rate: int = RATE, seconds: float = 1.0) -> np.ndarray:
    """A pure sine wave as 16-bit samples. ``peak`` is a fraction of full scale."""
    t = np.arange(int(rate * seconds)) / rate
    return to_int16(np.sin(2 * math.pi * hz * t) * peak * FULL_SCALE)


def to_int16(signal: np.ndarray) -> np.ndarray:
    """Round to whole steps and clip at the ends of the 16-bit range."""
    return np.clip(np.rint(signal), -32_768, 32_767).astype(np.int16)


def dbfs(samples: np.ndarray) -> float:
    """Loudness: RMS in decibels below full scale. 0 is the ceiling, silence is about -90."""
    rms = math.sqrt(float(np.mean(samples.astype(np.float64) ** 2)))
    return 20 * math.log10(max(rms, 1.0) / FULL_SCALE)  # one step is the smallest int16 signal


def keep_below(samples: np.ndarray, cutoff_hz: float, rate: int = RATE) -> np.ndarray:
    """A low-pass filter: split into frequencies, drop the high ones, put it back together."""
    spectrum = np.fft.rfft(samples.astype(np.float64))
    spectrum[np.fft.rfftfreq(len(samples), 1 / rate) >= cutoff_hz] = 0
    return to_int16(np.fft.irfft(spectrum, len(samples)))


def loudest_hz(samples: np.ndarray, rate: int) -> int:
    """The strongest frequency in the signal."""
    spectrum = np.abs(np.fft.rfft(samples.astype(np.float64)))
    return round(float(np.fft.rfftfreq(len(samples), 1 / rate)[spectrum.argmax()]))


def fake_ah() -> np.ndarray:
    """A buzz at 120 Hz and its multiples, loudest near 700 and 1200 Hz: roughly "ah"."""
    t = np.arange(RATE) / RATE
    buzz = np.zeros(RATE)
    for hz in range(120, 4_000, 120):
        strength = sum(math.exp(-(((hz - peak) / 200) ** 2)) for peak in (700, 1_200))
        buzz += (strength + 0.02) * np.sin(2 * math.pi * hz * t)
    return to_int16(buzz / np.abs(buzz).max() * 0.35 * FULL_SCALE)


def fake_s() -> np.ndarray:
    """Quiet noise between 5 and 8 kHz: roughly the hiss of an "s"."""
    spectrum = np.fft.rfft(np.random.default_rng(seed=0).normal(size=RATE))
    spectrum[np.fft.rfftfreq(RATE, 1 / RATE) < 5_000] = 0
    hiss = np.fft.irfft(spectrum, RATE)
    return to_int16(hiss / np.abs(hiss).max() * 0.12 * FULL_SCALE)


def lab() -> tuple[dict[str, object], dict[str, tuple[np.ndarray, int]]]:
    """Return the facts to print and the ``(samples, playback rate)`` behind them."""
    # 1. Bytes are only multiplication.
    three_seconds = tone(440, peak=0.1, seconds=3)

    # 2. Loudness is measured down from the ceiling. Asking for more than the
    #    ceiling flattens the peaks instead.
    quiet, speech, clipped = (tone(440, peak=p) for p in (0.001, 0.12, 4.0))

    # 3. Halving the rate by skipping samples turns 6 kHz into 2 kHz.
    high_tone = tone(6_000, peak=0.3)
    skipped = high_tone[::2]
    filtered = keep_below(high_tone, 4_000)[::2]

    # 4. An 8 kHz phone line has no room for the hiss of an "s".
    ah, s = fake_ah(), fake_s()

    # 5. Nothing in the bytes says which rate they were recorded at.
    recorded_24k = tone(440, peak=0.12, rate=24_000)

    # 6. Lose one byte, and every sample is built from halves of two neighbours.
    raw = speech.tobytes()
    slipped = np.frombuffer(raw[1:-1], dtype="<i2")

    facts: dict[str, object] = {
        "1_bytes": {
            "3 s x 16000 samples/s x 2 bytes x 1 channel": 3 * RATE * 2 * 1,
            "actual_bytes": len(three_seconds.tobytes()),
        },
        "2_loudness_dbfs": {
            "barely_there": round(dbfs(quiet), 1),
            "comfortable": round(dbfs(speech), 1),
            "clipped": round(dbfs(clipped), 1),
            "clipped_samples_percent": round(100 * float(np.mean(np.abs(clipped) >= 32_767))),
        },
        "3_halving_the_rate_of_a_6000_hz_tone": {
            "skip_every_second_sample": {
                "you_hear_hz": loudest_hz(skipped, RATE // 2),
                "dbfs": round(dbfs(skipped), 1),
            },
            "filter_first_then_skip": {
                "you_hear_hz": None if not filtered.any() else loudest_hz(filtered, RATE // 2),
                "dbfs": round(dbfs(filtered), 1),
            },
        },
        "4_through_an_8000_hz_phone_line_dbfs": {
            "ah": {"before": round(dbfs(ah), 1), "after": round(dbfs(keep_below(ah, 4_000)), 1)},
            "s": {"before": round(dbfs(s), 1), "after": round(dbfs(keep_below(s, 4_000)), 1)},
        },
        "5_24000_hz_audio_played_as_16000_hz": {
            "one_second_lasts_s": round(len(recorded_24k) / RATE, 2),
            "a_440_hz_tone_becomes_hz": round(loudest_hz(recorded_24k, 24_000) * RATE / 24_000),
        },
        "6_one_byte_lost": {
            "before_dbfs": round(dbfs(speech), 1),
            "after_dbfs": round(dbfs(slipped), 1),
        },
    }
    word = np.concatenate([s, ah])
    signals = {
        "3-tone-6000hz": (high_tone, RATE),
        "3-tone-6000hz-every-second-sample": (skipped, RATE // 2),
        "4-s-ah": (word, RATE),
        "4-s-ah-on-the-phone": (keep_below(word, 4_000)[::2], RATE // 2),
        "5-tone-right-rate": (recorded_24k, 24_000),
        "5-tone-wrong-rate": (recorded_24k, RATE),
        "6-one-byte-lost": (slipped, RATE),
    }
    return facts, signals


def write_wavs(folder: Path, signals: dict[str, tuple[np.ndarray, int]]) -> list[str]:
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for name, (samples, rate) in signals.items():
        path = folder / f"{name}.wav"
        with wave.open(str(path), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(rate)
            wav.writeframes(samples.astype("<i2").tobytes())
        paths.append(str(path))
    return paths


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write-wavs", type=Path, metavar="DIR", help="save the signals")
    args = parser.parse_args()
    facts, signals = lab()
    if args.write_wavs:
        facts["wavs"] = write_wavs(args.write_wavs, signals)
    print(json.dumps(facts, indent=2))
