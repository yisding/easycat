"""Benchmark Deepgram STT connection setup on the turn-critical path.

The deterministic harness models an 80 ms DNS/TCP/TLS/WebSocket handshake.
It performs no network calls and sends no provider-billed audio.

Run with::

    uv run python perf/bench_deepgram_stt_connection_reuse.py
"""

from __future__ import annotations

import asyncio
import json
from functools import partial

from _connection_bench import (
    ScriptedSTTSocket,
    interleave,
    parse_args,
    print_comparison,
    print_header,
    turn_to_final_ms,
)

from easycat.stt.deepgram_provider import DeepgramSTT, DeepgramSTTConfig

_FINAL_RESULT = {
    "type": "Results",
    "channel": {"alternatives": [{"transcript": "benchmark transcript", "confidence": 1.0}]},
    "is_final": True,
    "from_finalize": True,
}


class _Socket(ScriptedSTTSocket):
    async def send(self, data: bytes | str) -> None:
        if not isinstance(data, str):
            return
        message_type = json.loads(data).get("type")
        if message_type in {"Finalize", "CloseStream"}:
            await self.put(_FINAL_RESULT)
        if message_type == "CloseStream":
            await self.end()


async def _run(samples: int, connect_delay_s: float) -> tuple[list[float], list[float]]:
    connect = _Socket.connector(connect_delay_s)
    return await interleave(
        DeepgramSTT(
            DeepgramSTTConfig(api_key="benchmark", persistent_ws=False, ws_connect=connect)
        ),
        DeepgramSTT(DeepgramSTTConfig(api_key="benchmark", ws_connect=connect)),
        measure=partial(turn_to_final_ms, audio_samples=320),
        close=DeepgramSTT.aclose,
        samples=samples,
    )


async def main() -> None:
    args = parse_args()
    one_shot, persistent = await _run(args.samples, args.connect_delay_ms / 1000.0)
    print_header(args)
    print_comparison("one-shot", one_shot, "persistent", persistent, path="turn")


if __name__ == "__main__":
    asyncio.run(main())
