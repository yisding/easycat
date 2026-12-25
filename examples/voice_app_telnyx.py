"""App-first Telnyx phone bot: one ``VoiceApp``, one mode switch.

``VoiceApp.run("telnyx")`` delegates to the reusable two-listener Telnyx server
helper in ``easycat.telephony.telnyx_server`` — an aiohttp ``POST /telnyx``
webhook plus a raw media WebSocket. What the bot does on a call (DTMF
aggregation, voicemail detection) is a setting of the app,
``telephony=TelephonyConfig(...)``, not of the server.

Setup: export OPENAI_API_KEY=...; export TELNYX_STREAM_URL=wss://your-host:8766
       export TELNYX_API_KEY=...      # answers calls via Call Control
       export TELNYX_PUBLIC_KEY=...   # Ed25519 key verifying POST /telnyx deliveries
       uv sync --extra openai --extra telnyx --extra openai-agents --group dev
       uv run easycat doctor
       uv run easycat doctor --env-file .env  # if keys live in .env
       uv run easycat doctor --env-file .env --json  # for parseable checks
Run:   uv run python examples/voice_app_telnyx.py
       uv run --env-file .env python examples/voice_app_telnyx.py  # if keys live in .env

Point your Call Control application's webhook at this server's POST /telnyx
route. Unlike Twilio, Telnyx signs only the HTTP webhook (Ed25519 over
``{timestamp}|{raw_body}``); the media WebSocket handshake carries no
signature, so each verified ``call.initiated`` mints a one-time call-bound
stream token that the answer command embeds in ``stream_url``.

For the lower-level FastAPI reference (outbound calls, status callbacks), see
examples/telnyx_app.py.
"""

try:
    from agents import Agent  # type: ignore[import-untyped]
except ImportError as exc:
    raise SystemExit(
        "openai-agents is required. For an app, run: "
        "uv add 'easycat[openai,telnyx,openai-agents]'. In this repo, run: "
        "uv sync --extra openai --extra telnyx --extra openai-agents --group dev"
    ) from exc

from easycat import TelephonyConfig, VoiceApp

app = VoiceApp(
    Agent(name="assistant", instructions="You are a helpful phone assistant."),
    telephony=TelephonyConfig(enable_dtmf_aggregator=True, enable_voicemail_detector=True),
)

if __name__ == "__main__":
    app.run("telnyx")  # Reads TELNYX_STREAM_URL, TELNYX_API_KEY and TELNYX_PUBLIC_KEY.
