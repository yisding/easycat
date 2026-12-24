"""Chapter 2 — print the picture of sound that a speech recognizer looks at.

Every 10 ms, the last 25 ms of audio are split into frequency bands. The
picture has one column per step in time and one row per band, high sounds at
the top. Darker characters mean more energy.

    uv run python docs/teaching/02-transcribe/sound_picture.py

That draws a made-up "s", "ah", pause, "s", and needs no microphone. To draw
two seconds of your own voice:

    uv run python docs/teaching/02-transcribe/sound_picture.py --record
"""

from __future__ import annotations

import argparse
import itertools
import math

import numpy as np

RATE = 16_000
WINDOW = RATE * 25 // 1000  # 25 ms
STEP = RATE * 10 // 1000  # 10 ms
SHADES = " .:-=+*#%@"
# Bands get wider towards the top, roughly the way hearing does.
EDGES_HZ = (100, 250, 400, 600, 800, 1100, 1400, 1900, 2500, 3300, 4300, 5600, 8000)


def made_up_word() -> np.ndarray:
    """150 ms of hiss, 250 ms of buzz, a 100 ms pause, 150 ms of hiss."""
    spectrum = np.fft.rfft(np.random.default_rng(seed=0).normal(size=RATE))
    spectrum[np.fft.rfftfreq(RATE, 1 / RATE) < 4_500] = 0
    hiss = np.fft.irfft(spectrum, RATE) * 0.05

    t = np.arange(RATE) / RATE
    buzz = np.zeros(RATE)
    for hz in range(120, 4_000, 120):  # a 120 Hz voice and its multiples
        strength = sum(math.exp(-(((hz - peak) / 200) ** 2)) for peak in (700, 1_200))
        buzz += (strength + 0.01) * np.sin(2 * math.pi * hz * t) * 0.1

    ms = RATE // 1000
    parts = (hiss[: 150 * ms], buzz[: 250 * ms], np.zeros(100 * ms), hiss[: 150 * ms])
    return np.concatenate(parts)


def record(seconds: int = 2) -> np.ndarray:
    import sounddevice as sd  # only needed here, so the default run needs no audio device

    print(f"Recording {seconds}s... speak now.")
    samples = sd.rec(seconds * RATE, samplerate=RATE, channels=1, dtype="float32")
    sd.wait()
    return samples[:, 0].astype(np.float64)


def picture(samples: np.ndarray, *, step: int = STEP) -> list[str]:
    """One text row per frequency band, highest band first."""
    starts = range(0, len(samples) - WINDOW + 1, step)
    windows = np.stack([samples[start : start + WINDOW] for start in starts])
    # Fade each window in and out, then ask how much of each frequency is in it.
    energy = np.abs(np.fft.rfft(windows * np.hanning(WINDOW), n=1024)) ** 2
    hz = np.fft.rfftfreq(1024, 1 / RATE)
    bands = list(itertools.pairwise(EDGES_HZ))
    decibels = np.array(
        [
            10 * np.log10(energy[:, (hz >= low) & (hz < high)].mean(axis=1) + 1e-9)
            for low, high in bands
        ]
    )
    # Spread the loudest 45 dB over the characters. Anything quieter is blank.
    shade = np.clip((decibels - decibels.max() + 45) / 45, 0, 0.999) * len(SHADES)
    return [
        f"{low:>5}-{high:<4} Hz |{''.join(SHADES[level] for level in row)}|"
        for (low, high), row in reversed(list(zip(bands, shade.astype(int), strict=True)))
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description="Draw a spectrogram with text characters.")
    parser.add_argument("--record", action="store_true", help="draw 2 s from the microphone")
    if parser.parse_args().record:
        print("\n".join(picture(record(), step=2 * STEP)))
        print("one column = 20 ms")
        return
    print("\n".join(picture(made_up_word())))
    parts = "s".center(14) + "ah".center(25) + "pause".center(9) + "s".center(15)
    print(f"{'':13} |{parts}|")
    print("one column = 10 ms")


if __name__ == "__main__":
    main()
