"""Chapter 13 — see which sample rate EasyCat asks each TTS for on each transport.

    uv run python docs/teaching/13-swap-providers-and-transports/tts_alignment_probe.py

The probe only makes configuration objects, with placeholder keys. It opens no device and
no connection, and sends nothing to a provider.
"""

from __future__ import annotations

import json
from collections.abc import Callable

from easycat import VoiceApp
from easycat.audio import PCM16_MONO_16K, PCM16_MONO_24K
from easycat.session._resolve import resolve
from easycat.testing import ScriptedAgent, ScriptedSTT
from easycat.transports import (
    LocalTransportConfig,
    TwilioTransportConfig,
    WebRTCTransportConfig,
    WebSocketTransportConfig,
)
from easycat.tts import (
    CartesiaTTSConfig,
    DeepgramTTSConfig,
    ElevenLabsTTSConfig,
    OpenAITTSConfig,
)

TTSConfig = CartesiaTTSConfig | DeepgramTTSConfig | ElevenLabsTTSConfig | OpenAITTSConfig

KEY = "provider-free-probe"
TTS_FACTORIES: dict[str, Callable[[], TTSConfig]] = {
    "cartesia": lambda: CartesiaTTSConfig(api_key=KEY),
    "deepgram": lambda: DeepgramTTSConfig(api_key=KEY),
    "elevenlabs": lambda: ElevenLabsTTSConfig(api_key=KEY),
    "openai": lambda: OpenAITTSConfig(api_key=KEY),
}
TRANSPORTS = {
    "local": LocalTransportConfig(),
    "webrtc": WebRTCTransportConfig(),
    "websocket": WebSocketTransportConfig(),
    "twilio": TwilioTransportConfig(),
}


def _rates(tts: TTSConfig) -> dict[str, int]:
    # OpenAI always sends 24 kHz. The others send what the config asks for.
    openai_rate_hz = PCM16_MONO_24K.sample_rate
    is_openai = isinstance(tts, OpenAITTSConfig)
    return {
        "provider_request_rate_hz": openai_rate_hz if is_openai else tts.sample_rate,
        "transport_output_rate_hz": tts.output_format.sample_rate,
    }


def _for_transport(tts: TTSConfig, transport: object) -> TTSConfig:
    """Return the TTS config that a session on this transport would use."""
    app = VoiceApp(ScriptedAgent(), stt=ScriptedSTT(), tts=tts)
    return resolve(app, transport).tts


def probe() -> dict[str, object]:
    chosen_16k = OpenAITTSConfig(api_key=KEY, output_format=PCM16_MONO_16K)
    return {
        "your_own_16k_on_twilio": _rates(_for_transport(chosen_16k, TRANSPORTS["twilio"])),
        "raw_defaults": {name: _rates(factory()) for name, factory in TTS_FACTORIES.items()},
        "resolved": {
            transport_name: {
                name: _rates(_for_transport(factory(), transport))
                for name, factory in TTS_FACTORIES.items()
            }
            for transport_name, transport in TRANSPORTS.items()
        },
    }


if __name__ == "__main__":
    print(json.dumps(probe(), indent=2))
