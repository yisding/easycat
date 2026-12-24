"""Which part of a word does speech recognition receive, with and without pre-roll?

Someone says "hello" into the chapter's real ``MiniTurnDetector``. Each character below
is one 20 ms microphone chunk: ``.`` is silence, a letter is that part of the word. The
VAD is EasyCat's own start-and-stop logic, fed ideal scores: 0 for silence and for the
first 80 ms of the breathy "h", 1 for the rest.

    uv run python docs/teaching/04-vad-preroll/preroll_probe.py
"""

from __future__ import annotations

import asyncio
import json

from main import PREROLL_FRAMES, MiniTurnDetector

from easycat.events import VADStartSpeaking
from easycat.vad._base import _VADBase

FRAME_MS = 20
SOFT_FRAMES = 4
MICROPHONE = "." * 30 + "hhhhhh" + "eeeeeeee" + "llllll" + "oooooooooooo" + "." * 32


class IdealVAD(_VADBase):
    """EasyCat's debounce (250 ms to start, 500 ms to stop) with perfect scores."""

    def __init__(self) -> None:
        super().__init__()
        self.configure(min_speech_duration_ms=250, min_silence_duration_ms=500)
        self.started_at: int | None = None
        self._frames = 0

    async def process(self, letter: str):
        voiced = letter != "." and self._frames >= MICROPHONE.index("h") + SOFT_FRAMES
        self._frames += 1
        now = self._advance_audio_time(FRAME_MS, 1000)
        for event in self._evaluate_speech(1.0 if voiced else 0.0, now):
            if isinstance(event, VADStartSpeaking):
                self.started_at = self._frames
            yield event


async def heard(preroll_frames: int) -> tuple[str, int]:
    """Return the chunks STT receives, in place, and when the VAD said "started"."""

    async def microphone():
        for letter in MICROPHONE:
            yield letter

    vad = IdealVAD()
    detector = MiniTurnDetector(vad, preroll_frames=preroll_frames)
    received = "".join(
        [chunk async for tag, chunk in detector.frames(microphone()) if tag == "frame"]
    )
    # Everything STT gets is one unbroken stretch, so pad the front to line it up.
    begins = vad.started_at - 1 - min(preroll_frames, vad.started_at - 1)
    return " " * begins + received, vad.started_at


async def probe() -> dict[str, object]:
    word_starts = MICROPHONE.index("h")
    rows: dict[str, object] = {"microphone": MICROPHONE}
    for name, frames in (("no_preroll", 0), ("300_ms", 15), ("460_ms", PREROLL_FRAMES)):
        rows[name], started_at = await heard(frames)
    rows["vad_sure_after_ms"] = (started_at - word_starts) * FRAME_MS
    return rows


if __name__ == "__main__":
    # One JSON document, padded so that the rows line up under each other.
    rows = asyncio.run(probe())
    body = ",\n".join(f"  {json.dumps(k) + ':':<21}{json.dumps(v)}" for k, v in rows.items())
    print("{\n" + body + "\n}")
