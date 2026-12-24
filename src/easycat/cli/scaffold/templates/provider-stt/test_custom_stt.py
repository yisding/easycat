"""Offline contracts for the scaffolded STT provider."""

from __future__ import annotations

from easycat import available_stt_providers, create_stt
from easycat.testing import STTProviderContractSuite

from custom_stt import ScriptedSTT, ScriptedSTTConfig, register


class TestScriptedSTTContract(STTProviderContractSuite):
    provider_factory = ScriptedSTT


def test_registers_named_stt_shortcut() -> None:
    register()
    assert "scripted" in available_stt_providers()
    assert isinstance(create_stt("scripted"), ScriptedSTT)


def test_version_info_reports_all_journal_fields() -> None:
    assert set(ScriptedSTT().version_info()) >= {
        "provider",
        "model",
        "api_version",
        "sdk_version",
    }


def test_shortcut_and_options_reach_the_config() -> None:
    register()
    provider = create_stt("scripted/custom-model", transcript="Hi.")

    assert isinstance(provider, ScriptedSTT)
    assert provider.config == ScriptedSTTConfig(model="custom-model", transcript="Hi.")


# LIVE TODO: add a separate test class marked ``integration_live``,
# ``provider_custom``, and ``surface_stt``; set ``live = True`` and
# ``credential_env_var``, and use a real SDK factory.
