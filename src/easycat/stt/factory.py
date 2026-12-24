"""The STT provider table, and :func:`create_stt` to build one from it."""

from __future__ import annotations

from typing import Any

from easycat._pipeline_decisions import STT_INSTANCE_METHODS
from easycat._provider_catalog import ProviderCatalog, ProviderSpec
from easycat.providers import STTProvider
from easycat.stt.cartesia_provider import CartesiaSTT, CartesiaSTTConfig
from easycat.stt.deepgram_provider import DeepgramSTT, DeepgramSTTConfig
from easycat.stt.elevenlabs_provider import ElevenLabsSTT, ElevenLabsSTTConfig
from easycat.stt.openai_provider import OpenAISTT, OpenAISTTConfig
from easycat.stt.openai_realtime_provider import OpenAIRealtimeSTT, OpenAIRealtimeSTTConfig

#: The provider ``EasyConfig`` falls back to when ``stt=`` is left unset.
#:
#: Named here so the planner and ``EasyConfig`` are greppable as a pair.
#: ``easycat.config.easy`` deliberately does NOT import this constant: it fills
#: its default by constructing ``OpenAIRealtimeSTTConfig`` directly, and routing
#: that through the catalog would force ``discover()`` — third-party entry-point
#: execution — during plain ``EasyConfig()`` construction. The two are tied
#: together by ``tests/config/test_easyconfig_defaults.py::
#: test_openai_defaults_match_the_planner_default_provider_names`` instead, so do
#: not "finish the job" by wiring them.
DEFAULT_STT_PROVIDER = "openai-realtime"


def _deepgram_capabilities(config: Any, model: str | None) -> frozenset[str]:
    selected_model = config.model if isinstance(config, DeepgramSTTConfig) else model
    selected_model = selected_model or DeepgramSTTConfig.model
    if selected_model.lower().startswith("flux"):
        return frozenset({"native_endpointing"})
    return frozenset()


def _cartesia_capabilities(config: Any, model: str | None) -> frozenset[str]:
    if isinstance(config, CartesiaSTTConfig):
        selected_model = config.resolved_model
    else:
        selected_model = model or CartesiaSTTConfig().resolved_model
    if selected_model == "ink-2":
        return frozenset({"native_endpointing"})
    return frozenset()


def _elevenlabs_capabilities(config: Any, model: str | None) -> frozenset[str]:
    del model
    if isinstance(config, ElevenLabsSTTConfig):
        commit_strategy = config.commit_strategy
    else:
        commit_strategy = ElevenLabsSTTConfig.commit_strategy
    if commit_strategy == "vad":
        return frozenset({"native_endpointing"})
    return frozenset()


_CATALOG = ProviderCatalog(
    "STT",
    instance_methods=STT_INSTANCE_METHODS,
    entry_point_group="easycat.stt_providers",
    specs={
        "openai": ProviderSpec(
            OpenAISTT,
            OpenAISTTConfig,
            env_var="OPENAI_API_KEY",
            extra="openai",
            api_domains=("openai.com",),
            probe_url="https://api.openai.com/v1",
        ),
        "openai-realtime": ProviderSpec(
            OpenAIRealtimeSTT,
            OpenAIRealtimeSTTConfig,
            env_var="OPENAI_API_KEY",
            extra="openai",
            api_domains=("openai.com",),
            probe_url="https://api.openai.com/v1",
        ),
        "deepgram": ProviderSpec(
            DeepgramSTT,
            DeepgramSTTConfig,
            env_var="DEEPGRAM_API_KEY",
            extra="deepgram",
            api_domains=("deepgram.com",),
            probe_url="https://api.deepgram.com",
            capability_resolver=_deepgram_capabilities,
        ),
        "elevenlabs": ProviderSpec(
            ElevenLabsSTT,
            ElevenLabsSTTConfig,
            env_var="ELEVENLABS_API_KEY",
            extra="elevenlabs",
            api_domains=("elevenlabs.io",),
            probe_url="https://api.elevenlabs.io/v1",
            capability_resolver=_elevenlabs_capabilities,
        ),
        "cartesia": ProviderSpec(
            CartesiaSTT,
            CartesiaSTTConfig,
            env_var="CARTESIA_API_KEY",
            extra="cartesia",
            api_domains=("cartesia.ai",),
            probe_url="https://api.cartesia.ai",
            capability_resolver=_cartesia_capabilities,
        ),
    },
)

register_stt_provider = _CATALOG.register
available_stt_providers = _CATALOG.available_names
is_stt_config = _CATALOG.is_config_instance
parse_stt_string = _CATALOG.parse_string


def create_stt(spec: object, **options: Any) -> STTProvider:
    """Build an STT provider.

    ``spec`` is a name such as ``"deepgram"`` or ``"deepgram/nova-3"``, a config
    such as ``DeepgramSTTConfig(...)``, or a provider you already built, which is
    returned unchanged. ``options`` are config fields and win over the ones in
    ``spec``::

        stt = create_stt("deepgram/nova-3", language="nl")

    Without an ``api_key``, the key comes from the provider's environment
    variable. :func:`available_stt_providers` lists the names.
    """
    return _CATALOG.create(spec, options)
