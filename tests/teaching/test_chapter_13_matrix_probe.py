from __future__ import annotations

import json
import sys
from pathlib import Path

from tests.teaching import _script_runner as script_runner

ROOT = Path(__file__).resolve().parents[2]
PROBE = ROOT / "docs" / "teaching" / "13-swap-providers-and-transports" / "matrix_probe.py"


def test_matrix_probe_shows_the_settings_each_transport_changes() -> None:
    completed = script_runner.run(
        [sys.executable, str(PROBE)],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    payload = json.loads(completed.stdout)

    providers = {
        "openai": ("OpenAIRealtimeSTTConfig", "OpenAITTSConfig"),
        "deepgram-eleven": ("DeepgramSTTConfig", "ElevenLabsTTSConfig"),
    }
    transports = {
        "local": {"smart_turn": True, "echo_cancellation": True, "speech_sent_at_hz": 24_000},
        "browser": {"smart_turn": False, "echo_cancellation": True, "speech_sent_at_hz": 16_000},
        "twilio": {"smart_turn": False, "echo_cancellation": False, "speech_sent_at_hz": 8_000},
    }
    assert payload["cells"] == {
        f"{mix}-{transport}": {
            "stt": stt,
            "tts": tts,
            "vad_used_for": "turns and barge-in",
            **settings,
        }
        for mix, (stt, tts) in providers.items()
        for transport, settings in transports.items()
    }
    flux = payload["stt_that_ends_turns_itself"]["deepgram/flux-local"]
    assert flux["vad_used_for"] == "barge-in only"
    assert flux["smart_turn"] is False
