"""Speech to text: one module per provider, named after it.

``factory`` is the table of providers, and :func:`create_stt` builds one from a name
such as ``"deepgram/flux"`` or from a config. A provider takes audio chunks and emits
partial and final transcripts. :class:`STTBase` in ``base`` is the class to start your
own from.

A provider is imported only when it is accessed, so that ``import easycat.stt`` stays
light.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

_LAZY: dict[str, tuple[str, str]] = {
    "CartesiaSTT": ("easycat.stt.cartesia", "CartesiaSTT"),
    "CartesiaSTTConfig": ("easycat.stt.cartesia", "CartesiaSTTConfig"),
    "DeepgramSTT": ("easycat.stt.deepgram", "DeepgramSTT"),
    "DeepgramSTTConfig": ("easycat.stt.deepgram", "DeepgramSTTConfig"),
    "ElevenLabsSTT": ("easycat.stt.elevenlabs", "ElevenLabsSTT"),
    "ElevenLabsSTTConfig": ("easycat.stt.elevenlabs", "ElevenLabsSTTConfig"),
    "OpenAIRealtimeSTT": ("easycat.stt.openai_realtime", "OpenAIRealtimeSTT"),
    "OpenAIRealtimeSTTConfig": (
        "easycat.stt.openai_realtime",
        "OpenAIRealtimeSTTConfig",
    ),
    "OpenAISTT": ("easycat.stt.openai", "OpenAISTT"),
    "OpenAISTTConfig": ("easycat.stt.openai", "OpenAISTTConfig"),
    "STTBase": ("easycat.stt.base", "STTBase"),
    "available_stt_providers": ("easycat.stt.factory", "available_stt_providers"),
    "create_stt": ("easycat.stt.factory", "create_stt"),
    "register_stt_provider": ("easycat.stt.factory", "register_stt_provider"),
}


if TYPE_CHECKING:
    from easycat.stt.base import STTBase
    from easycat.stt.cartesia import CartesiaSTT, CartesiaSTTConfig
    from easycat.stt.deepgram import DeepgramSTT, DeepgramSTTConfig
    from easycat.stt.elevenlabs import ElevenLabsSTT, ElevenLabsSTTConfig
    from easycat.stt.factory import (
        available_stt_providers,
        create_stt,
        register_stt_provider,
    )
    from easycat.stt.openai import OpenAISTT, OpenAISTTConfig
    from easycat.stt.openai_realtime import (
        OpenAIRealtimeSTT,
        OpenAIRealtimeSTTConfig,
    )


def __getattr__(name: str):  # PEP 562
    try:
        module_path, attr = _LAZY[name]
    except KeyError:
        raise AttributeError(f"module 'easycat.stt' has no attribute {name!r}") from None
    module = importlib.import_module(module_path)
    value = getattr(module, attr)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(list(globals()) + list(_LAZY)))


__all__ = sorted(_LAZY)  # noqa: PLE0605 exports are generated from the public registry
