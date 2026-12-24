"""The TTS provider table, and :func:`create_tts` to build one from it."""

from __future__ import annotations

from typing import Any

from easycat._pipeline_decisions import TTS_INSTANCE_METHODS
from easycat._provider_catalog import ProviderCatalog, ProviderSpec
from easycat.providers import TTSProvider
from easycat.tts.cartesia_tts import CartesiaTTS, CartesiaTTSConfig
from easycat.tts.deepgram_tts import DeepgramTTS, DeepgramTTSConfig
from easycat.tts.elevenlabs_tts import ElevenLabsTTS, ElevenLabsTTSConfig
from easycat.tts.openai_tts import OpenAITTS, OpenAITTSConfig

#: The provider ``EasyConfig`` falls back to when ``tts=`` is left unset.
#:
#: Named here so the planner and ``EasyConfig`` are greppable as a pair.
#: ``easycat.config.easy`` deliberately does NOT import this constant: it fills
#: its default by constructing ``OpenAITTSConfig`` directly, and routing that
#: through the catalog would force ``discover()`` — third-party entry-point
#: execution — during plain ``EasyConfig()`` construction. The two are tied
#: together by ``tests/config/test_easyconfig_defaults.py::
#: test_openai_defaults_match_the_planner_default_provider_names`` instead, so do
#: not "finish the job" by wiring them.
DEFAULT_TTS_PROVIDER = "openai"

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
            ElevenLabsTTS,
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
