"""Talk to the endpoint detector alone. No keys: only a microphone and the model.

Nothing is transcribed and nothing leaves your computer. Each time you pause, the model
says how sure it is that you have finished.

    uv run python docs/teaching/08-smart-turn/listen.py

Dependencies:
    uv sync --extra quickstart --group dev
"""

from __future__ import annotations

import asyncio
import importlib
import time

from easycat import LocalTransportConfig
from easycat.audio_format import PCM16_MONO_24K
from easycat.runtime.capabilities import close_if_supported
from easycat.transports.local import LocalTransport
from easycat.vad import VADConfig
from easycat.vad.factory import create_vad

chapter = importlib.import_module("main")


async def report_turns(detector, audio) -> None:
    """Print every decision. The detector itself prints the model's verdicts."""
    async for tag, value in detector.frames(audio):
        if tag == "speech_started":
            print("you are talking")
        elif tag == "speech_ended":
            waited_ms = (time.monotonic() - value) * 1000
            print(f"  turn over, {waited_ms:.0f} ms after your last sound\n")


async def main() -> None:
    smart_turn = await chapter.load_smart_turn()
    vad = create_vad(VADConfig(min_silence_duration_ms=chapter.SMART_EARLY_SILENCE_MS))
    detector = chapter.MiniTurnDetector(
        vad, silence_wait_ms=chapter.SMART_EARLY_SILENCE_MS, smart_turn=smart_turn
    )
    transport = LocalTransport(LocalTransportConfig(audio_format=PCM16_MONO_24K))
    await transport.connect()
    print("Say something, pause, go on. Ctrl-C to stop.\n")
    try:
        await report_turns(detector, transport.receive_audio())
    finally:
        await transport.disconnect()
        await close_if_supported(vad)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
