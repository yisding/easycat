"""Smart-turn configuration and provider factory."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

from easycat._numeric import require_finite_positive_float, require_probability
from easycat.smart_turn._base import SmartTurnProvider
from easycat.smart_turn._onnx import SmartTurnONNX

_BUNDLED_MODEL = str(
    Path(__file__).resolve().parent.parent / "models" / "smart-turn-v3.2-cpu.onnx"
)

logger = logging.getLogger(__name__)


@dataclass
class SmartTurnConfig:
    """Configuration for smart-turn endpoint detection.

    Set enabled=True to activate smart-turn.  The bundled 8 MB quantized
    ONNX model is used by default; override *model_path* to use a custom one.
    When disabled (default), TurnManager uses its existing silence timeout.
    """

    enabled: bool = False
    model_path: str = field(default_factory=lambda: _BUNDLED_MODEL)
    # Decision threshold for the provider's prediction.  A turn is classified
    # "complete" only when the model's probability is *strictly greater* than
    # this value, so probability == threshold (e.g. exactly 0.5 by default)
    # stays "incomplete".
    #
    # Precedence: when you build a session via ``EasyConfig``/``create_session``
    # and leave ``TurnManagerConfig.endpoint_threshold`` unset (``None``), this
    # value is propagated to the manager so it stays the single source of truth.
    # If you also set ``turn_taking.endpoint_threshold`` to a *different* value,
    # the manager-level threshold wins and this one is ignored (a warning is
    # logged) — set only one of the two to avoid surprises.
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
