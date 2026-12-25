"""Decide from the voice whether a pause ends the caller's turn.

:class:`SmartTurnConfig` has the settings, and :func:`create_smart_turn` makes a
:class:`SmartTurnONNX` from it, which runs a small Whisper model (about 8 MB, included). When the
model says that the caller has finished, the bot answers without waiting for more silence.
"""

from __future__ import annotations

from easycat.smart_turn.base import SmartTurnProvider, SmartTurnResult
from easycat.smart_turn.factory import SmartTurnConfig, create_smart_turn
from easycat.smart_turn.onnx import SmartTurnONNX

__all__ = [
    "SmartTurnConfig",
    "SmartTurnONNX",
    "SmartTurnProvider",
    "SmartTurnResult",
    "create_smart_turn",
]
