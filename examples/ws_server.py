"""A WebSocket server for your own client. The Docker image in ``docker/`` runs this file.

A client sends its microphone as raw PCM16 audio, mono, at 16 kHz, and plays what comes back.
``ws_browser_client.html`` is such a client.

Setup:
  uv sync --extra openai --extra openai-agents --extra silero-vad --group dev
  export OPENAI_API_KEY="..."
Run:
  uv run python examples/ws_server.py
  # In a second terminal. Then open http://localhost:8080/ws_browser_client.html
  python -m http.server 8080 --directory examples

For a server that others can reach, set EASYCAT_WS_HOST to 0.0.0.0 and EASYCAT_SERVE_TOKEN to a
password. Each client then sends the header ``Authorization: Bearer <password>``. A web page
cannot send that header. EASYCAT_WS_ALLOW_QUERY_TOKEN=1 lets it connect to
``ws://localhost:8765?token=<password>`` instead, but addresses end up in logs, so use that only
on your own machine.
"""

import os

from agents import Agent

from easycat import VoiceApp

app = VoiceApp(Agent(name="assistant", instructions="You are a helpful voice assistant."))

if __name__ == "__main__":
    app.run(
        "websocket",
        host=os.getenv("EASYCAT_WS_HOST", "127.0.0.1"),
        port=int(os.getenv("EASYCAT_WS_PORT", "8765")),
        max_sessions=int(os.getenv("EASYCAT_WS_MAX_SESSIONS", "64")),
        allow_query_token=os.getenv("EASYCAT_WS_ALLOW_QUERY_TOKEN") == "1",
    )
