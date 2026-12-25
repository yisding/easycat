"""Voice agent for the browser, built on the OpenAI Agents SDK."""

from agents import Agent, function_tool
from easycat import VoiceApp

from tools import current_time

agent = Agent(
    name="$AGENT_NAME",
    instructions="$AGENT_INSTRUCTIONS",
    tools=[function_tool(current_time)],
)
app = VoiceApp(agent)

if __name__ == "__main__":
    app.run("browser")
