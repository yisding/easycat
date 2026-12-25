"""Chapter 13 — swap providers and transports.

One bot, two choices on the command line:

    --provider-mix openai            OpenAI Realtime STT + OpenAI TTS
    --provider-mix deepgram-eleven   Deepgram STT + ElevenLabs TTS

    --transport local                your microphone and speaker
    --transport browser              a web page, over WebRTC
    --transport twilio               a phone call

Start with the local transport and change only the providers:

    uv run python docs/teaching/13-swap-providers-and-transports/main.py \\
        --provider-mix openai --transport local
    uv run python docs/teaching/13-swap-providers-and-transports/main.py \\
        --provider-mix deepgram-eleven --transport local

Then keep the providers and change the transport. Open the address it prints:

    uv run python docs/teaching/13-swap-providers-and-transports/main.py \\
        --provider-mix openai --transport browser

A phone call also needs a Twilio number and a public address. The script says what is
missing, and docs/reference/telephony.md explains how to get it.

Dependencies:
    uv sync --extra quickstart --group dev
    For the browser: --extra browser
    For Twilio: --extra twilio
    OPENAI_API_KEY (always)
    DEEPGRAM_API_KEY, ELEVENLABS_API_KEY (for the deepgram-eleven mix)
    TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_STREAM_URL (for the twilio transport)
    Add `--env-file .env` after `uv run` if your keys live in `.env`.
"""

from __future__ import annotations

import argparse
import os
import shlex
from pathlib import Path

from easycat import TelephonyConfig, VoiceApp

RUNS_DIR = Path(__file__).parent / "runs"

#: The parts that hear and speak, by name. `VoiceApp` turns each name into a provider.
PROVIDER_MIXES = {
    # "openai" alone would pick the batch STT, which starts work after you stop talking.
    "openai": {"stt": "openai-realtime", "tts": "openai"},
    "deepgram-eleven": {"stt": "deepgram/nova-2", "tts": "elevenlabs"},
}


def build_agent() -> object:
    """The same agent in every combination. It only ever sees text."""
    from agents import Agent  # type: ignore[import-untyped]

    return Agent(
        name="assistant",
        instructions="You are a helpful voice assistant. Keep replies brief.",
    )


def telephony_config(transport: str) -> TelephonyConfig | None:
    """Let the bot hang up or transfer a real call. Only a phone line needs this."""
    if transport != "twilio":
        return None
    account_sid = os.getenv("TWILIO_ACCOUNT_SID", "")
    auth_token = os.getenv("TWILIO_AUTH_TOKEN", "")
    if not account_sid or not auth_token:
        raise SystemExit("Twilio actions need TWILIO_ACCOUNT_SID + TWILIO_AUTH_TOKEN.")

    from easycat.telephony import TwilioSessionActionConfig

    return TelephonyConfig(
        twilio_actions=TwilioSessionActionConfig(
            account_sid=account_sid,
            auth_token=auth_token,
        )
    )


def measurement_command(recordings: Path) -> str | None:
    """The `easycat latency` command for the newest recording in a directory."""
    newest = max(recordings.glob("*.zip"), key=lambda path: path.stat().st_mtime, default=None)
    if newest is None:
        return None
    if newest.is_relative_to(Path.cwd()):
        newest = newest.relative_to(Path.cwd())
    return shlex.join(["uv", "run", "easycat", "latency", str(newest)])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider-mix", choices=tuple(PROVIDER_MIXES), default="openai")
    ap.add_argument("--transport", choices=("local", "browser", "twilio"), default="local")
    args = ap.parse_args()

    if not os.getenv("OPENAI_API_KEY"):
        raise SystemExit("Set OPENAI_API_KEY.")

    recordings = RUNS_DIR / f"{args.provider_mix}-{args.transport}"
    app = VoiceApp(
        build_agent(),
        telephony=telephony_config(args.transport),
        record_to=recordings,  # one file per call, written when the call is over
        **PROVIDER_MIXES[args.provider_mix],
    )
    app.run(args.transport)  # until Ctrl-C

    if command := measurement_command(recordings):
        print(f"Measure the last call with:\n  {command}")


if __name__ == "__main__":
    main()
