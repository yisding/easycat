"""Try the custom STT provider in a live mic session."""

from agents import Agent
from easycat.config import EasyConfig
from easycat.helpers import run

from custom_stt import register

AGENT_NAME = "$AGENT_NAME"
INSTRUCTIONS = "$AGENT_INSTRUCTIONS"

register()


def make_agent() -> Agent:
    """Build this project's agent; tests import it, so keep it side-effect free."""
    return Agent(name=AGENT_NAME, instructions=INSTRUCTIONS)


def make_config() -> EasyConfig:
    """Wire the agent into a voice config using the custom STT. No mic opens until run()."""
    return EasyConfig.mic(stt="scripted", agent=make_agent())


if __name__ == "__main__":
    run(make_config())
