"""Agent framework bridge integrations.

Public surface for application authors: the bridge classes, the runner
wrapper, the ``AgentTurnInput`` / ``AgentBridgeEvent`` protocol types,
and the ``auto_adapt_agent`` factory.

Bridge *authors* start from
:class:`~easycat.agents.template.BridgeTemplate` (the
starter base class that owns the boilerplate) and register detection
via :func:`register_agent_detector`.  The types required to implement
that contract are re-exported here; additional low-level primitives live
in :mod:`easycat.agents.base`.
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
