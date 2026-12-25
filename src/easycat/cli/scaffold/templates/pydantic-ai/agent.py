"""Voice agent built on PydanticAI."""

from easycat import VoiceApp
from pydantic_ai import Agent
from pydantic_ai.models import Model

from tools import current_time


def make_agent(model: Model | str = "openai:gpt-4.1-mini") -> Agent:
    """Make the agent of one conversation. PydanticAI reads the API key here."""
    return Agent(
        model,
        name="$AGENT_NAME",
        system_prompt="$AGENT_INSTRUCTIONS",
        tools=[current_time],
    )


app = VoiceApp(make_agent)

if __name__ == "__main__":
    app.run("local")
