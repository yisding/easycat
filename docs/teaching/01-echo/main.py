"""Chapter 1 — Echo.

Mic → speaker, continuously, through EasyCat's ``Transport`` protocol.
Runs until Ctrl-C.

Dependency:
    uv sync --extra local --group dev

Run, with headphones on:
    uv run python docs/teaching/01-echo/main.py
    uv run python docs/teaching/01-echo/main.py --delay-ms 500
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import logging
from collections.abc import AsyncIterator

from easycat.audio import AudioChunk
from easycat.transports import LocalTransportConfig
from easycat.transports.local import LocalTransport


async def echo(transport, delay_ms: float = 0) -> tuple[int, int]:
    """Send every chunk that comes from the microphone to the speaker.

    ``receive_audio()`` hands over a chunk as soon as the microphone has
    filled one, and lets everything else run while it waits.
    ``send_audio()`` puts a chunk in line for the speaker and returns at
    once. It answers ``False`` if the line was full and audio was dropped.
    """
    audio = transport.receive_audio()
    if delay_ms:
        audio = delayed(audio, delay_ms)

    accepted = dropped = 0
    async for chunk in audio:
        if await transport.send_audio(chunk):
            accepted += 1
        else:
            dropped += 1
    return accepted, dropped


async def delayed(audio: AsyncIterator[AudioChunk], delay_ms: float) -> AsyncIterator[AudioChunk]:
    """Hold each chunk back until ``delay_ms`` of newer audio has arrived."""
    held: collections.deque[AudioChunk] = collections.deque()
    async for chunk in audio:
        held.append(chunk)
        if sum(waiting.duration_ms for waiting in held) > delay_ms:
            yield held.popleft()


async def watch_queue(transport: LocalTransport) -> None:
    """Once a second, print how much audio is in line for the speaker."""
    while True:
        await asyncio.sleep(1)
        print(f"  {transport.pending_playout_ms():4.0f} ms of audio is waiting for the speaker")


async def main(delay_ms: float) -> None:
    print("Wear headphones. On speakers, the echo feeds itself and howls.")
    transport = LocalTransport(LocalTransportConfig())
    await transport.connect()
    print("Echoing mic to speakers. Ctrl-C to stop.")
    watcher = asyncio.create_task(watch_queue(transport))
    try:
        accepted, dropped = await echo(transport, delay_ms)
        print(f"Echo stream ended: accepted={accepted}, dropped={dropped}")
    finally:
        watcher.cancel()
        await transport.disconnect()


if __name__ == "__main__":
    logging.basicConfig()  # EasyCat keeps its warnings to itself unless logging is set up
    parser = argparse.ArgumentParser(description="Echo the microphone to the speaker.")
    parser.add_argument("--delay-ms", type=float, default=0, help="extra delay before playback")
    try:
        asyncio.run(main(parser.parse_args().delay_ms))
    except KeyboardInterrupt:
        pass
