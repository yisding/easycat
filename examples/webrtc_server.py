r"""A bot on a web page that you put on a server of your own.

``ec2_webrtc/deploy.sh`` installs this file on an EC2 machine, with a TURN server. On your own
machine, ``voice_app.py`` is all you need.

Setup:
  uv sync --extra openai --extra openai-agents --extra silero-vad --extra browser --extra aec \
      --group dev
  export OPENAI_API_KEY="..."
  export SIGNALING_HOST="0.0.0.0"  # optional; without it, only this machine can connect
  export SIGNALING_PORT="8080"  # optional
  export EASYCAT_SERVE_TOKEN="..."  # a password; needed with SIGNALING_HOST
  export TURN_SERVER_URL="turn:turn.example.com:3478"  # optional, for callers behind a firewall
  export TURN_USERNAME="..."
  export TURN_CREDENTIAL="..."
Run:
  uv run python examples/webrtc_server.py

Then open the address that it prints, with the password after ``#token=``. A browser gives a page
the microphone only on localhost or over HTTPS, so put nginx or Caddy with a TLS certificate in
front of a public server.

The browser never sees the TURN password: only the server relays its audio. A browser that needs
a relay too needs WEBRTC_EXPOSE_ICE_CREDENTIALS=1. Use that only with a password that expires soon.
"""

import os

from agents import Agent  # type: ignore[import-untyped]

from easycat import VoiceApp

app = VoiceApp(Agent(name="assistant", instructions="You are a helpful voice assistant."))

if __name__ == "__main__":
    app.run(
        "browser",
        host=os.getenv("SIGNALING_HOST", "127.0.0.1"),
        port=int(os.getenv("SIGNALING_PORT", "8080")),
        max_sessions=int(os.getenv("WEBRTC_MAX_SESSIONS", "64")),
    )
