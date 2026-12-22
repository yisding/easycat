"""Benchmark ElevenLabs connection setup on the reply-critical path.

The deterministic harness models an 80 ms DNS/TLS/WebSocket handshake for
both supported transports. It performs no network calls or billed synthesis.

Run with::

    uv run python perf/bench_elevenlabs_connection_warmup.py
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator

from _connection_bench import (
    ScriptedTTSSocket,
    first_audio_ms,
    interleave,
    parse_args,
    print_comparison,
    print_header,
)

from easycat.tts.elevenlabs_tts import (
    ElevenLabsStreamMode,
    ElevenLabsTTS,
    ElevenLabsTTSConfig,
)


class _HTTPResponse:
    is_success = True

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    def raise_for_status(self) -> None:
        return None

    async def aiter_bytes(self, chunk_size: int = 4800) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        return None


class _HTTPStream:
    def __init__(self, client: _HTTPClient) -> None:
        self._client = client
        self._response = _HTTPResponse([b"\x00\x00" * 240])

    async def __aenter__(self) -> _HTTPResponse:
        await self._client.connect_if_needed()
        return self._response

    async def __aexit__(self, *_args) -> None:
        await self._response.aclose()


class _HTTPClient:
    def __init__(self, *, connect_delay_s: float) -> None:
        self._connect_delay_s = connect_delay_s
        self._connected = False

    async def connect_if_needed(self) -> None:
        if not self._connected:
            await asyncio.sleep(self._connect_delay_s)
            self._connected = True

    async def get(self, _url: str) -> _HTTPResponse:
        await self.connect_if_needed()
        return _HTTPResponse([])

    def stream(self, *_args, **_kwargs) -> _HTTPStream:
        return _HTTPStream(self)

    async def aclose(self) -> None:
        self._connected = False


class _WSSocket(ScriptedTTSSocket):
    async def send(self, frame: str) -> None:
        message = json.loads(frame)
        if message.get("text") != "":
            return
        response = {"audio": base64.b64encode(b"\x00\x00" * 240).decode()}
        terminal = {"isFinal": True}
        if (context_id := message.get("context_id")) is not None:
            response["contextId"] = context_id
            terminal["contextId"] = context_id
        await self.put(response)
        await self.put(terminal)


async def _http_samples(samples: int, connect_delay_s: float) -> tuple[list[float], list[float]]:
    cold_samples: list[float] = []
    warm_samples: list[float] = []
    for _ in range(samples):
        cold = ElevenLabsTTS(
            ElevenLabsTTSConfig(
                api_key="benchmark",
                stream_mode=ElevenLabsStreamMode.HTTP,
            )
        )
        cold._client = _HTTPClient(connect_delay_s=connect_delay_s)  # type: ignore[assignment]
        cold_samples.append(await first_audio_ms(cold))
        await cold.close()

        warm = ElevenLabsTTS(
            ElevenLabsTTSConfig(
                api_key="benchmark",
                stream_mode=ElevenLabsStreamMode.HTTP,
            )
        )
        warm._client = _HTTPClient(connect_delay_s=connect_delay_s)  # type: ignore[assignment]
        await warm.warmup()
        warm_samples.append(await first_audio_ms(warm))
        await warm.close()
    return cold_samples, warm_samples


async def _websocket_samples(
    samples: int, connect_delay_s: float
) -> tuple[list[float], list[float]]:
    one_shot = ElevenLabsTTS(
        ElevenLabsTTSConfig(
            api_key="benchmark",
            stream_mode=ElevenLabsStreamMode.WEBSOCKET,
            persistent_ws=False,
        )
    )
    one_shot._make_ws = (  # type: ignore[method-assign]
        lambda _url, _hook: _WSSocket(connect_delay_s=connect_delay_s)
    )

    persistent = ElevenLabsTTS(ElevenLabsTTSConfig(api_key="benchmark"))
    socket = _WSSocket(connect_delay_s=connect_delay_s)
    persistent._build_multi_ws = lambda _hook: socket  # type: ignore[method-assign]
    return await interleave(
        one_shot, persistent, measure=first_audio_ms, close=ElevenLabsTTS.close, samples=samples
    )


async def main() -> None:
    args = parse_args()
    delay_s = args.connect_delay_ms / 1000.0
    http = await _http_samples(args.samples, delay_s)
    websocket = await _websocket_samples(args.samples, delay_s)
    print_header(args)
    for label, (baseline, optimized) in (
        ("HTTP first reply", http),
        ("WebSocket replies", websocket),
    ):
        print(label)
        print_comparison("baseline", baseline, "optimized", optimized, path="reply")


if __name__ == "__main__":
    asyncio.run(main())
