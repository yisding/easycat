"""The part that thinks: running an agent from any framework in a conversation.

A *bridge* turns one framework's way of running an agent into the events a
session reads. There is one module per framework, and :func:`auto_adapt_agent`
picks the bridge for the object you pass as ``agent=``. An object with only
``async def run(text) -> str`` gets :class:`AgentRunner`.

To support another framework, start from
:class:`~easycat.agents.template.BridgeTemplate` and register it with
:func:`register_agent_detector`. :mod:`easycat.agents.base` holds the contract.
"""

from easycat.agents._interruption import journal_interruption
from easycat.agents.base import (
    INTERRUPTION_NOTE,
    AgentBridgeEvent,
    AgentRecorder,
    AgentTurnInput,
    ExternalAgentBridge,
    FrameworkStateSnapshot,
)
from easycat.agents.factory import (
    auto_adapt_agent,
    clear_agent_detectors,
    is_reusable_agent_spec,
    register_agent_detector,
)
from easycat.agents.langchain import LangChainBridge
from easycat.agents.langgraph import LangGraphBridge
from easycat.agents.llama_agents import LlamaAgentsBridge
from easycat.agents.openai_agents import OpenAIAgentsBridge
from easycat.agents.pydantic_ai import PydanticAIBridge
from easycat.agents.responses_api import RemoteResponsesAPIBridge
from easycat.agents.runner import AgentRunner, AgentRunnerConfig
from easycat.agents.template import BridgeTemplate
from easycat.agents.workflow import GenericWorkflowBridge

__all__ = [  # noqa: RUF022 public extension surface order is documented
    "AgentBridgeEvent",
    "AgentRecorder",
    "AgentRunner",
    "AgentRunnerConfig",
    "AgentTurnInput",
    "BridgeTemplate",
    "ExternalAgentBridge",
    "FrameworkStateSnapshot",
    "GenericWorkflowBridge",
    "INTERRUPTION_NOTE",
    "LangChainBridge",
    "LangGraphBridge",
    "LlamaAgentsBridge",
    "OpenAIAgentsBridge",
    "PydanticAIBridge",
    "RemoteResponsesAPIBridge",
    "auto_adapt_agent",
    "clear_agent_detectors",
    "is_reusable_agent_spec",
    "journal_interruption",
    "register_agent_detector",
]
