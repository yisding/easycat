"""One ``VoiceApp`` that runs anywhere: describe the bot once, then say where.

    app.run("browser")     # a web page that talks to the bot
    app.run("local")       # your microphone and speakers
    app.run("websocket")   # a server for your own client

Setup: export OPENAI_API_KEY=...; uv sync --extra quickstart --extra browser --group dev
       uv run easycat doctor
       uv run easycat doctor --env-file .env  # if keys live in .env
       uv run easycat doctor --env-file .env --json  # for parseable checks
Run:   uv run python examples/voice_app.py
       uv run --env-file .env python examples/voice_app.py  # if keys live in .env
       uv run easycat serve examples/voice_app.py websocket # pick the place from the CLI

Then open the printed URL (`Open http://localhost:8080`) and click Start.
"""

try:
    from agents import Agent  # type: ignore[import-untyped]
except ImportError as exc:
    raise SystemExit(
        "openai-agents and aiortc are required. For an app, run: "
        "uv add 'easycat[quickstart,browser]'. In this repo, run: "
        "uv sync --extra quickstart --extra browser --group dev"
    ) from exc

from easycat import VoiceApp

app = VoiceApp(Agent(name="assistant", instructions="You are a helpful voice assistant."))

if __name__ == "__main__":
    # Change one word to run it somewhere else: "local", "text" or "websocket".
    app.run("browser")

# Next, try (change one token):
#   print(app.check("browser"))   what this bot uses there, and what is missing
#   app.run("local")              talk over your mic/speakers, no browser
#   app.run("text")               type to it, no audio
#   app.run("websocket")          a server for your own client
#   app.run("twilio")             real phone calls (needs the twilio extra +
#                                 TWILIO_STREAM_URL + TWILIO_AUTH_TOKEN; see
#                                 examples/voice_app_twilio.py)
#   VoiceApp(..., stt="deepgram/nova-2", tts="elevenlabs")   swap providers
#   uv run easycat serve examples/voice_app.py   the same app, started from the CLI
