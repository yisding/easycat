#!/usr/bin/env python3
"""Print one nightly job for each extra in ``pyproject.toml``, as a GitHub Actions matrix.

Each entry names the extra, and the tests that must run against the package it installs.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# Extras that the nightly run does not install, and why.
EXCLUDED_EXTRAS: dict[str, str] = {
    "ten-vad": "each user has to accept its license, and CI should not do that for them",
}


_BRIDGE_TESTS = "tests/agents/test_real_sdk_bridge_contracts.py"

# Tests that run an adapter against the real package. They skip when it is
# missing, so the nightly job runs them with ``--fail-on-skip``.
BACKEND_TESTS: dict[str, str] = {
    "langchain": f"{_BRIDGE_TESTS}::TestRealLangChainBridgeContract",
    "langchain-v0": f"{_BRIDGE_TESTS}::TestRealLangChainBridgeContract",
    "langgraph": f"{_BRIDGE_TESTS}::TestRealLangGraphBridgeContract",
    "llama-agents": f"{_BRIDGE_TESTS}::TestRealLlamaAgentsBridgeContract",
    "openai-agents": f"{_BRIDGE_TESTS}::TestRealOpenAIAgentsBridgeContract",
    "pydantic-ai": f"{_BRIDGE_TESTS}::TestRealPydanticAIBridgeContract",
    "pydantic-ai-v2": f"{_BRIDGE_TESTS}::TestRealPydanticAIBridgeContract",
    "browser": "tests/transports/test_webrtc_outbound_audio.py",
    "smart-turn": "tests/perf/test_smart_turn_benchmark.py",
    "webtransport": "tests/transports/test_webtransport_server_protocol.py",
}


def planned_extras() -> list[str]:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    extras = pyproject["project"]["optional-dependencies"]
    return [extra for extra in extras if extra not in EXCLUDED_EXTRAS]


def main() -> None:
    # ``key=value`` shape so the workflow can append straight to $GITHUB_OUTPUT.
    cells = [
        {"extra": extra, "backend_tests": BACKEND_TESTS.get(extra, "")}
        for extra in planned_extras()
    ]
    print(f"include={json.dumps(cells)}")


if __name__ == "__main__":
    main()
