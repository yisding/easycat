"""Every built-in agent bridge must run every lifecycle scenario that can apply to it."""

from __future__ import annotations

import pytest

from easycat.integrations import agents
from tests._lifecycle.bridges import ALL_BRIDGE_LIFECYCLE_SCENARIOS, BridgeLifecycleScenarioSuite
from tests.integrations.agents import (
    test_bridge_lifecycle_credential_free as credential_free,
)
from tests.integrations.agents import (
    test_bridge_lifecycle_langchain_langgraph as langchain_langgraph,
)
from tests.integrations.agents import test_bridge_lifecycle_llama_agents as llama_agents
from tests.integrations.agents import test_bridge_lifecycle_openai_agents as openai_agents
from tests.integrations.agents import test_bridge_lifecycle_pydantic_ai as pydantic_ai

SUITES: dict[str, type[BridgeLifecycleScenarioSuite]] = {
    "GenericWorkflowBridge": credential_free.TestGenericWorkflowBridgeLifecycleScenarios,
    "LangChainBridge": langchain_langgraph.TestLangChainBridgeLifecycleScenarios,
    "LangGraphBridge": langchain_langgraph.TestLangGraphBridgeLifecycleScenarios,
    "LlamaAgentsBridge": llama_agents.TestLlamaAgentsBridgeLifecycleScenarios,
    "OpenAIAgentsBridge": openai_agents.TestOpenAIAgentsBridgeLifecycleScenarios,
    "PydanticAIBridge": pydantic_ai.TestPydanticAIBridgeLifecycleScenarios,
    "RemoteResponsesAPIBridge": credential_free.TestRemoteResponsesAPIBridgeLifecycleScenarios,
}

NOT_APPLICABLE = {
    ("GenericWorkflowBridge", "unknown_event_tolerance"): (
        "it reads what the user's workflow returns, so no provider event reaches it"
    ),
    ("LlamaAgentsBridge", "interruption_prior_turn_isolation"): (
        "it passes an interruption to the next start event and never rewrites assistant history"
    ),
}


def test_every_exported_bridge_has_a_lifecycle_suite() -> None:
    exported = {name for name in agents.__all__ if name.endswith("Bridge")}

    assert set(SUITES) == exported - {"ExternalAgentBridge"}


@pytest.mark.parametrize("bridge", SUITES)
def test_bridge_runs_every_scenario_that_applies(bridge: str) -> None:
    excused = {scenario for name, scenario in NOT_APPLICABLE if name == bridge}
    suite = SUITES[bridge]

    assert suite.applicable_scenarios == ALL_BRIDGE_LIFECYCLE_SCENARIOS - excused
    for scenario in suite.applicable_scenarios:
        assert callable(getattr(suite, f"test_{scenario}"))
