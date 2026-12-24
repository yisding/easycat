#!/usr/bin/env python3
"""Emit the nightly extras install matrix from ``[project.optional-dependencies]``.

The nightly ``extras-plan`` job feeds the single output line into a GitHub
Actions matrix, so an extra added to ``pyproject.toml`` is install-tested with
no workflow edit. Each entry names the extra and, for the extras in
:data:`BACKEND_TESTS`, the tests that must run against the installed package.

Deliberate exclusions live in :data:`EXCLUDED_EXTRAS` with the reason recorded
next to each name; an exclusion that no longer matches a declared extra is
caught by ``tests/test_extras_matrix.py``.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# Extras deliberately left out of the nightly install matrix.
EXCLUDED_EXTRAS: dict[str, str] = {
    # Decision (2026-06-09): TEN VAD ships under a non-permissive license and
    # the project deliberately does not vendor its binaries. Installing it in
    # project CI would make the project itself — not an opting-in end user —
    # accept those license terms nightly, so install coverage stays an
    # end-user opt-in. Revisit if the upstream license changes.
    "ten-vad": "non-permissive license; install acceptance stays an end-user opt-in",
}


_BRIDGE_TESTS = "tests/integrations/agents/test_real_sdk_bridge_contracts.py"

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
    "webrtc": "tests/transports/test_webrtc_outbound_audio.py",
    "webtransport": "tests/transports/test_webtransport_server_protocol.py",
}


def optional_extras(pyproject_path: Path | None = None) -> list[str]:
    """Every extra declared in ``[project.optional-dependencies]``."""
    path = pyproject_path or REPO_ROOT / "pyproject.toml"
    pyproject = tomllib.loads(path.read_text(encoding="utf-8"))
    return list(pyproject["project"]["optional-dependencies"])


def planned_extras(pyproject_path: Path | None = None) -> list[str]:
    """Extras the nightly matrix install-tests (declared minus documented exclusions)."""
    return [extra for extra in optional_extras(pyproject_path) if extra not in EXCLUDED_EXTRAS]


def main() -> None:
    # ``key=value`` shape so the workflow can append straight to $GITHUB_OUTPUT.
    cells = [
        {"extra": extra, "backend_tests": BACKEND_TESTS.get(extra, "")}
        for extra in planned_extras()
    ]
    print(f"include={json.dumps(cells)}")


if __name__ == "__main__":
    main()
