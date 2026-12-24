"""Chapter 13 — see what each provider and transport choice really configures.

`main.py` changes one or two arguments per combination. This probe builds the same
`EasyConfig` objects and prints the settings that EasyCat picked for you as a result.
The API keys it uses are placeholders: nothing connects to a provider.

    uv run python docs/teaching/13-swap-providers-and-transports/matrix_probe.py
"""

from __future__ import annotations

import json
import os
from unittest.mock import patch

import main as chapter

from easycat import EasyConfig
from easycat.planning import build_provider_plan

PLACEHOLDER_KEYS = {
    "OPENAI_API_KEY": "placeholder",
    "DEEPGRAM_API_KEY": "placeholder",
    "ELEVENLABS_API_KEY": "placeholder",
}
PROVIDER_MIXES = ("openai", "deepgram-eleven")
TRANSPORTS = ("local", "webrtc", "twilio")


def describe(config: EasyConfig) -> dict[str, object]:
    """Pick out the settings that change how a turn feels."""
    speech_format = getattr(config.tts, "audio_format", None) or config.tts.output_format
    # An STT that ends turns itself leaves EasyCat's VAD one job: noticing barge-in.
    vad = build_provider_plan(config).selected["vad"]
    barge_in_only = "barge_in_only" in vad.capabilities
    return {
        "stt": type(config.stt).__name__,
        "tts": type(config.tts).__name__,
        "vad_used_for": "barge-in only" if barge_in_only else "turns and barge-in",
        "smart_turn": config.smart_turn.enabled,
        "echo_cancellation": config.echo_cancellation.enabled,
        "speech_sent_at_hz": speech_format.sample_rate,
    }


def probe() -> dict[str, object]:
    with patch.dict(os.environ, PLACEHOLDER_KEYS):
        cells = {
            f"{mix}-{transport}": describe(
                EasyConfig(
                    agent=object(),
                    transport=chapter.transport_config(transport),
                    **chapter.provider_mix(mix),
                )
            )
            for mix in PROVIDER_MIXES
            for transport in TRANSPORTS
        }
        flux = EasyConfig(
            agent=object(),
            transport=chapter.transport_config("local"),
            stt="deepgram/flux",
            tts="elevenlabs",
        )
    return {"cells": cells, "stt_that_ends_turns_itself": {"deepgram/flux-local": describe(flux)}}


if __name__ == "__main__":
    print(json.dumps(probe(), indent=2))
