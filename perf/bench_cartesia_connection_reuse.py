"""Benchmark Cartesia connection setup on the reply-critical path.

This deterministic harness models an 80 ms DNS/TLS/WebSocket handshake and
compares the explicit one-shot path with EasyCat's default warmed persistent
socket. It performs no network calls or billed synthesis.

Run with::

    uv run python perf/bench_cartesia_connection_reuse.py
"""

from __future__ import annotations

import asyncio
import base64
import json

from _connection_bench import (
    ScriptedTTSSocket,
    first_audio_ms,
    interleave,
    parse_args,
    print_comparison,
    print_header,
)

from easycat.tts.cartesia_tts import CartesiaTTS, CartesiaTTSConfig


class _Socket(ScriptedTTSSocket):
    async def send(self, frame: str) -> None:
        request = json.loads(frame)
        if "transcript" not in request:
            return
        await self.put(
            {
                "type": "chunk",
                "context_id": request["context_id"],
                "data": base64.b64encode(b"\x00\x00" * 240).decode(),
                "done": True,
            }
        )


async def _run(samples: int, connect_delay_s: float) -> tuple[list[float], list[float]]:
    one_shot = CartesiaTTS(CartesiaTTSConfig(api_key="benchmark", persistent_ws=False))
    one_shot._create_ws = lambda: _Socket(  # type: ignore[method-assign]
        connect_delay_s=connect_delay_s
    )
    persistent = CartesiaTTS(CartesiaTTSConfig(api_key="benchmark"))
    socket = _Socket(connect_delay_s=connect_delay_s)
    persistent._build_ws = lambda _hook: socket  # type: ignore[method-assign]
    return await interleave(
        one_shot, persistent, measure=first_audio_ms, close=CartesiaTTS.close, samples=samples
    )


async def main() -> None:
    args = parse_args()
    one_shot, persistent = await _run(args.samples, args.connect_delay_ms / 1000.0)
    print_header(args)
    print_comparison("one-shot", one_shot, "warmed persistent", persistent, path="reply")


if __name__ == "__main__":
    asyncio.run(main())
