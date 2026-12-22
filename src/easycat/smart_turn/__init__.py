"""Smart turn-taking endpoint detection.

A smart-turn provider classifies accumulated turn audio as "complete"
(user finished their turn) or "incomplete" (user is still talking/thinking).
This enables faster turn transitions when the model is confident the user
is done, while falling back to the silence timer for uncertain cases.

:class:`SmartTurnONNX` wraps the smart-turn ONNX model (~8 MB quantized
Whisper-Tiny classifier), and :func:`create_smart_turn` builds it from a
:class:`SmartTurnConfig`.
"""

from __future__ import annotations

from easycat.smart_turn._base import SmartTurnProvider, SmartTurnResult
from easycat.smart_turn._onnx import SmartTurnONNX
from easycat.smart_turn.factory import SmartTurnConfig, create_smart_turn

__all__ = [
    "SmartTurnConfig",
    "SmartTurnONNX",
    "SmartTurnProvider",
    "SmartTurnResult",
    "create_smart_turn",
]
