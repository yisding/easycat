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

from typing import TYPE_CHECKING

from easycat._internal.lazy_exports import lazy_exports

if TYPE_CHECKING:
    from easycat.redaction import (
        contains_unredacted_sensitive_text as contains_unredacted_sensitive_text,
    )
    from easycat.testing.contracts import AGENT_BRIDGE_EVENT_KINDS as AGENT_BRIDGE_EVENT_KINDS
    from easycat.testing.contracts import AgentBridgeContractSuite as AgentBridgeContractSuite
    from easycat.testing.contracts import ContractSuite as ContractSuite
    from easycat.testing.contracts import ProviderContractSuite as ProviderContractSuite
    from easycat.testing.contracts import STTProviderContractSuite as STTProviderContractSuite
    from easycat.testing.contracts import TransportContractSuite as TransportContractSuite
    from easycat.testing.contracts import TTSProviderContractSuite as TTSProviderContractSuite
    from easycat.testing.contracts import VADProviderContractSuite as VADProviderContractSuite
    from easycat.testing.recorder import RecordingAgentRecorder as RecordingAgentRecorder
    from easycat.testing.scripted import ScriptedAgent as ScriptedAgent
    from easycat.testing.scripted import ScriptedSTT as ScriptedSTT
    from easycat.testing.scripted import ScriptedTransport as ScriptedTransport
    from easycat.testing.scripted import ScriptedTTS as ScriptedTTS
    from easycat.testing.scripted import ScriptedTurnProviders as ScriptedTurnProviders
    from easycat.testing.scripted import ScriptedVAD as ScriptedVAD
    from easycat.testing.scripted import scripted_session as scripted_session
    from easycat.testing.scripted import scripted_turn_config as scripted_turn_config
    from easycat.testing.scripted import scripted_turn_providers as scripted_turn_providers
    from easycat.testing.scripted import silent_pcm16_chunk as silent_pcm16_chunk
    from easycat.testing.turns import JUDGE_RUBRIC as JUDGE_RUBRIC
    from easycat.testing.turns import RecordSource as RecordSource
    from easycat.testing.turns import TurnResult as TurnResult
    from easycat.testing.turns import assert_exact_match as assert_exact_match
    from easycat.testing.turns import assert_latency as assert_latency
    from easycat.testing.turns import assert_llm_judge as assert_llm_judge
    from easycat.testing.turns import assert_no_error as assert_no_error
    from easycat.testing.turns import assert_regex as assert_regex
    from easycat.testing.turns import assert_tool_called as assert_tool_called
    from easycat.testing.turns import assert_turn_completed as assert_turn_completed
    from easycat.testing.turns import extract_transcript as extract_transcript
    from easycat.testing.turns import find_record as find_record
    from easycat.testing.turns import iter_records as iter_records
    from easycat.testing.turns import load_bundle as load_bundle
    from easycat.testing.turns import run_scripted_audio_turn as run_scripted_audio_turn
    from easycat.testing.turns import run_text_turn as run_text_turn
    from easycat.testing.turns import run_text_turns as run_text_turns
    from easycat.testing.turns import turn_records as turn_records
else:
    __getattr__, __dir__, __all__ = lazy_exports(
        __name__,
        {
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
        },
    )
