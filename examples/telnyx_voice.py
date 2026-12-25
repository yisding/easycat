"""Telnyx Call Control voice agent with per-call EasyCat sessions.

Setup:
  Run:   uv run python examples/telnyx_voice.py
  Run with .env:  uv run --env-file .env python examples/telnyx_voice.py
  uv run easycat doctor
  uv run easycat doctor --env-file .env
  uv run easycat doctor --env-file .env --json
  export OPENAI_API_KEY="..."
  export TELNYX_STREAM_URL="wss://your-public-host:8766"
  export TELNYX_API_KEY="..."           # Call Control Bearer token
  export TELNYX_PUBLIC_KEY="..."        # Ed25519 public key from the portal
  export TELNYX_STREAM_TOKEN_SECRET="..."  # optional, pins stream-token signing key
  uv sync --extra openai --extra telnyx --extra openai-agents --group dev
  uv run easycat doctor --env-file .env
  uv run --env-file .env python examples/telnyx_voice.py
"""

from agents import Agent  # type: ignore[import-untyped]

from easycat import VoiceApp

app = VoiceApp(
    Agent(name="assistant", instructions="You are a helpful phone assistant."),
    stt="openai",
    tts="openai",
)

if __name__ == "__main__":
    app.run("telnyx")
