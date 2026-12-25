"""Speech to text: one module per provider, named after it.

``factory`` is the table of providers, and :func:`create_stt` builds one from a name
such as ``"deepgram/flux"`` or from a config. A provider takes audio chunks and emits
partial and final transcripts. A new one starts from the class that fits its service:

- ``_websocket_base``: a socket for each stream, as with ElevenLabs.
- ``_persistent_base``: one socket for the whole call, as with Deepgram.
- :class:`STTBase` in ``base``: anything else, and every provider outside this package.

A provider is imported only when it is accessed, so that ``import easycat.stt`` stays
light.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from easycat._internal.lazy_exports import lazy_exports

if TYPE_CHECKING:
    from easycat.stt.base import STTBase as STTBase
    from easycat.stt.cartesia import CartesiaSTT as CartesiaSTT
    from easycat.stt.cartesia import CartesiaSTTConfig as CartesiaSTTConfig
    from easycat.stt.deepgram import DeepgramSTT as DeepgramSTT
    from easycat.stt.deepgram import DeepgramSTTConfig as DeepgramSTTConfig
    from easycat.stt.elevenlabs import ElevenLabsSTT as ElevenLabsSTT
    from easycat.stt.elevenlabs import ElevenLabsSTTConfig as ElevenLabsSTTConfig
    from easycat.stt.factory import available_stt_providers as available_stt_providers
    from easycat.stt.factory import create_stt as create_stt
    from easycat.stt.factory import register_stt_provider as register_stt_provider
    from easycat.stt.openai import OpenAISTT as OpenAISTT
    from easycat.stt.openai import OpenAISTTConfig as OpenAISTTConfig
    from easycat.stt.openai_realtime import OpenAIRealtimeSTT as OpenAIRealtimeSTT
    from easycat.stt.openai_realtime import OpenAIRealtimeSTTConfig as OpenAIRealtimeSTTConfig
else:
    __getattr__, __dir__, __all__ = lazy_exports(
        __name__,
        {
            "CartesiaSTT": "easycat.stt.cartesia",
            "CartesiaSTTConfig": "easycat.stt.cartesia",
            "DeepgramSTT": "easycat.stt.deepgram",
            "DeepgramSTTConfig": "easycat.stt.deepgram",
            "ElevenLabsSTT": "easycat.stt.elevenlabs",
            "ElevenLabsSTTConfig": "easycat.stt.elevenlabs",
            "OpenAIRealtimeSTT": "easycat.stt.openai_realtime",
            "OpenAIRealtimeSTTConfig": "easycat.stt.openai_realtime",
            "OpenAISTT": "easycat.stt.openai",
            "OpenAISTTConfig": "easycat.stt.openai",
            "STTBase": "easycat.stt.base",
            "available_stt_providers": "easycat.stt.factory",
            "create_stt": "easycat.stt.factory",
            "register_stt_provider": "easycat.stt.factory",
        },
    )
