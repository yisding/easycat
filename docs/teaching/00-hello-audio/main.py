"""Chapter 0 — Hello, Audio.

Record 3 seconds from the microphone, print what the numbers say, then
play the recording back four ways: as it is, the way a phone would carry
it, with the wrong sample rate, and in chunks of three sizes.

Dependency:
    uv sync --extra local --group dev

Run:
    uv run python docs/teaching/00-hello-audio/main.py
"""

from __future__ import annotations

import time

import numpy as np
import sounddevice as sd
from pcm_lab import FULL_SCALE, dbfs, keep_below

SAMPLE_RATE = 16_000
DURATION_S = 3
CHANNELS = 1
DTYPE = np.int16


def record(seconds: int) -> np.ndarray:
    """Block for `seconds` while capturing mono int16 at 16 kHz."""
    print(f"Recording {seconds}s... speak now.")
    samples = sd.rec(
        frames=seconds * SAMPLE_RATE,
        samplerate=SAMPLE_RATE,
        channels=CHANNELS,
        dtype="int16",
    )
    sd.wait()
    return samples[:, 0]  # drop the channel dim; we're mono


def explain(samples: np.ndarray) -> None:
    """Print the byte count and the loudness of a recording."""
    buffer = samples.tobytes()
    width = np.dtype(DTYPE).itemsize
    predicted = DURATION_S * SAMPLE_RATE * width * CHANNELS
    print(
        f"  Math:     {DURATION_S} s × {SAMPLE_RATE} samples/s × {width} bytes/sample "
        f"× {CHANNELS} channel = {predicted} B"
    )
    print(f"  Actual:   {len(buffer)} B")

    # Skip the first half second: most people have not started talking yet.
    middle = samples[SAMPLE_RATE // 2 :]
    print(f"  10 samples in a row: {middle[:10].tolist()}")

    peak = int(np.abs(samples.astype(np.int32)).max())
    clipped = "  <- clipped, move back" if peak >= FULL_SCALE - 1 else ""
    print(f"  Peak:     {peak} of {FULL_SCALE}{clipped}")
    print(f"  Loudness: {dbfs(samples):.1f} dBFS on average over the recording")
    # Loudest and quietest 20 ms: roughly your voice and your room.
    blocks = samples[: len(samples) // 320 * 320].reshape(-1, 320)
    levels = sorted(dbfs(block) for block in blocks)
    print(f"  Loudest 20 ms: {levels[-1]:.1f} dBFS   Quietest 20 ms: {levels[0]:.1f} dBFS")


def play_one_shot(samples: np.ndarray, sample_rate: int = SAMPLE_RATE) -> None:
    """Play the whole buffer in a single blocking call."""
    sd.play(samples, sample_rate)
    sd.wait()


def play_chunked(samples: np.ndarray, chunk_ms: int) -> None:
    """Play the recording as if it were arriving live, one chunk at a time.

    A live source has to collect a whole chunk before it can pass it on.
    This recording is already complete, so the wait is simulated by
    sleeping for one chunk before the first write.

    ``latency="low"`` and a matching ``blocksize`` ask the sound driver
    not to add a large buffer of its own, which would hide the difference
    between a 10 ms and a 200 ms chunk.
    """
    chunk_samples = SAMPLE_RATE * chunk_ms // 1000
    requested_at = time.monotonic()
    print(f"  chunk_ms={chunk_ms:>4}  collecting first chunk...", flush=True)
    time.sleep(chunk_ms / 1000)

    # The context manager starts the stream, and closes it even on Ctrl-C.
    with sd.OutputStream(
        samplerate=SAMPLE_RATE,
        channels=CHANNELS,
        dtype="int16",
        blocksize=chunk_samples,
        latency="low",
    ) as stream:
        first_chunk = samples[:chunk_samples].reshape(-1, CHANNELS)
        stream.write(first_chunk)
        first_write_return = time.monotonic()
        for offset in range(chunk_samples, len(samples), chunk_samples):
            block = samples[offset : offset + chunk_samples].reshape(-1, CHANNELS)
            stream.write(block)

    # The driver has accepted the first chunk by now. The speaker is a
    # little later still, so trust your ears over this number.
    print(
        "    "
        f"time-to-first-write-return={1000 * (first_write_return - requested_at):6.1f}ms  "
        f"total={time.monotonic() - requested_at:.2f}s"
    )


def main() -> None:
    samples = record(DURATION_S)

    print("\nWhat you recorded:")
    explain(samples)

    print("\nPlayback, as recorded")
    play_one_shot(samples)

    print("Playback, with everything above 4 kHz removed (an 8 kHz phone line)")
    play_one_shot(keep_below(samples, 4_000))

    print("Playback, with the same bytes labelled 24 kHz")
    play_one_shot(samples, 24_000)

    print("\nPlayback, in live-sized chunks:")
    for chunk_ms in (10, 50, 200):
        play_chunked(samples, chunk_ms)


if __name__ == "__main__":
    main()
