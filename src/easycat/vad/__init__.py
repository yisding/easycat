"""Voice activity detection: when the caller starts and stops speaking.

:func:`create_vad` builds the first of Silero, FunASR and TEN that can run here. Your own VAD
is any class with the two methods of :class:`easycat.providers.VADProvider`.
"""

from __future__ import annotations

from easycat.vad.base import VADBackend
from easycat.vad.factory import (
    VADConfig,
    available_vad_providers,
    create_vad,
    register_vad_provider,
)
from easycat.vad.funasr import FunASROnnxVAD
from easycat.vad.silero import SileroVAD
from easycat.vad.ten import TenVAD

__all__ = [
    "FunASROnnxVAD",
    "SileroVAD",
    "TenVAD",
    "VADBackend",
    "VADConfig",
    "available_vad_providers",
    "create_vad",
    "register_vad_provider",
]
