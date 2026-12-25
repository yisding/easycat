"""Chapter 13 — see what each provider and transport choice really configures.

`main.py` changes one or two words per combination. This probe builds the same apps and
prints the settings that EasyCat picks for them as a result. The API keys it uses are
placeholders: nothing connects to a provider.

    uv run python docs/teaching/13-swap-providers-and-transports/matrix_probe.py
"""

from __future__ import annotations

import json

import main as chapter

from easycat import VoiceApp
from easycat.server import BrowserServerConfig, TwilioServerConfig
from easycat.session._resolve import resolve
from easycat.testing import ScriptedAgent
from easycat.transports import LocalTransportConfig

PLACEHOLDER_KEYS = {
    "OPENAI_API_KEY": "placeholder",
    "DEEPGRAM_API_KEY": "placeholder",
    "ELEVENLABS_API_KEY": "placeholder",
}
PROVIDER_MIXES = ("openai", "deepgram-eleven")
#: What connects one caller in each place.
TRANSPORTS = {
    "local": LocalTransportConfig(),
    "browser": BrowserServerConfig().transport_config(),
    "twilio": TwilioServerConfig().transport_config(),
}


def describe(mix: dict[str, str], transport: object) -> dict[str, object]:
    """Pick out the settings that change how a turn feels."""
    app = VoiceApp(ScriptedAgent(), **mix)
    # Every session starts with this step: make each choice, before anything is built.
    chosen = resolve(app, transport, PLACEHOLDER_KEYS)
    return {
        "stt": type(chosen.stt).__name__,
        "tts": type(chosen.tts).__name__,
        # An STT that ends turns itself leaves EasyCat's VAD one job: noticing barge-in.
        "vad_used_for": "barge-in only" if chosen.stt_ends_turns else "turns and barge-in",
        "smart_turn": chosen.smart_turn.enabled,
        "echo_cancellation": chosen.echo_cancellation.enabled,
        "speech_sent_at_hz": chosen.tts.output_format.sample_rate,
    }


def probe() -> dict[str, object]:
    cells = {
        f"{mix}-{name}": describe(chapter.PROVIDER_MIXES[mix], transport)
        for mix in PROVIDER_MIXES
        for name, transport in TRANSPORTS.items()
    }
    flux = describe({"stt": "deepgram/flux", "tts": "elevenlabs"}, TRANSPORTS["local"])
    return {"cells": cells, "stt_that_ends_turns_itself": {"deepgram/flux-local": flux}}


if __name__ == "__main__":
    print(json.dumps(probe(), indent=2))
