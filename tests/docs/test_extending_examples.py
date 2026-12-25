"""The complete examples in the extending guides keep the contract that they teach."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from easycat.testing import (
    AgentBridgeContractSuite,
    STTProviderContractSuite,
    TransportContractSuite,
    TTSProviderContractSuite,
    VADProviderContractSuite,
    run_text_turn,
)

GUIDES = Path(__file__).resolve().parents[2] / "docs" / "extending"


def _example(page: str, name: str) -> Any:
    """Run the code block of ``page`` that defines ``name``, and return that class."""
    text = (GUIDES / page).read_text(encoding="utf-8")
    blocks = re.findall(r"^```python\n(.*?)^```$", text, re.MULTILINE | re.DOTALL)
    [block] = [block for block in blocks if f"\nclass {name}" in block]
    namespace: dict[str, Any] = {"agent": lambda text: text}
    exec(block, namespace)  # noqa: S102
    return namespace[name]


@pytest.fixture(autouse=True)
def _own_detectors(monkeypatch: pytest.MonkeyPatch) -> None:
    """The bridge guide registers its agent, which must not outlive the test."""
    monkeypatch.setattr("easycat.agents.factory._AGENT_DETECTORS", [])


class TestSTTExample(STTProviderContractSuite):
    provider_factory = _example("stt.md", "FixedSTT")


class TestTTSExample(TTSProviderContractSuite):
    provider_factory = _example("tts.md", "SilenceTTS")


class TestVADExample(VADProviderContractSuite):
    provider_factory = _example("vad.md", "EnergyVAD")


class TestTransportExample(TransportContractSuite):
    provider_factory = _example("transport.md", "MemoryTransport")


class TestBridgeExample(AgentBridgeContractSuite):
    @staticmethod
    def provider_factory() -> Any:
        bridge = _example("agent-bridge.md", "ParrotBridge")
        return bridge(_example("agent-bridge.md", "ParrotAgent")())


async def test_the_agents_of_the_bridge_guide_answer() -> None:
    echo = await run_text_turn(_example("agent-bridge.md", "EchoAgent"), "hello")
    support = await run_text_turn(_example("agent-bridge.md", "SupportWorkflow"), "hello")
    parrot = await run_text_turn(_example("agent-bridge.md", "ParrotAgent"), "hello you")

    assert echo.response == "You said: hello"
    assert support.response == "We are open until nine."
    assert parrot.response.strip() == "hello you"
