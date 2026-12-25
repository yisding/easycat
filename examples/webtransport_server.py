r"""A server for browsers over WebTransport, which is HTTP/3 and not WebRTC.

Setup:
  uv sync --extra openai --extra openai-agents --extra silero-vad --extra webtransport --group dev
  export OPENAI_API_KEY="..."
  # WebTransport always needs a TLS certificate. This one is for your own machine:
  openssl req -x509 -newkey rsa:2048 -keyout key.pem -out cert.pem \
      -days 1 -nodes -subj "/CN=localhost"
Run:
  uv run python examples/webtransport_server.py
  # In a second terminal:
  python -m http.server 8080 --directory examples

Then open http://localhost:8080/webtransport_browser_client.html in Chrome. Chrome does not trust
your certificate, so start it with
``--ignore-certificate-errors-spki-list=<SPKI hash of cert.pem>``.

For a server that others can reach, pass ``host="0.0.0.0", allow_query_token=True`` too, set
EASYCAT_SERVE_TOKEN to a password, and open the client with ``?token=<password>``. Anybody who
sees that address can use your bot.
"""

from agents import Agent

from easycat import VoiceApp

app = VoiceApp(Agent(name="assistant", instructions="You are a helpful voice assistant."))

if __name__ == "__main__":
    app.run("webtransport", certfile="cert.pem", keyfile="key.pem")
