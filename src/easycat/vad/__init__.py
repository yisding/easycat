"""Voice Activity Detection implementations: Silero, FunASR and TEN.

Each backend implements the ``VADProvider`` protocol from
``easycat.providers``:

    async def process(self, chunk: AudioChunk) -> AsyncIterator[Event]
    def configure(self, ...) -> None

The factory function :func:`create_vad` selects the best available backend
with automatic fallback from Silero -> FunASR -> TEN.  TEN VAD is
installed via the ``ten-vad`` optional extra; its binaries are not bundled
because the upstream license is incompatible with this project's
redistribution terms.
"""

from __future__ import annotations

from easycat.vad._base import VADBackend
from easycat.vad.factory import (
    VAD_PROVIDER_ENTRY_POINT_GROUP,
    VADConfig,
    available_vad_providers,
    create_vad,
    is_vad_config,
    parse_vad_string,
    register_vad_provider,
)
from easycat.vad.funasr import FunASROnnxVAD
from easycat.vad.silero import SileroVAD
from easycat.vad.ten import TenVAD

__all__ = [
    "VAD_PROVIDER_ENTRY_POINT_GROUP",
    "FunASROnnxVAD",
    "SileroVAD",
    "TenVAD",
    "VADBackend",
    "VADConfig",
    "available_vad_providers",
    "create_vad",
    "is_vad_config",
    "parse_vad_string",
    "register_vad_provider",
]
