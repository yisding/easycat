"""The adapter class of every provider, and the extra that installs what it needs.

``scripts/extras_smoke.py`` reads this. The nightly job installs one extra and then imports
the adapters that need it.
"""

from __future__ import annotations

from typing import Literal, NamedTuple, get_args

from easycat._internal.provider_catalog import ProviderCatalog
from easycat.session._build import _transport_factories
from easycat.stt.factory import _CATALOG as _STT_CATALOG
from easycat.tts.factory import _CATALOG as _TTS_CATALOG
from easycat.vad.base import VADBackend

Surface = Literal["stt", "tts", "vad", "transport", "agent_bridge"]


class ProviderSurfaceContract(NamedTuple):
    provider: str
    surface: Surface
    adapter: str
    required_extra: str | None


# Surface -> provider -> its adapter and its extra. STT and TTS providers are in their catalogs.
_ADAPTERS: dict[Surface, dict[str, tuple[str, str | None]]] = {
    "agent_bridge": {
        "openai-agents": ("easycat.agents.openai_agents.OpenAIAgentsBridge", "openai-agents"),
        "pydantic-ai": ("easycat.agents.pydantic_ai.PydanticAIBridge", "pydantic-ai"),
        "generic-workflow": ("easycat.agents.workflow.GenericWorkflowBridge", None),
        "remote-responses-api": ("easycat.agents.responses_api.RemoteResponsesAPIBridge", None),
        "langchain": ("easycat.agents.langchain.LangChainBridge", "langchain"),
        "langgraph": ("easycat.agents.langgraph.LangGraphBridge", "langgraph"),
        "llama-agents": ("easycat.agents.llama_agents.LlamaAgentsBridge", "llama-agents"),
    },
    "vad": {
        "silero": ("easycat.vad.silero.SileroVAD", "silero-vad"),
        "funasr": ("easycat.vad.funasr.FunASROnnxVAD", "funasr-vad"),
        "ten": ("easycat.vad.ten.TenVAD", "ten-vad"),
    },
    "transport": {
        "local": ("easycat.transports.local.LocalTransport", "local"),
        "websocket": ("easycat.transports.websocket.WebSocketTransport", None),
        "twilio": ("easycat.transports.twilio.TwilioTransport", "twilio"),
        "telnyx": ("easycat.transports.telnyx.TelnyxTransport", "telnyx"),
        "webrtc": ("easycat.transports.webrtc.WebRTCTransport", "browser"),
        "webtransport": ("easycat.transports.webtransport.WebTransportTransport", "webtransport"),
    },
}


def _speech_adapters(catalog: ProviderCatalog) -> dict[str, tuple[str, str | None]]:
    return {
        provider: (f"{spec.provider_cls.__module__}.{spec.provider_cls.__name__}", spec.extra)
        for provider, spec in catalog.specs.items()
    }


PROVIDER_SURFACE_CONTRACTS = tuple(
    ProviderSurfaceContract(provider, surface, adapter, extra)
    for surface, adapters in {
        "stt": _speech_adapters(_STT_CATALOG),
        "tts": _speech_adapters(_TTS_CATALOG),
        **_ADAPTERS,
    }.items()
    for provider, (adapter, extra) in adapters.items()
)


def missing_registered_provider_surfaces() -> set[tuple[str, Surface]]:
    transports = {
        config.__name__.removesuffix("Config").removesuffix("Transport").lower()
        for config in _transport_factories()
    }
    registered: set[tuple[str, Surface]] = {
        *((backend, "vad") for backend in get_args(VADBackend) if backend != "auto"),
        *((transport.removesuffix("connection"), "transport") for transport in transports),
    }
    return registered - {(row.provider, row.surface) for row in PROVIDER_SURFACE_CONTRACTS}
