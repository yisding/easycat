"""Test tones, and how much of one is left as an alias after downsampling."""

from __future__ import annotations

import math
import struct

_AMPLITUDE = 12_000


def tone_10khz(sample_rate: int) -> bytes:
    """Return one second of a 10 kHz tone, which audio at 16 kHz cannot hold."""
    step = 2 * math.pi * 10_000 / sample_rate
    samples = [int(_AMPLITUDE * math.sin(step * index)) for index in range(sample_rate)]
    return struct.pack(f"<{len(samples)}h", *samples)


def alias_attenuation_db(pcm: bytes, sample_rate: int) -> float:
    """Return how much weaker than the 10 kHz tone its mirror image at 6 kHz is."""
    samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
    # The filter needs some samples at both ends.
    body = samples[1_000:-1_000]
    step = 2 * math.pi * 6_000 / sample_rate
    total = sum(
        sample * complex(math.cos(step * index), -math.sin(step * index))
        for index, sample in enumerate(body)
    )
    amplitude = 2 * abs(total) / len(body)
    return 20 * math.log10(max(amplitude, 1e-12) / _AMPLITUDE)
