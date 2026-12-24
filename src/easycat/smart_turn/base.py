"""Smart-turn result type and provider protocol."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from easycat.audio.format import AudioChunk


@dataclass(frozen=True)
class SmartTurnResult:
    """Result from smart-turn detection."""

    prediction: int  # 1 = complete (turn ended), 0 = incomplete
    probability: float  # sigmoid probability of completion (0.0–1.0)


@runtime_checkable
class SmartTurnProvider(Protocol):
    """Protocol for smart-turn providers."""

    async def detect(self, audio_chunks: list[AudioChunk]) -> SmartTurnResult:
        """Classify accumulated turn audio as complete or incomplete."""
        ...
