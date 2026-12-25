"""Chat with an agent in the terminal, to work on what it says before giving it a voice."""

from agents import Agent
from easycat import VoiceApp

agent = Agent(
    name="$AGENT_NAME",
    instructions="$AGENT_INSTRUCTIONS",
)
app = VoiceApp(agent)

if __name__ == "__main__":
    app.run("text")
