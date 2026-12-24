"""Chapter 2 — batch transcription.

Record 5 seconds, upload the whole recording, print the text, and print how
long after your last sound it was ready. Writes a debug bundle to ``runs/``.

Dependencies:
    uv sync --extra quickstart --group dev
    export OPENAI_API_KEY=...
    uv run easycat doctor
    uv run easycat doctor --env-file .env         # if keys live in .env
    uv run easycat doctor --env-file .env --json  # for parseable checks
    Add `--env-file .env` after `uv run` on script commands if keys live in `.env`.

Run:
    uv run python docs/teaching/02-transcribe/batch.py
"""

from __future__ import annotations

import asyncio
import math
import os
import tempfile
import time
import types
import wave
from pathlib import Path

import numpy as np
import sounddevice as sd

from easycat.bundles.export import export_debug_bundle
from easycat.journal import InMemoryRingBuffer, JournalRecordKind
from easycat.recipes import transcribe_file

SAMPLE_RATE = 16_000
DURATION_S = 5
QUIET_DBFS = -40.0  # anything louder counts as your voice
RUNS_DIR = Path(__file__).parent / "runs"
SESSION_ID = f"ch02-batch-{int(time.time())}"


def quiet_tail_ms(samples: np.ndarray) -> float:
    """How long the recording goes on after the last loud 20 ms."""
    size = SAMPLE_RATE // 50
    blocks = samples[: len(samples) // size * size].reshape(-1, size).astype(np.float64)
    rms = np.sqrt(np.mean(blocks**2, axis=1))
    loud = np.flatnonzero(rms > 32_768 * math.pow(10, QUIET_DBFS / 20))
    return 0.0 if loud.size == 0 else (len(blocks) - 1 - int(loud[-1])) * 20.0


def record_wav(path: Path) -> float:
    """Record to ``path`` and return the milliseconds of quiet at the end."""
    print(f"Recording {DURATION_S}s at {SAMPLE_RATE} Hz... speak now.")
    samples = sd.rec(
        frames=DURATION_S * SAMPLE_RATE,
        samplerate=SAMPLE_RATE,
        channels=1,
        dtype="int16",
    )
    sd.wait()
    # The header is the label raw bytes do not have: rate, channels, width.
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(samples.tobytes())
    return quiet_tail_ms(samples[:, 0])


async def main() -> None:
    if not os.getenv("OPENAI_API_KEY"):
        raise SystemExit("Set OPENAI_API_KEY in your environment first.")

    journal = InMemoryRingBuffer(capacity=10_000)

    # The recording lives in a temporary directory, so your voice is deleted
    # from disk again even if the upload fails or you press Ctrl-C.
    with tempfile.TemporaryDirectory(prefix="easycat-ch02-") as directory:
        wav_path = Path(directory) / "ch02-batch.wav"
        tail_ms = record_wav(wav_path)
        journal.append(
            kind=JournalRecordKind.EVENT,
            name="recording.complete",
            session_id=SESSION_ID,
            data={
                "duration_s": DURATION_S,
                "filename": wav_path.name,
                "retention": "temporary",
            },
        )

        print("Transcribing...")
        request_start = time.monotonic()
        transcript = await transcribe_file(wav_path)
        request_ms = (time.monotonic() - request_start) * 1000

    journal.append(
        kind=JournalRecordKind.EVENT,
        name="recording.cleaned",
        session_id=SESSION_ID,
        data={"deleted": not wav_path.exists(), "filename": wav_path.name},
    )

    journal.append(
        kind=JournalRecordKind.EVENT,
        name="stt.final",
        session_id=SESSION_ID,
        data={
            "stage": "stt",
            "event_type": "final",
            "text": transcript,
            "request_elapsed_ms": request_ms,
            "last_sound_to_text_ms": tail_ms + request_ms,
        },
    )

    print(f"\n{transcript or '<nothing recognized>'}")
    print(f"Text ready {tail_ms + request_ms:.0f} ms after you stopped speaking.")
    print(f"  {tail_ms:.0f} ms of that passed before the recording ended.")
    print(f"  {request_ms:.0f} ms went on the upload and the transcription.")

    RUNS_DIR.mkdir(exist_ok=True)
    bundle_path = RUNS_DIR / f"{SESSION_ID}.bundle"
    # export_debug_bundle only needs an object with a ``journal``.
    export_debug_bundle(types.SimpleNamespace(journal=journal), bundle_path, overwrite=True)
    print(f"\nWrote bundle → {bundle_path}")


if __name__ == "__main__":
    asyncio.run(main())
