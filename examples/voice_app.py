"""One bot that runs anywhere: describe it once, then say where.

Setup:
  uv sync --extra quickstart --extra browser --group dev
  export OPENAI_API_KEY="..."
Run:
  uv run python examples/voice_app.py

Then open http://localhost:8080 and click Start.

Change one word in the last line to run the same bot somewhere else:

  app.run("local")       your microphone and speakers
  app.run("text")        type to it in the terminal, without audio
  app.run("websocket")   a server for your own client
  app.run("twilio")      real phone calls, with the "twilio" extra and a phone number

``print(app.check("twilio"))`` says what is still missing for a place.
"""

try:
    from agents import Agent  # type: ignore[import-untyped]
except ImportError as exc:
    raise SystemExit(
        "This example needs the OpenAI Agents SDK. In this repo, run: "
        "uv sync --extra quickstart --extra browser --group dev"
    ) from exc

from easycat import VoiceApp

agent = Agent(name="assistant", instructions="You are a helpful voice assistant.")
app = VoiceApp(agent, greeting="Hi! How can I help?")

if __name__ == "__main__":
    app.run("browser")
