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

from easycat.config import EasyConfig

PLACEHOLDER_KEYS = {
    "OPENAI_API_KEY": "placeholder",
    "DEEPGRAM_API_KEY": "placeholder",
    "ELEVENLABS_API_KEY": "placeholder",
}
PROVIDER_MIXES = ("openai", "deepgram-eleven")
TRANSPORTS = ("local", "webrtc", "twilio")


def describe(config: EasyConfig) -> dict[str, object]:
    """Pick out the settings that change how a turn feels."""
    # Making every choice is a step of its own, before EasyCat builds anything.
    chosen = config._resolve()
    speech_format = getattr(chosen.tts, "audio_format", None) or chosen.tts.output_format
    return {
        "stt": type(chosen.stt).__name__,
        "tts": type(chosen.tts).__name__,
        # An STT that ends turns itself leaves EasyCat's VAD one job: noticing barge-in.
        "vad_used_for": "barge-in only" if chosen.stt_ends_turns else "turns and barge-in",
        "smart_turn": chosen.smart_turn.enabled,
        "echo_cancellation": chosen.echo_cancellation.enabled,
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
