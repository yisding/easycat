"""Select and attest the real-SDK bridge contract for an extras-matrix cell."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts._extras_evidence import EvidenceSuite  # noqa: E402

BRIDGE_CONTRACT_NODES = {
    "langchain": (
        "tests/integrations/agents/test_real_sdk_bridge_contracts.py"
        "::TestRealLangChainBridgeContract"
    ),
    "langchain-v0": (
        "tests/integrations/agents/test_real_sdk_bridge_contracts.py"
        "::TestRealLangChainBridgeContract"
    ),
    "langgraph": (
        "tests/integrations/agents/test_real_sdk_bridge_contracts.py"
        "::TestRealLangGraphBridgeContract"
    ),
    "llama-agents": (
        "tests/integrations/agents/test_real_sdk_bridge_contracts.py"
        "::TestRealLlamaAgentsBridgeContract"
    ),
    "openai-agents": (
        "tests/integrations/agents/test_real_sdk_bridge_contracts.py"
        "::TestRealOpenAIAgentsBridgeContract"
    ),
    "pydantic-ai": (
        "tests/integrations/agents/test_real_sdk_bridge_contracts.py"
        "::TestRealPydanticAIBridgeContract"
    ),
    "pydantic-ai-v2": (
        "tests/integrations/agents/test_real_sdk_bridge_contracts.py"
        "::TestRealPydanticAIBridgeContract"
    ),
}

SUITE = EvidenceSuite(name="bridge", description=__doc__, nodes=BRIDGE_CONTRACT_NODES)

if __name__ == "__main__":
    raise SystemExit(SUITE.main())
