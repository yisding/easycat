"""Offline contracts for the scaffolded STT provider."""

from __future__ import annotations

import pytest
from easycat import EasyConfig, STTProviderConfig, available_stt_providers, create_stt_provider
from easycat.testing import STTProviderContractSuite

from custom_stt import ScriptedSTT, ScriptedSTTConfig, register


class TestScriptedSTTContract(STTProviderContractSuite):
    provider_factory = ScriptedSTT


def test_registers_named_stt_shortcut() -> None:
    register()
    assert "scripted" in available_stt_providers()
    assert isinstance(
        create_stt_provider(STTProviderConfig(provider="scripted")),
        ScriptedSTT,
    )


def test_version_info_reports_all_journal_fields() -> None:
    assert set(ScriptedSTT().version_info()) >= {
        "provider",
        "model",
        "api_version",
        "sdk_version",
    }


def test_easyconfig_resolves_the_shortcut_and_its_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    register()
    config = EasyConfig(stt="scripted/custom-model")

    assert config.stt == ScriptedSTTConfig(model="custom-model")


# LIVE TODO: add a separate test class marked ``integration_live``,
# ``provider_custom``, and ``surface_stt``; set ``live = True`` and
# ``credential_env_var``, and use a real SDK factory.
