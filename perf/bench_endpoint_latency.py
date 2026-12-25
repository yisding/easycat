#!/usr/bin/env python3
"""Measure how much sooner a turn ends when the transcript ends with a full stop.

After the user falls silent, EasyCat waits a moment in case they go on. It waits less when
the speech-to-text provider has returned a complete sentence. See
``TurnTakingConfig.punctuated_end_of_turn_silence_ms``.

Run:
  uv run python perf/bench_endpoint_latency.py
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path
from typing import Any

from easycat.bundles.percentiles import LatencyPercentileStats
from easycat.events import EventBus, TurnEnded, VADStartSpeaking, VADStopSpeaking
from easycat.session.turn_manager import TurnManager, TurnTakingConfig


async def _silence_until_the_turn_ends_ms(transcript: str, config: TurnTakingConfig) -> float:
    bus = EventBus()
    ended: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    bus.subscribe(TurnEnded, lambda _event: ended.set_result(time.perf_counter()))
    manager = TurnManager(bus, config=config)
    try:
        await manager.on_vad_event(VADStartSpeaking())
        started = time.perf_counter()
        await manager.on_vad_event(VADStopSpeaking())
        manager.on_stt_final(transcript, pause=manager.capture_pause())
        return (await ended - started) * 1_000
    finally:
        await manager.shutdown()


async def run(*, samples: int, full_ms: int, punctuated_ms: int) -> dict[str, Any]:
    """Measure turns that end with and without a complete sentence, one after the other."""
    config = TurnTakingConfig(
        end_of_turn_silence_ms=full_ms, punctuated_end_of_turn_silence_ms=punctuated_ms
    )
    unfinished, complete = [], []
    for _ in range(samples):
        unfinished.append(await _silence_until_the_turn_ends_ms("I would like", config))
        complete.append(await _silence_until_the_turn_ends_ms("I would like tea.", config))
    return {
        "unfinished_sentence_ms": LatencyPercentileStats.from_values(unfinished).to_dict(),
        "complete_sentence_ms": LatencyPercentileStats.from_values(complete).to_dict(),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    defaults = TurnTakingConfig()
    parser.add_argument("--samples", type=int, default=20)
    parser.add_argument("--full-ms", type=int, default=defaults.end_of_turn_silence_ms)
    parser.add_argument(
        "--punctuated-ms", type=int, default=defaults.punctuated_end_of_turn_silence_ms
    )
    parser.add_argument("--output", type=Path, help="write the result here instead of printing it")
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples must be positive")

    result = json.dumps(
        asyncio.run(
            run(samples=args.samples, full_ms=args.full_ms, punctuated_ms=args.punctuated_ms)
        ),
        indent=2,
    )
    if args.output is None:
        print(result)
    else:
        args.output.write_text(result + "\n")


if __name__ == "__main__":
    main()
