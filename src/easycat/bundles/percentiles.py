"""Latency percentiles shared by ``easycat latency``, ``assert_latency`` and the docs."""

from __future__ import annotations

import math
import statistics
from collections.abc import Sequence
from dataclasses import asdict, dataclass, fields

from easycat._internal.numeric import is_finite_number

__all__ = ["LatencyPercentileStats"]


@dataclass(frozen=True, slots=True)
class LatencyPercentileStats:
    """How many samples there were and the latency most of them stayed under."""

    count: int
    p50: float | None
    p90: float | None
    p95: float | None
    p99: float | None

    def __post_init__(self) -> None:
        if isinstance(self.count, bool) or not isinstance(self.count, int) or self.count < 0:
            raise ValueError("latency percentile count must be an integer >= 0")
        for item in fields(self):
            if item.name == "count":
                continue
            value = getattr(self, item.name)
            if value is not None and (not is_finite_number(value) or value < 0):
                raise ValueError(f"latency percentile {item.name} must be a finite number >= 0")

    def to_dict(self) -> dict[str, float | int | None]:
        """Return the JSON-ready mapping printed by ``easycat latency --json``."""
        return asdict(self)

    @classmethod
    def from_values(cls, values: Sequence[float | None]) -> LatencyPercentileStats:
        """Compute percentiles, skipping ``None`` (a stage that was not measured)."""
        cleaned = [_latency_value(value) for value in values if value is not None]
        count = len(cleaned)
        if count == 0:
            return cls(count=0, p50=None, p90=None, p95=None, p99=None)
        if count == 1:
            only = cleaned[0]
            return cls(count=1, p50=only, p90=only, p95=only, p99=only)
        # Exclusive (N+1)*p interpolation makes tail samples visible. Clamp
        # small-sample extrapolation to values that were actually observed.
        cuts = statistics.quantiles(cleaned, n=100, method="exclusive")
        lower = min(cleaned)
        upper = max(cleaned)
        return cls(
            count=count,
            p50=_clamp_percentile(cuts[49], lower, upper),
            p90=_clamp_percentile(cuts[89], lower, upper),
            p95=_clamp_percentile(cuts[94], lower, upper),
            p99=_clamp_percentile(cuts[98], lower, upper),
        )


def _clamp_percentile(value: float, lower: float, upper: float) -> float:
    return min(max(value, lower), upper)


def _latency_value(value: object) -> float:
    message = "latency percentile value must be a finite number >= 0"
    if isinstance(value, bool):
        raise ValueError(message)  # noqa: TRY004 one error type for every unusable sample
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(message) from exc
    if not math.isfinite(parsed) or parsed < 0:
        raise ValueError(message)
    return parsed
