"""Measurements that the long end-to-end runs keep for later comparison.

Set ``EASYCAT_E2E_SAMPLES_PATH`` to a file and each run appends one JSON line per
sample. Samples hold numbers and fixed labels, never provider responses or error
text, so CI can upload the file.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path

from easycat.bundles.percentiles import LatencyPercentileStats


def append_sample(condition: str, **measurements: object) -> None:
    """Append one sample, or do nothing when no output file was asked for."""
    destination = os.environ.get("EASYCAT_E2E_SAMPLES_PATH")
    if not destination:
        return
    path = Path(destination)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"condition": condition, **measurements}, sort_keys=True) + "\n")


def p95_over_budget(
    samples_ms: Mapping[str, Sequence[float]], budgets_ms: Mapping[str, float]
) -> list[str]:
    """Describe every stage whose P95 is over its budget; unmeasured stages pass."""
    violations = []
    for stage, budget_ms in budgets_ms.items():
        p95 = LatencyPercentileStats.from_values(samples_ms[stage]).p95
        if p95 is not None and p95 > budget_ms:
            violations.append(f"{stage} p95 {p95:.0f} ms > budget {budget_ms:.0f} ms")
    return violations


class EventLoopLagSampler:
    """Measure how late the event loop wakes a short sleep.

    Use one instance per run: call ``start()`` once, then ``stop()`` once for the
    largest delay seen, in milliseconds.
    """

    def __init__(self, *, interval_s: float = 0.02) -> None:
        self._interval_s = interval_s
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self._max_lag_ms = 0.0

    async def start(self) -> None:
        self._running = True
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> float:
        assert self._task is not None, "start() the sampler first"
        self._running = False
        await self._task
        return round(self._max_lag_ms, 3)

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        next_deadline = loop.time() + self._interval_s
        while self._running:
            await asyncio.sleep(max(0.0, next_deadline - loop.time()))
            now = loop.time()
            self._max_lag_ms = max(self._max_lag_ms, (now - next_deadline) * 1000.0)
            next_deadline = now + self._interval_s
