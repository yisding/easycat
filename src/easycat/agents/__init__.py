"""The part that thinks: running an agent from any framework in a conversation.

A *bridge* turns one framework's way of running an agent into the events a
session reads. There is one module per framework, and :func:`auto_adapt_agent`
picks the bridge for the object you pass as ``agent=``. An object with only
``async def run(text) -> str`` gets :class:`AgentRunner`.

To support another framework, start from
:class:`~easycat.agents.template.BridgeTemplate` and register it with
:func:`register_agent_detector`. :mod:`easycat.agents.base` holds the contract.

:class:`OpenAIAgentsBridge` is imported when it is first used, because its module loads the
Agents SDK.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from easycat._internal.lazy_exports import lazy_exports

if TYPE_CHECKING:
    from easycat.agents._interruption import journal_interruption as journal_interruption
    from easycat.agents.base import INTERRUPTION_NOTE as INTERRUPTION_NOTE
    from easycat.agents.base import AgentBridge as AgentBridge
    from easycat.agents.base import AgentBridgeEvent as AgentBridgeEvent
    from easycat.agents.base import AgentRecorder as AgentRecorder
    from easycat.agents.base import AgentTurnInput as AgentTurnInput
    from easycat.agents.base import FrameworkStateSnapshot as FrameworkStateSnapshot
    from easycat.agents.factory import auto_adapt_agent as auto_adapt_agent
    from easycat.agents.factory import clear_agent_detectors as clear_agent_detectors
    from easycat.agents.factory import is_reusable_agent_spec as is_reusable_agent_spec
    from easycat.agents.factory import register_agent_detector as register_agent_detector
    from easycat.agents.langchain import LangChainBridge as LangChainBridge
    from easycat.agents.langgraph import LangGraphBridge as LangGraphBridge
    from easycat.agents.llama_agents import LlamaAgentsBridge as LlamaAgentsBridge
    from easycat.agents.openai_agents import OpenAIAgentsBridge as OpenAIAgentsBridge
    from easycat.agents.pydantic_ai import PydanticAIBridge as PydanticAIBridge
    from easycat.agents.responses_api import RemoteResponsesAPIBridge as RemoteResponsesAPIBridge
    from easycat.agents.runner import AgentRunner as AgentRunner
    from easycat.agents.runner import AgentRunnerConfig as AgentRunnerConfig
    from easycat.agents.template import BridgeTemplate as BridgeTemplate
    from easycat.agents.workflow import GenericWorkflowBridge as GenericWorkflowBridge
else:
    __getattr__, __dir__, __all__ = lazy_exports(
        __name__,
        {
            "AgentBridgeEvent": "easycat.agents.base",
            "AgentRecorder": "easycat.agents.base",
            "AgentRunner": "easycat.agents.runner",
            "AgentRunnerConfig": "easycat.agents.runner",
            "AgentTurnInput": "easycat.agents.base",
            "BridgeTemplate": "easycat.agents.template",
            "AgentBridge": "easycat.agents.base",
            "FrameworkStateSnapshot": "easycat.agents.base",
            "GenericWorkflowBridge": "easycat.agents.workflow",
            "INTERRUPTION_NOTE": "easycat.agents.base",
            "LangChainBridge": "easycat.agents.langchain",
            "LangGraphBridge": "easycat.agents.langgraph",
            "LlamaAgentsBridge": "easycat.agents.llama_agents",
            "OpenAIAgentsBridge": "easycat.agents.openai_agents",
            "PydanticAIBridge": "easycat.agents.pydantic_ai",
            "RemoteResponsesAPIBridge": "easycat.agents.responses_api",
            "auto_adapt_agent": "easycat.agents.factory",
            "clear_agent_detectors": "easycat.agents.factory",
            "is_reusable_agent_spec": "easycat.agents.factory",
            "journal_interruption": "easycat.agents._interruption",
            "register_agent_detector": "easycat.agents.factory",
        },
    )
