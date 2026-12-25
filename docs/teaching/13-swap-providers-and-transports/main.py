"""Chapter 13 — swap providers and transports.

One bot, two choices on the command line:

    --provider-mix openai            OpenAI Realtime STT + OpenAI TTS
    --provider-mix deepgram-eleven   Deepgram STT + ElevenLabs TTS

    --transport local                your microphone and speaker
    --transport webrtc               a browser tab
    --transport twilio               a phone call

Start with the local transport and change only the providers:

    uv run python docs/teaching/13-swap-providers-and-transports/main.py \\
        --provider-mix openai --transport local
    uv run python docs/teaching/13-swap-providers-and-transports/main.py \\
        --provider-mix deepgram-eleven --transport local

Then keep the providers and change the transport. Open
http://localhost:8080/webrtc_client.html once this is running:

    uv run python docs/teaching/13-swap-providers-and-transports/main.py \\
        --provider-mix openai --transport webrtc

A phone call also needs a public address and a webhook that points Twilio at this
process. `examples/twilio_app.py` has both; read it before you try `--transport twilio`.

Dependencies:
    uv sync --extra quickstart --group dev
    For deepgram-eleven: --extra deepgram --extra elevenlabs
    For WebRTC: --extra browser
    For Twilio: --extra twilio
    OPENAI_API_KEY (always)
    DEEPGRAM_API_KEY, ELEVENLABS_API_KEY (for the deepgram-eleven mix)
    TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN (for the twilio transport)
    uv run easycat doctor
    uv run easycat doctor --env-file .env         # if keys live in .env
    uv run easycat doctor --env-file .env --json  # for parseable checks
    Add `--env-file .env` after `uv run` on script commands if keys live in `.env`.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import shlex
import time
from pathlib import Path

from easycat.bundles import export_debug_bundle
from easycat.config import EasyConfig, create_session
from easycat.helpers import attach_runtime_feedback, wait_for_shutdown_signal
from easycat.transports import LocalTransportConfig

RUNS_DIR = Path(__file__).parent / "runs"


def _display_path(path: Path) -> Path:
    try:
        return path.relative_to(Path.cwd())
    except ValueError:
        return path


def measurement_commands(path: Path) -> tuple[str, str]:
    """The two `easycat latency` commands that read this recording."""
    base = ["uv", "run", "easycat", "latency", str(_display_path(path))]
    return (
        shlex.join(base),
        shlex.join([*base, "--json"]),
    )


def build_agent() -> object:
    """The same agent in every combination. It only ever sees text."""
    from agents import Agent  # type: ignore[import-untyped]

    return Agent(
        name="assistant",
        instructions="You are a helpful voice assistant. Keep replies brief.",
    )


def transport_config(name: str):
    if name == "local":
        return LocalTransportConfig()
    if name == "webrtc":
        # Needs `uv sync --extra browser --group dev`. The transport starts a small web
        # server on 127.0.0.1:8080. It serves the demo page, and the page and this
        # process use it to agree on how to exchange audio.
        from easycat.transports import WebRTCTransportConfig

        return WebRTCTransportConfig()
    if name == "twilio":
        # Needs `uv sync --extra twilio --group dev`. Twilio opens a WebSocket to this
        # process for each call. `examples/twilio_app.py` shows the webhook that tells
        # Twilio where to connect.
        from easycat.transports.twilio import TwilioTransportConfig

        return TwilioTransportConfig()
    raise SystemExit(f"Unknown transport: {name}")


def telephony_config(name: str):
    """Let the bot hang up or transfer a real call. Only a phone line needs this."""
    if name != "twilio":
        return None
    account_sid = os.getenv("TWILIO_ACCOUNT_SID", "")
    auth_token = os.getenv("TWILIO_AUTH_TOKEN", "")
    if not account_sid or not auth_token:
        raise SystemExit("Twilio actions need TWILIO_ACCOUNT_SID + TWILIO_AUTH_TOKEN.")

    from easycat import TelephonyConfig
    from easycat.telephony import TwilioSessionActionConfig

    return TelephonyConfig(
        twilio_actions=TwilioSessionActionConfig(
            account_sid=account_sid,
            auth_token=auth_token,
        )
    )


def provider_mix(name: str) -> dict:
    """Name the STT and TTS. `EasyConfig` turns each string into a provider config."""
    if name == "openai":
        # "openai" alone would pick the batch STT, which starts work after you stop talking.
        return {"stt": "openai-realtime", "tts": "openai"}
    if name == "deepgram-eleven":
        if not os.getenv("DEEPGRAM_API_KEY") or not os.getenv("ELEVENLABS_API_KEY"):
            raise SystemExit("deepgram-eleven mix needs DEEPGRAM_API_KEY + ELEVENLABS_API_KEY.")
        return {"stt": "deepgram/nova-2", "tts": "elevenlabs"}
    raise SystemExit(f"Unknown provider mix: {name}")


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider-mix", choices=("openai", "deepgram-eleven"), default="openai")
    ap.add_argument("--transport", choices=("local", "webrtc", "twilio"), default="local")
    args = ap.parse_args()

    if not os.getenv("OPENAI_API_KEY"):
        raise SystemExit("Set OPENAI_API_KEY.")

    tag = f"{args.provider_mix}-{args.transport}"
    print(f"=== {tag} ===")

    mix = provider_mix(args.provider_mix)
    config = EasyConfig(
        agent=build_agent(),
        transport=transport_config(args.transport),
        telephony=telephony_config(args.transport),
        debug="light",  # keep a journal in memory so there is something to export
        **mix,
    )
    session = create_session(config)
    attach_runtime_feedback(session)

    try:
        async with session:
            print("Session started. Talk (or connect a client).  Ctrl-C to stop.\n")
            await wait_for_shutdown_signal(session)
    finally:
        # The session has stopped by now, but its journal can still be read.
        RUNS_DIR.mkdir(exist_ok=True)
        path = RUNS_DIR / f"ch13-{tag}-{int(time.time())}.bundle"
        try:
            export_debug_bundle(session, path, overwrite=True)
            print(f"Wrote bundle → {_display_path(path)}")
            human_command, json_command = measurement_commands(path)
            print("Measure it with:")
            print(f"  {human_command}")
            print(f"  {json_command}")
        except Exception as exc:  # noqa: BLE001 — teaching script
            print(f"(no bundle written: {exc})")


if __name__ == "__main__":
    asyncio.run(main())
