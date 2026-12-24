"""Offline contracts for the scaffolded TTS provider."""

from __future__ import annotations

import pytest
from easycat import EasyConfig, TTSProviderConfig, available_tts_providers, create_tts_provider
from easycat.testing import TTSProviderContractSuite

from custom_tts import ToneTTS, ToneTTSConfig, register


class TestToneTTSContract(TTSProviderContractSuite):
    provider_factory = ToneTTS


def test_registers_named_tts_shortcut() -> None:
    register()
    assert "tone" in available_tts_providers()
    assert isinstance(
        create_tts_provider(TTSProviderConfig(provider="tone")),
        ToneTTS,
    )


def test_version_info_reports_all_journal_fields() -> None:
    assert set(ToneTTS().version_info()) >= {
        "provider",
        "model",
        "api_version",
        "sdk_version",
    }


def test_easyconfig_resolves_the_shortcut_and_its_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    register()
    config = EasyConfig(tts="tone/custom-model")

    assert config.tts == ToneTTSConfig(model="custom-model")


# LIVE TODO: add a separate test class marked ``integration_live``,
# ``provider_custom``, and ``surface_tts``; set ``live = True`` and
# ``credential_env_var``, and use a real SDK factory.
