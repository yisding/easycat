"""Offline contracts for the scaffolded TTS provider."""

from __future__ import annotations

from easycat import available_tts_providers, create_tts
from easycat.testing import TTSProviderContractSuite

from custom_tts import ToneTTS, ToneTTSConfig, register


class TestToneTTSContract(TTSProviderContractSuite):
    provider_factory = ToneTTS


def test_registers_named_tts_shortcut() -> None:
    register()
    assert "tone" in available_tts_providers()
    assert isinstance(create_tts("tone"), ToneTTS)


def test_version_info_reports_all_journal_fields() -> None:
    assert set(ToneTTS().version_info()) >= {
        "provider",
        "model",
        "api_version",
        "sdk_version",
    }


def test_shortcut_and_options_reach_the_config() -> None:
    register()
    provider = create_tts("tone/custom-model", duration_ms=40)

    assert isinstance(provider, ToneTTS)
    assert provider.config == ToneTTSConfig(model="custom-model", duration_ms=40)


# LIVE TODO: add a separate test class marked ``integration_live``,
# ``provider_custom``, and ``surface_tts``; set ``live = True`` and
# ``credential_env_var``, and use a real SDK factory.
