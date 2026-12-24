"""Chapter 10, the wrong version: the canceller hears about the audio at the wrong time.

    uv run python docs/teaching/10-cleaning-signal/wrong_order.py --mode early-reference
    uv run python docs/teaching/10-cleaning-signal/wrong_order.py --mode no-reference

Everything else is ``main.py``: same echo canceller, same VAD, same bot. Only the
reference signal differs, the copy of the bot's voice that the canceller subtracts.

``early-reference`` is the mistake that looks right. It hands the canceller each
piece of audio when it is *sent* to the speaker. But sent audio waits in a queue,
here for up to two seconds, so the canceller looks for an echo that is not in the
microphone yet and has given up on it by the time it arrives.

``no-reference`` forgets to hand over anything.

Use a loudspeaker, at low volume, and ask for something long. The program reports
that echo cancellation is on, and the bot interrupts itself anyway.

Dependencies:
    uv sync --extra quickstart --extra deepgram --group dev
    export OPENAI_API_KEY=...
    export DEEPGRAM_API_KEY=...
    uv run easycat doctor
    uv run easycat doctor --env-file .env         # if keys live in .env
    uv run easycat doctor --env-file .env --json  # for parseable checks
    Add `--env-file .env` after `uv run` on script commands if keys live in `.env`.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import sys
from pathlib import Path

from easycat.audio_format import AudioChunk
from easycat.transports.local import LocalTransport


class EarlyReferenceTransport(LocalTransport):
    """Reports audio as played at the moment it is only queued."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._just_sent: list[AudioChunk] = []

    async def send_audio(self, chunk: AudioChunk) -> bool:
        accepted = await super().send_audio(chunk)
        if accepted:
            self._just_sent.append(chunk)
        return accepted

    def drain_aec_reference_frames(self) -> list[AudioChunk]:
        frames, self._just_sent = self._just_sent, []
        return frames


class NoReferenceTransport(LocalTransport):
    """Never says what it played."""

    def drain_aec_reference_frames(self) -> list[AudioChunk]:
        return []


MODES = {"early-reference": EarlyReferenceTransport, "no-reference": NoReferenceTransport}


def load_main():
    """Import ``main.py`` from this folder, wherever this file is run from."""
    name = "teaching_ch10_main"
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name("main.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="main.py with a faulty reference signal.")
    parser.add_argument("--mode", choices=tuple(MODES), required=True)
    transport_type = MODES[parser.parse_args().mode]
    try:
        asyncio.run(load_main().main(aec_flag="on", nr_flag="off", transport_type=transport_type))
    except KeyboardInterrupt:
        pass
