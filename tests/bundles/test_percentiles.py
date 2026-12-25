"""Tests for the percentile math behind ``easycat latency`` and ``assert_latency``."""

from __future__ import annotations

import statistics

import pytest

from easycat.bundles.percentiles import LatencyPercentileStats


def test_latency_percentile_stats_from_values_empty_input() -> None:
    stats = LatencyPercentileStats.from_values([])

    assert stats.count == 0
    assert stats.p50 is None
    assert stats.p90 is None
    assert stats.p95 is None
    assert stats.p99 is None


def test_latency_percentile_stats_from_values_skips_none() -> None:
    values = [100.0, None, 200.0, None, 300.0, 400.0, 500.0, 600.0, 700.0, 800.0, 900.0, 1000.0]

    stats = LatencyPercentileStats.from_values(values)

    assert stats.count == 10
    cleaned = [v for v in values if v is not None]
    expected = statistics.quantiles(cleaned, n=100, method="exclusive")
    lower = min(cleaned)
    upper = max(cleaned)
    assert stats.p50 == pytest.approx(min(max(expected[49], lower), upper))
    assert stats.p90 == pytest.approx(min(max(expected[89], lower), upper))
    assert stats.p95 == pytest.approx(min(max(expected[94], lower), upper))
    assert stats.p99 == pytest.approx(min(max(expected[98], lower), upper))


def test_latency_percentile_stats_uses_linear_interpolation_with_observed_bounds() -> None:
    # Ten samples, evenly spaced. With exclusive (N+1)*p method these
    # percentiles are interpolated, then clamped to the observed range so
    # small samples cannot report impossible values beyond the max.
    values = [100.0, 200.0, 300.0, 400.0, 500.0, 600.0, 700.0, 800.0, 900.0, 1000.0]

    stats = LatencyPercentileStats.from_values(values)

    assert stats.p50 == pytest.approx(550.0)
    assert stats.p90 == pytest.approx(990.0)
    assert stats.p95 == pytest.approx(1000.0)
    assert stats.p99 == pytest.approx(1000.0)
    assert stats.count == 10


def test_latency_percentile_stats_two_value_input_interpolates_with_observed_bounds() -> None:
    stats = LatencyPercentileStats.from_values([100.0, 200.0])

    assert stats.count == 2
    # statistics.quantiles with n=100, method="exclusive" on [100, 200]
    # gives a linearly-interpolated p50 == 150.0 (not nearest-rank == 100/200),
    # while high-tail extrapolation is clamped to the max observed value.
    assert stats.p50 == pytest.approx(150.0)
    assert stats.p95 == pytest.approx(200.0)


def test_latency_percentile_stats_single_value_short_circuits() -> None:
    # statistics.quantiles requires n >= 2 inputs, so a single-value input is a
    # special case: count=1 and all percentiles equal that single value.
    stats = LatencyPercentileStats.from_values([742.0])

    assert stats.count == 1
    assert stats.p50 == pytest.approx(742.0)
    assert stats.p90 == pytest.approx(742.0)
    assert stats.p95 == pytest.approx(742.0)
    assert stats.p99 == pytest.approx(742.0)


def test_latency_percentile_stats_one_tail_spike_pulls_p95_high() -> None:
    # The operator intuition that motivates exclusive: one bad sample in 20
    # should push p95 close to that bad value, not get smoothed away to a
    # number near the median.
    values = [500.0] * 19 + [2000.0]

    stats = LatencyPercentileStats.from_values(values)

    assert stats.count == 20
    assert stats.p50 == pytest.approx(500.0)
    # Under exclusive (N+1)*p, idx 94 on this distribution is 1925.
    # Under inclusive it would be 575 -- which is the footgun this pins.
    assert stats.p95 == pytest.approx(1925.0)


@pytest.mark.parametrize("value", [True, -1.0, float("nan"), float("inf")])
def test_latency_percentiles_reject_invalid_values(value: object) -> None:
    with pytest.raises(ValueError, match="latency must be a non-negative number"):
        LatencyPercentileStats.from_values([value])  # type: ignore[list-item]
