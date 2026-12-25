"""Try the custom TTS provider with a microphone and a speaker."""

from agents import Agent
from easycat import VoiceApp

from custom_tts import register

register()  # An app that installs this package does not need it: pyproject.toml has an entry point.

agent = Agent(
    name="$AGENT_NAME",
    instructions="$AGENT_INSTRUCTIONS",
)
app = VoiceApp(agent, tts="tone")

if __name__ == "__main__":
    app.run("local")
