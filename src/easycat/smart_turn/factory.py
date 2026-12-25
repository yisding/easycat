"""Smart-turn configuration and provider factory."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

from easycat._internal.numeric import require_finite_positive_float, require_probability
from easycat.smart_turn.base import SmartTurnProvider
from easycat.smart_turn.onnx import SmartTurnONNX

_BUNDLED_MODEL = str(Path(__file__).resolve().parent / "models" / "smart-turn-v3.2-cpu.onnx")

logger = logging.getLogger(__name__)


@dataclass
class SmartTurnConfig:
    """How a small model tells from the voice whether a pause ends the caller's turn.

    Pass it as ``VoiceApp(smart_turn=...)`` when ``True`` is not enough, for example to
    make the bot more eager with a lower ``threshold``. The model is bundled, and
    ``model_path`` names another one. With ``enabled=False`` only silence ends a turn.
    """

    enabled: bool = True
    model_path: str = field(default_factory=lambda: _BUNDLED_MODEL)
    # Decision threshold for the provider's prediction.  A turn is classified
    # "complete" only when the model's probability is *strictly greater* than
    # this value, so probability == threshold (e.g. exactly 0.5 by default)
    # stays "incomplete".
    #
    # ``TurnTakingConfig.endpoint_threshold`` is the same setting for the turn
    # manager. Leave it unset (``None``) and it follows this one. When both are set
    # and differ, that one wins and a warning is logged.
    threshold: float = 0.5
    # Maximum time spent waiting to start or finish one endpoint detection.
    # Timeouts fall back to the normal silence timer.
    timeout_s: float = 2.0
    # Maximum trailing audio handed to the model, in seconds.
    max_audio_seconds: float = 8.0

    def __post_init__(self) -> None:
        require_probability("threshold", self.threshold)
        self.timeout_s = require_finite_positive_float("timeout_s", self.timeout_s)
        self.max_audio_seconds = require_finite_positive_float(
            "max_audio_seconds", self.max_audio_seconds
        )


def create_smart_turn(
    config: SmartTurnConfig | None = None,
) -> SmartTurnProvider | None:
    """Create a smart-turn provider from config.  Returns None if disabled."""
    if config is None or not config.enabled:
        return None
    if not config.model_path:
        logger.warning(
            "SmartTurnConfig.enabled=True but model_path is empty; falling back to silence timeout"
        )
        return None
    return SmartTurnONNX(
        model_path=config.model_path,
        threshold=config.threshold,
        timeout_s=config.timeout_s,
        max_audio_seconds=config.max_audio_seconds,
    )
