"""Benchmark OpenAI Realtime STT connection setup on the turn-critical path.

The deterministic harness models an 80 ms DNS/TCP/TLS/WebSocket handshake.
It performs no network calls and sends no provider-billed audio.

Run with::

    uv run python perf/bench_openai_realtime_stt_connection_reuse.py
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

from easycat.stt.openai_realtime_provider import (
    OpenAIRealtimeSTT,
    OpenAIRealtimeSTTConfig,
)


class _Socket(ScriptedSTTSocket):
    def __init__(self) -> None:
        super().__init__()
        self._commit_count = 0

    async def send(self, data: str | bytes) -> None:
        if not isinstance(data, str):
            return
        message_type = json.loads(data).get("type")
        if message_type == "session.update":
            await self.put({"type": "transcription_session.updated", "session": {}})
        elif message_type == "input_audio_buffer.commit":
            self._commit_count += 1
            item_id = f"item-{self._commit_count}"
            await self.put({"type": "input_audio_buffer.committed", "item_id": item_id})
            await self.put(
                {
                    "type": "conversation.item.input_audio_transcription.completed",
                    "item_id": item_id,
                    "transcript": "benchmark transcript",
                }
            )
        await asyncio.sleep(0)


async def _run(samples: int, connect_delay_s: float) -> tuple[list[float], list[float]]:
    connect = _Socket.connector(connect_delay_s)
    return await interleave(
        OpenAIRealtimeSTT(
            OpenAIRealtimeSTTConfig(api_key="benchmark", persistent_ws=False, ws_connect=connect)
        ),
        OpenAIRealtimeSTT(OpenAIRealtimeSTTConfig(api_key="benchmark", ws_connect=connect)),
        measure=partial(turn_to_final_ms, audio_samples=2400),
        close=OpenAIRealtimeSTT.aclose,
        samples=samples,
    )


async def main() -> None:
    args = parse_args()
    one_shot, persistent = await _run(args.samples, args.connect_delay_ms / 1000.0)
    print_header(args)
    print_comparison("one-shot", one_shot, "persistent", persistent, path="turn")


if __name__ == "__main__":
    asyncio.run(main())
