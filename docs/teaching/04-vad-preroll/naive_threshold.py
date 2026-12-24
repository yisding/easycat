"""Chapter 4, first attempt: "if it is loud, it is speech."

Measures the loudness (RMS, chapter 0) of every 20 ms microphone chunk and calls
anything above a fixed threshold speech. It never calls STT or TTS, so it costs
nothing to run. Try to fool it: it is easy.

    uv run python docs/teaching/04-vad-preroll/naive_threshold.py
    uv run python docs/teaching/04-vad-preroll/naive_threshold.py --threshold 0.01

Every decision goes into the journal as a ``naive_vad.classify`` record with the
loudness, the threshold and the verdict.

Dependencies:
    uv sync --extra quickstart --group dev
"""

from __future__ import annotations

import argparse
import asyncio
import math
import struct
import time
import types
from pathlib import Path

from easycat import LocalTransportConfig
from easycat.audio.format import PCM16_MONO_24K
from easycat.bundles.export import export_debug_bundle
from easycat.journal import InMemoryRingBuffer, JournalRecordKind
from easycat.transports.local import LocalTransport

RUNS_DIR = Path(__file__).parent / "runs"


def rms_energy(pcm16_bytes: bytes) -> float:
    """Root-mean-square of a PCM16 mono buffer, normalised to [0, 1]."""
    if not pcm16_bytes:
        return 0.0
    samples = struct.unpack(f"<{len(pcm16_bytes) // 2}h", pcm16_bytes)
    mean_sq = sum(s * s for s in samples) / len(samples)
    return math.sqrt(mean_sq) / 32768.0


async def classify_loop(transport, journal, session_id: str, threshold: float) -> None:
    """Classify each chunk as speech / not-speech, journal every decision."""
    last_state = "idle"
    fire_count = 0

    async for chunk in transport.receive_audio():
        energy = rms_energy(chunk.data)
        is_speech = energy > threshold
        new_state = "speech" if is_speech else "idle"

        journal.append(
            kind=JournalRecordKind.EVENT,
            name="naive_vad.classify",
            session_id=session_id,
            data={
                "stage": "vad",
                "t_ms": time.monotonic() * 1000,
                "rms": round(energy, 4),
                "threshold": threshold,
                "decision": new_state,
            },
        )

        if new_state != last_state:
            if new_state == "speech":
                fire_count += 1
                print(f"  speech-on  (rms={energy:.3f})  ← start #{fire_count}")
            else:
                print(f"  speech-off (rms={energy:.3f})")
            last_state = new_state


def write_bundle(journal: InMemoryRingBuffer, session_id: str) -> None:
    """Save the journal. Called from ``finally``: a failed run is the one to read."""
    RUNS_DIR.mkdir(exist_ok=True)
    path = RUNS_DIR / f"{session_id}.bundle"
    export_debug_bundle(types.SimpleNamespace(journal=journal), path, overwrite=True)
    print(f"\nWrote bundle → {path}")


async def main() -> None:
    ap = argparse.ArgumentParser(description="Call every loud chunk speech.")
    ap.add_argument(
        "--threshold",
        type=float,
        default=0.05,
        help="RMS above this counts as speech, on a 0 to 1 scale (default: %(default)s).",
    )
    args = ap.parse_args()

    session_id = f"ch04-naive-threshold-{int(time.time())}"
    journal = InMemoryRingBuffer(capacity=20_000)
    transport = LocalTransport(LocalTransportConfig(audio_format=PCM16_MONO_24K))

    print(f"Anything louder than rms={args.threshold} is speech. Try each of these:")
    print("  - Say 'hello' once.        How many starts do you get?")
    print("  - Whisper it.              Does it start at all?")
    print("  - Type, or tap the desk.   How many starts?")
    print("  - Turn on a fan.           Does it ever stop?")
    print("Ctrl-C to quit.\n")

    try:
        await transport.connect()
        await classify_loop(transport, journal, session_id, args.threshold)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await transport.disconnect()
        write_bundle(journal, session_id)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
