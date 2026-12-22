"""Shared harness for the one-shot versus warmed-connection benchmarks."""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, TypeVar

from easycat.audio_format import PCM16_MONO_16K, AudioChunk
from easycat.events import STTEventType


class ScriptedTTSSocket:
    """TTS WebSocket fake with a modeled handshake; subclasses answer ``send``."""

    def __init__(self, *, connect_delay_s: float) -> None:
        self._connect_delay_s = connect_delay_s
        self._queue: asyncio.Queue[str | None] = asyncio.Queue()

    async def connect(self) -> None:
        await asyncio.sleep(self._connect_delay_s)

    async def put(self, message: dict[str, Any]) -> None:
        await self._queue.put(json.dumps(message))

    async def recv_iter(self) -> AsyncIterator[str]:
        while (frame := await self._queue.get()) is not None:
            yield frame

    async def close(self) -> None:
        await self._queue.put(None)


class ScriptedSTTSocket:
    """STT WebSocket fake iterated for frames; subclasses answer ``send``."""

    def __init__(self) -> None:
        self.close_code: int | None = None
        self._queue: asyncio.Queue[str | None] = asyncio.Queue()

    @classmethod
    def connector(cls, connect_delay_s: float) -> Callable[..., Awaitable[ScriptedSTTSocket]]:
        """Return a ``ws_connect`` that models the handshake before each socket."""

        async def connect(_url: str, **_kwargs: Any) -> ScriptedSTTSocket:
            await asyncio.sleep(connect_delay_s)
            return cls()

        return connect

    async def put(self, message: dict[str, Any]) -> None:
        await self._queue.put(json.dumps(message))

    async def end(self) -> None:
        """End iteration once the queued frames are read."""
        await self._queue.put(None)

    async def close(self) -> None:
        if self.close_code is None:
            self.close_code = 1000
            await self.end()

    def __aiter__(self) -> ScriptedSTTSocket:
        return self

    async def __anext__(self) -> str:
        frame = await self._queue.get()
        if frame is None:
            raise StopAsyncIteration
        return frame


async def first_audio_ms(provider: Any) -> float:
    """Return the milliseconds from ``synthesize()`` to its first audio event."""
    started = time.perf_counter()
    elapsed_ms: float | None = None
    async for event in provider.synthesize("Latency benchmark."):
        if event.audio is not None and elapsed_ms is None:
            elapsed_ms = (time.perf_counter() - started) * 1000.0
    if elapsed_ms is None:
        raise RuntimeError("benchmark provider emitted no audio")
    return elapsed_ms


async def turn_to_final_ms(provider: Any, *, audio_samples: int) -> float:
    """Return the milliseconds from starting a turn to its first final transcript."""
    elapsed_ms: float | None = None
    started = time.perf_counter()

    async def collect() -> None:
        nonlocal elapsed_ms
        async for event in provider.events():
            if event.type is STTEventType.FINAL and elapsed_ms is None:
                elapsed_ms = (time.perf_counter() - started) * 1000.0

    await provider.start_stream()
    collector = asyncio.create_task(collect())
    await provider.send_audio(AudioChunk(data=b"\x00\x00" * audio_samples, format=PCM16_MONO_16K))
    await provider.end_stream()
    await collector
    if elapsed_ms is None:
        raise RuntimeError("benchmark provider emitted no final transcript")
    return elapsed_ms


ProviderT = TypeVar("ProviderT")


async def interleave(
    one_shot: ProviderT,
    persistent: ProviderT,
    *,
    measure: Callable[[ProviderT], Awaitable[float]],
    close: Callable[[ProviderT], Awaitable[None]],
    samples: int,
) -> tuple[list[float], list[float]]:
    """Warm *persistent*, then time both providers in alternation and close them."""
    await persistent.warmup()  # type: ignore[attr-defined]
    one_shot_ms: list[float] = []
    persistent_ms: list[float] = []
    try:
        for _ in range(samples):
            one_shot_ms.append(await measure(one_shot))
            persistent_ms.append(await measure(persistent))
    finally:
        await close(one_shot)
        await close(persistent)
    return one_shot_ms, persistent_ms


def parse_args() -> argparse.Namespace:
    """Parse and validate the options every connection benchmark takes."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=25)
    parser.add_argument("--connect-delay-ms", type=float, default=80.0)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples must be at least 1")
    if args.connect_delay_ms < 0:
        parser.error("--connect-delay-ms must be non-negative")
    return args


def print_header(args: argparse.Namespace) -> None:
    print(f"samples={args.samples} modeled_handshake={args.connect_delay_ms:.1f}ms")


def print_comparison(
    baseline_label: str,
    baseline: list[float],
    optimized_label: str,
    optimized: list[float],
    *,
    path: str,
) -> None:
    """Print p50/p90 for both sample sets and the p50 saved on the *path* path."""
    width = max(len(baseline_label), len(optimized_label)) + 1
    for label, samples in ((baseline_label, baseline), (optimized_label, optimized)):
        p50, p90 = statistics.median(samples), _percentile(samples, 0.9)
        print(f"{label + ':':<{width}} p50={p50:.2f}ms p90={p90:.2f}ms")
    saved = statistics.median(baseline) - statistics.median(optimized)
    print(f"{path}-path savings: {saved:.2f}ms")


def _percentile(samples: list[float], percentile: float) -> float:
    ordered = sorted(samples)
    return ordered[round((len(ordered) - 1) * percentile)]
