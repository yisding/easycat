"""The TTS provider table, and :func:`create_tts` to build one from it."""

from __future__ import annotations

from typing import Any

from easycat._internal.provider_catalog import ProviderCatalog, ProviderSpec
from easycat._internal.provider_instances import TTS_INSTANCE_METHODS
from easycat.providers import TTSProvider
from easycat.tts.cartesia import CartesiaTTS, CartesiaTTSConfig
from easycat.tts.deepgram import DeepgramTTS, DeepgramTTSConfig
from easycat.tts.elevenlabs import ElevenLabsTTSConfig, elevenlabs_tts
from easycat.tts.openai import OpenAITTS, OpenAITTSConfig

_CATALOG = ProviderCatalog(
    "TTS",
    instance_methods=TTS_INSTANCE_METHODS,
    entry_point_group="easycat.tts_providers",
    specs={
        "openai": ProviderSpec(
            OpenAITTS,
            OpenAITTSConfig,
            env_var="OPENAI_API_KEY",
            extra="openai",
            api_domains=("openai.com",),
            probe_url="https://api.openai.com/v1",
        ),
        "deepgram": ProviderSpec(
            DeepgramTTS,
            DeepgramTTSConfig,
            env_var="DEEPGRAM_API_KEY",
            extra="deepgram",
            api_domains=("deepgram.com",),
            probe_url="https://api.deepgram.com",
        ),
        "elevenlabs": ProviderSpec(
            elevenlabs_tts,
            ElevenLabsTTSConfig,
            env_var="ELEVENLABS_API_KEY",
            extra="elevenlabs",
            api_domains=("elevenlabs.io",),
            probe_url="https://api.elevenlabs.io/v1",
        ),
        "cartesia": ProviderSpec(
            CartesiaTTS,
            CartesiaTTSConfig,
            env_var="CARTESIA_API_KEY",
            extra="cartesia",
            api_domains=("cartesia.ai",),
            probe_url="https://api.cartesia.ai",
        ),
    },
)

register_tts_provider = _CATALOG.register
available_tts_providers = _CATALOG.available_names
is_tts_config = _CATALOG.is_config_instance
parse_tts_string = _CATALOG.parse_string


def create_tts(spec: object, **options: Any) -> TTSProvider:
    """Build a TTS provider.

    ``spec`` is a name such as ``"elevenlabs"`` or ``"openai/gpt-4o-mini-tts"``,
    a config such as ``OpenAITTSConfig(...)``, or a provider you already built,
    which is returned unchanged. ``options`` are config fields and win over the
    ones in ``spec``::

        tts = create_tts("openai", voice="coral")

    Without an ``api_key``, the key comes from the provider's environment
    variable. :func:`available_tts_providers` lists the names.
    """
    return _CATALOG.create(spec, options)
