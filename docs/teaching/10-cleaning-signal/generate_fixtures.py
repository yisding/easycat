"""Chapter 10: build the recordings that ``replay.py`` cleans.

    uv run python docs/teaching/10-cleaning-signal/generate_fixtures.py

Two clean voices are checked in, both made with the open-source Flite synthesiser:
the bot (``speakerphone_loop.ref.wav``) and the user (``user_alone.wav``). This
script puts them into a pretend room and writes what a microphone there would pick
up. Because the room is made here, we know exactly what the right answer is.

- ``speakerphone_loop.mic.wav``: the bot's voice as it comes back to the microphone, 30 ms
  late and about 17 dB quieter, plus a user who starts talking over it at 4.5 s.
- ``noisy_alone.wav``: a fan, and the same user talking next to it from 1.0 s.

The script needs only numpy. It is deterministic, so running it again changes nothing.
"""

from __future__ import annotations

import wave
from pathlib import Path

import numpy as np

SAMPLE_RATE = 16_000
RECORDINGS = Path(__file__).parent / "recordings"
USER_STARTS_S = 4.5


def read_wav(name: str) -> np.ndarray:
    with wave.open(str(RECORDINGS / name), "rb") as wav:
        assert wav.getframerate() == SAMPLE_RATE
        samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2")
    return samples / 32768


def write_wav(name: str, samples: np.ndarray) -> None:
    with wave.open(str(RECORDINGS / name), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes((np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes())


def room(rng: np.random.Generator) -> np.ndarray:
    """What the room does to a single click: one entry per sample of delay.

    Nothing for 30 ms (most of it stands for buffers in the sound hardware, sound itself
    needs 3 ms for a metre), then the direct sound, then a fading tail of reflections.
    """
    response = np.zeros(SAMPLE_RATE // 10)
    direct = SAMPLE_RATE * 30 // 1000
    tail = np.arange(len(response) - direct)
    response[direct:] = rng.normal(0, 0.015, len(tail)) * np.exp(-tail / (0.012 * SAMPLE_RATE))
    response[direct] = 0.12
    return response


def main() -> None:
    rng = np.random.default_rng(5)
    bot = read_wav("speakerphone_loop.ref.wav")
    user = read_wav("user_alone.wav")

    # Every sample the speaker plays starts its own copy of the room response, and
    # the microphone hears the sum. That sum is called a convolution.
    echo = np.convolve(bot, room(rng))[: len(bot)]
    user_track = np.zeros(len(bot))
    start = int(USER_STARTS_S * SAMPLE_RATE)
    user_track[start : start + len(user)] = user[: len(bot) - start]
    hiss = rng.normal(0, 0.0005, len(bot))
    write_wav("speakerphone_loop.mic.wav", echo + user_track + hiss)

    # A fan: noise with most of its energy at low frequencies. One second of it on its
    # own, then the user, then a little more of it.
    rumble = np.convolve(rng.normal(0, 1, 5 * SAMPLE_RATE), np.ones(24) / 24, "same")
    noisy = 0.02 * rumble / np.sqrt(np.mean(rumble**2))
    noisy[SAMPLE_RATE : SAMPLE_RATE + len(user)] += user
    write_wav("noisy_alone.wav", noisy)
    print(f"Wrote speakerphone_loop.mic.wav and noisy_alone.wav to {RECORDINGS}")


if __name__ == "__main__":
    main()
