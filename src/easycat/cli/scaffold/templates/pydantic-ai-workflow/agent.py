"""Voice workflow that sends each turn to one of two PydanticAI agents."""

from easycat import VoiceApp
from pydantic_ai import Agent
from pydantic_ai.models import Model

from tools import pick_specialist

NAME = "$AGENT_NAME"
INSTRUCTIONS = "$AGENT_INSTRUCTIONS"


class SupportWorkflow:
    """The workflow of one conversation. PydanticAI reads the API key when it is made."""

    def __init__(self, model: Model | str = "openai:gpt-4.1-mini") -> None:
        self.specialists = {
            "billing": Agent(
                model,
                name=f"{NAME} billing",
                system_prompt=f"{INSTRUCTIONS} Handle invoices and plans.",
            ),
            "technical": Agent(
                model,
                name=f"{NAME} technical",
                system_prompt=f"{INSTRUCTIONS} Handle setup and audio.",
            ),
        }

    async def on_user_turn(self, text: str) -> str:
        specialist = self.specialists[pick_specialist(text)]
        return (await specialist.run(text)).output


app = VoiceApp(SupportWorkflow)

if __name__ == "__main__":
    app.run("local")
