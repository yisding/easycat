"""Benchmark Deepgram TTS connection setup on the reply-critical path.

This deterministic harness models an 80 ms DNS/TLS/WebSocket handshake and
compares the explicit one-shot path with EasyCat's warmed persistent socket.
It performs no network calls or billed synthesis.

Run with::

    uv run python perf/bench_deepgram_connection_reuse.py
"""

from __future__ import annotations

import asyncio

from _connection_bench import (
    first_audio_ms,
    interleave,
    parse_args,
    print_comparison,
    print_header,
)
from _deepgram_socket import QueueDeepgramSocket

from easycat.tts.deepgram_tts import DeepgramTTS, DeepgramTTSConfig


async def _run(samples: int, connect_delay_s: float) -> tuple[list[float], list[float]]:
    one_shot = DeepgramTTS(DeepgramTTSConfig(api_key="benchmark", persistent_ws=False))
    one_shot._create_ws = lambda: QueueDeepgramSocket(  # type: ignore[method-assign]
        connect_delay_s=connect_delay_s
    )
    persistent = DeepgramTTS(DeepgramTTSConfig(api_key="benchmark"))
    socket = QueueDeepgramSocket(connect_delay_s=connect_delay_s)
    persistent._create_ws = lambda: socket  # type: ignore[method-assign]
    return await interleave(
        one_shot, persistent, measure=first_audio_ms, close=DeepgramTTS.close, samples=samples
    )


async def main() -> None:
    args = parse_args()
    one_shot, persistent = await _run(args.samples, args.connect_delay_ms / 1000.0)
    print_header(args)
    print_comparison("one-shot", one_shot, "warmed persistent", persistent, path="reply")


if __name__ == "__main__":
    asyncio.run(main())
