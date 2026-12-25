"""Text to speech: one module per provider, named after it.

``factory`` is the table of providers, and :func:`create_tts` builds one from a name
such as ``"cartesia/sonic-3"`` or from a config. A provider takes text and returns audio
chunks. :class:`TTSBase` in ``base`` is the class to start your own from.

A provider is imported only when it is accessed, so that ``import easycat.tts`` stays
light.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

_LAZY: dict[str, tuple[str, str]] = {
    "CartesiaTTS": ("easycat.tts.cartesia", "CartesiaTTS"),
    "CartesiaTTSConfig": ("easycat.tts.cartesia", "CartesiaTTSConfig"),
    "DeepgramTTS": ("easycat.tts.deepgram", "DeepgramTTS"),
    "DeepgramTTSConfig": ("easycat.tts.deepgram", "DeepgramTTSConfig"),
    "ElevenLabsTTS": ("easycat.tts.elevenlabs", "ElevenLabsTTS"),
    "ElevenLabsTTSConfig": ("easycat.tts.elevenlabs", "ElevenLabsTTSConfig"),
    "OpenAITTS": ("easycat.tts.openai", "OpenAITTS"),
    "OpenAITTSConfig": ("easycat.tts.openai", "OpenAITTSConfig"),
    "TTSBase": ("easycat.tts.base", "TTSBase"),
    "available_tts_providers": ("easycat.tts.factory", "available_tts_providers"),
    "create_tts": ("easycat.tts.factory", "create_tts"),
    "register_tts_provider": ("easycat.tts.factory", "register_tts_provider"),
}


if TYPE_CHECKING:
    from easycat.tts.base import TTSBase
    from easycat.tts.cartesia import CartesiaTTS, CartesiaTTSConfig
    from easycat.tts.deepgram import DeepgramTTS, DeepgramTTSConfig
    from easycat.tts.elevenlabs import ElevenLabsTTS, ElevenLabsTTSConfig
    from easycat.tts.factory import (
        available_tts_providers,
        create_tts,
        register_tts_provider,
    )
    from easycat.tts.openai import OpenAITTS, OpenAITTSConfig


def __getattr__(name: str):  # PEP 562
    try:
        module_path, attr = _LAZY[name]
    except KeyError:
        raise AttributeError(f"module 'easycat.tts' has no attribute {name!r}") from None
    module = importlib.import_module(module_path)
    value = getattr(module, attr)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(list(globals()) + list(_LAZY)))


__all__ = sorted(_LAZY)  # noqa: PLE0605 exports are generated from the public registry
