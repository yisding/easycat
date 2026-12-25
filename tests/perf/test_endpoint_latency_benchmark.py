from __future__ import annotations

from perf.bench_endpoint_latency import run


async def test_a_complete_sentence_ends_the_turn_sooner() -> None:
    result = await run(samples=1, full_ms=400, punctuated_ms=10)

    assert result["unfinished_sentence_ms"]["p50"] >= 400
    assert 10 <= result["complete_sentence_ms"]["p50"] < 400
