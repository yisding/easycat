"""App-first Twilio phone bot: one ``VoiceApp``, one mode switch.

``VoiceApp.run("twilio")`` delegates to the reusable two-listener Twilio server
helper in ``easycat.telephony.twilio_server`` — a raw media WebSocket plus an HTTP
``/twiml`` route. What the bot does on a call (DTMF aggregation, voicemail
detection) is a setting of the app, ``telephony=TelephonyConfig(...)``, not of
the server.

Setup: export OPENAI_API_KEY=...; export TWILIO_STREAM_URL=wss://your-host:8766
       export TWILIO_AUTH_TOKEN=...  # signs/validates the POST /twiml webhook
       # Behind a TLS proxy: export TRUST_PROXY_HEADERS=1
       # Or pin the signed URL: export TWILIO_PUBLIC_TWIML_URL=https://your-host/twiml
       uv sync --extra openai --extra twilio --extra openai-agents --group dev
       uv run easycat doctor
       uv run easycat doctor --env-file .env  # if keys live in .env
       uv run easycat doctor --env-file .env --json  # for parseable checks
Run:   uv run python examples/voice_app_twilio.py
       uv run --env-file .env python examples/voice_app_twilio.py  # if keys live in .env

Point your Twilio number's voice webhook at this server's POST /twiml route.
``POST /twiml`` mints a media stream token on every request, so the webhook is
authenticated by default: ``TWILIO_AUTH_TOKEN`` validates the
``X-Twilio-Signature`` header before a token is issued. Behind a TLS-terminating
proxy, set ``TRUST_PROXY_HEADERS=1`` so the signed public URL is reconstructed
from forwarded headers, or set ``TWILIO_PUBLIC_TWIML_URL`` to the exact public
route used in Twilio's request signature.

For the lower-level FastAPI reference (outbound calls, status callbacks, SMS),
see examples/twilio_app.py.
"""

try:
    from agents import Agent  # type: ignore[import-untyped]
except ImportError as exc:
    raise SystemExit(
        "openai-agents is required. For an app, run: "
        "uv add 'easycat[openai,twilio,openai-agents]'. In this repo, run: "
        "uv sync --extra openai --extra twilio --extra openai-agents --group dev"
    ) from exc

from easycat import TelephonyConfig, VoiceApp

app = VoiceApp(
    Agent(name="assistant", instructions="You are a helpful phone assistant."),
    telephony=TelephonyConfig(enable_dtmf_aggregator=True, enable_voicemail_detector=True),
)

if __name__ == "__main__":
    app.run("twilio")  # Reads TWILIO_STREAM_URL and TWILIO_AUTH_TOKEN.
