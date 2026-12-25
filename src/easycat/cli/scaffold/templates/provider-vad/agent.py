"""Try the custom VAD provider with a microphone and a speaker."""

from agents import Agent
from easycat import VoiceApp

from custom_vad import register

register()  # An app that installs this package does not need it: pyproject.toml has an entry point.

agent = Agent(
    name="$AGENT_NAME",
    instructions="$AGENT_INSTRUCTIONS",
)
app = VoiceApp(agent, vad="energy")

if __name__ == "__main__":
    app.run("local")
