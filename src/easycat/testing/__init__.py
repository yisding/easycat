"""What you need to test a voice bot, or a provider you wrote.

- :mod:`~easycat.testing.turns` runs one turn of your agent with
  :func:`run_text_turn` and checks what it did with the ``assert_*`` functions,
  which also work on a recorded bundle.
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
        scripted_session,
        scripted_turn_config,
        scripted_turn_providers,
        silent_pcm16_chunk,
    )
    from easycat.testing.turns import (
        JUDGE_RUBRIC,
        RecordSource,
        TurnResult,
        assert_exact_match,
        assert_latency,
        assert_llm_judge,
        assert_no_error,
        assert_regex,
        assert_tool_called,
        assert_turn_completed,
        extract_transcript,
        find_record,
        iter_records,
        load_bundle,
        run_scripted_audio_turn,
        run_text_turn,
        run_text_turns,
        turn_records,
    )

_LAZY_ATTRS = {
    "AGENT_BRIDGE_EVENT_KINDS": "easycat.testing.contracts",
    "AgentBridgeContractSuite": "easycat.testing.contracts",
    "ContractSuite": "easycat.testing.contracts",
    "JUDGE_RUBRIC": "easycat.testing.turns",
    "ProviderContractSuite": "easycat.testing.contracts",
    "RecordSource": "easycat.testing.turns",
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
    "TurnResult": "easycat.testing.turns",
    "VADProviderContractSuite": "easycat.testing.contracts",
    "assert_exact_match": "easycat.testing.turns",
    "assert_latency": "easycat.testing.turns",
    "assert_llm_judge": "easycat.testing.turns",
    "assert_no_error": "easycat.testing.turns",
    "assert_regex": "easycat.testing.turns",
    "assert_tool_called": "easycat.testing.turns",
    "assert_turn_completed": "easycat.testing.turns",
    "contains_unredacted_sensitive_text": "easycat.redaction",
    "extract_transcript": "easycat.testing.turns",
    "find_record": "easycat.testing.turns",
    "iter_records": "easycat.testing.turns",
    "load_bundle": "easycat.testing.turns",
    "run_scripted_audio_turn": "easycat.testing.turns",
    "run_text_turn": "easycat.testing.turns",
    "run_text_turns": "easycat.testing.turns",
    "scripted_session": "easycat.testing.scripted",
    "scripted_turn_config": "easycat.testing.scripted",
    "scripted_turn_providers": "easycat.testing.scripted",
    "silent_pcm16_chunk": "easycat.testing.scripted",
    "turn_records": "easycat.testing.turns",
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
