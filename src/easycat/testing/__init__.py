"""What you need to test a voice bot, or a provider you wrote.

- :mod:`~easycat.testing.scripted` has providers that play one whole voice turn
  with no microphone, API key or network.
- :mod:`~easycat.testing.contracts` has a test suite per provider interface. The
  suites hold a provider to the protocol that EasyCat's own providers follow:
  subclass one, point ``provider_factory`` at your implementation, and run pytest::

      from easycat.testing import STTProviderContractSuite

      class TestAcmeSTT(STTProviderContractSuite):
          provider_factory = AcmeSTT

  Suites run offline by default; set ``live = True`` plus ``credential_env_var``
  on a subclass for a live mode that skips when the credential is missing.
- :mod:`~easycat.testing.recorder` has an in-memory recorder for agent-bridge tests.

Each name is imported when it is first used, so the scripted providers work
without pytest installed.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from easycat.redaction import contains_unredacted_sensitive_text
    from easycat.testing.contracts import (
        AGENT_BRIDGE_EVENT_KINDS,
        AgentBridgeContractSuite,
        ContractSuite,
        ProviderContractSuite,
        STTProviderContractSuite,
        TransportContractSuite,
        TTSProviderContractSuite,
        VADProviderContractSuite,
    )
    from easycat.testing.recorder import RecordingAgentRecorder
    from easycat.testing.scripted import (
        ScriptedAgent,
        ScriptedSTT,
        ScriptedTransport,
        ScriptedTTS,
        ScriptedTurnProviders,
        ScriptedVAD,
        scripted_turn_config,
        scripted_turn_providers,
        silent_pcm16_chunk,
    )

_LAZY_ATTRS = {
    "AGENT_BRIDGE_EVENT_KINDS": "easycat.testing.contracts",
    "AgentBridgeContractSuite": "easycat.testing.contracts",
    "ContractSuite": "easycat.testing.contracts",
    "ProviderContractSuite": "easycat.testing.contracts",
    "RecordingAgentRecorder": "easycat.testing.recorder",
    "STTProviderContractSuite": "easycat.testing.contracts",
    "ScriptedAgent": "easycat.testing.scripted",
    "ScriptedSTT": "easycat.testing.scripted",
    "ScriptedTTS": "easycat.testing.scripted",
    "ScriptedTransport": "easycat.testing.scripted",
    "ScriptedTurnProviders": "easycat.testing.scripted",
    "ScriptedVAD": "easycat.testing.scripted",
    "TTSProviderContractSuite": "easycat.testing.contracts",
    "TransportContractSuite": "easycat.testing.contracts",
    "VADProviderContractSuite": "easycat.testing.contracts",
    "contains_unredacted_sensitive_text": "easycat.redaction",
    "scripted_turn_config": "easycat.testing.scripted",
    "scripted_turn_providers": "easycat.testing.scripted",
    "silent_pcm16_chunk": "easycat.testing.scripted",
}

__all__ = sorted(_LAZY_ATTRS)  # noqa: PLE0605 exports are generated from the table


def __getattr__(name: str) -> object:
    try:
        module_name = _LAZY_ATTRS[name]
    except KeyError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *_LAZY_ATTRS})
