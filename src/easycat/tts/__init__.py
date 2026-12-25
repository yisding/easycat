"""Text to speech: one module per provider, named after it.

``factory`` is the table of providers, and :func:`create_tts` builds one from a name
such as ``"cartesia/sonic-3"`` or from a config. A provider takes text and returns audio
chunks. A new one starts from the class that fits its service:

- ``_http_base``: one HTTP request for each sentence, as with OpenAI.
- ``_websocket_base``: one socket that speaks one sentence at a time, as with Deepgram.
- ``_multi_context_base``: one socket that many sentences share, as with Cartesia.
- :class:`TTSBase` in ``base``: anything else, and every provider outside this package.

A provider is imported only when it is accessed, so that ``import easycat.tts`` stays
light.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from easycat._internal.lazy_exports import lazy_exports

if TYPE_CHECKING:
    from easycat.tts.base import TTSBase as TTSBase
    from easycat.tts.cartesia import CartesiaTTS as CartesiaTTS
    from easycat.tts.cartesia import CartesiaTTSConfig as CartesiaTTSConfig
    from easycat.tts.deepgram import DeepgramTTS as DeepgramTTS
    from easycat.tts.deepgram import DeepgramTTSConfig as DeepgramTTSConfig
    from easycat.tts.elevenlabs import ElevenLabsHTTPTTS as ElevenLabsHTTPTTS
    from easycat.tts.elevenlabs import ElevenLabsTTS as ElevenLabsTTS
    from easycat.tts.elevenlabs import ElevenLabsTTSConfig as ElevenLabsTTSConfig
    from easycat.tts.factory import available_tts_providers as available_tts_providers
    from easycat.tts.factory import create_tts as create_tts
    from easycat.tts.factory import register_tts_provider as register_tts_provider
    from easycat.tts.openai import OpenAITTS as OpenAITTS
    from easycat.tts.openai import OpenAITTSConfig as OpenAITTSConfig
else:
    __getattr__, __dir__, __all__ = lazy_exports(
        __name__,
        {
            "CartesiaTTS": "easycat.tts.cartesia",
            "CartesiaTTSConfig": "easycat.tts.cartesia",
            "DeepgramTTS": "easycat.tts.deepgram",
            "DeepgramTTSConfig": "easycat.tts.deepgram",
            "ElevenLabsHTTPTTS": "easycat.tts.elevenlabs",
            "ElevenLabsTTS": "easycat.tts.elevenlabs",
            "ElevenLabsTTSConfig": "easycat.tts.elevenlabs",
            "OpenAITTS": "easycat.tts.openai",
            "OpenAITTSConfig": "easycat.tts.openai",
            "TTSBase": "easycat.tts.base",
            "available_tts_providers": "easycat.tts.factory",
            "create_tts": "easycat.tts.factory",
            "register_tts_provider": "easycat.tts.factory",
        },
    )
