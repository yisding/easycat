"""Phone agent for Twilio, built on the OpenAI Agents SDK."""

from agents import Agent, function_tool
from easycat import VoiceApp

from tools import take_message

agent = Agent(
    name="$AGENT_NAME",
    instructions="$AGENT_INSTRUCTIONS",
    tools=[function_tool(take_message)],
)
app = VoiceApp(agent)

if __name__ == "__main__":
    app.run("twilio")
