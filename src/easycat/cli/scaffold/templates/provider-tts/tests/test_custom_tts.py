"""Offline tests: EasyCat's contract for a TTS provider, then how this one is chosen.

Run them with ``uv run pytest``.
"""

import pytest
from easycat.testing import TTSProviderContractSuite
from easycat.tts import available_tts_providers, create_tts

from custom_tts import ToneTTS, ToneTTSConfig, register


class TestToneTTSContract(TTSProviderContractSuite):
    provider_factory = ToneTTS


def test_register_makes_the_name_available() -> None:
    register()
    assert "tone" in available_tts_providers()
    assert isinstance(create_tts("tone"), ToneTTS)


def test_the_model_and_options_reach_the_config() -> None:
    register()
    provider = create_tts("tone/custom-model", duration_ms=40)

    assert isinstance(provider, ToneTTS)
    assert provider.config == ToneTTSConfig(model="custom-model", duration_ms=40)


def test_the_demo_is_ready_to_run(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("agents", reason="run `uv sync` to install the agent SDK")
    from agent import app

    # The check wants to see keys, but it sends nothing.
    monkeypatch.setenv("OPENAI_API_KEY", "not-used")
    app.check("local").raise_for_problems()


# LIVE TODO: test your service in a class of its own, so that the tests above stay offline.
# `uv run pytest -m integration_live` runs it.
#
# @pytest.mark.integration_live
# class TestToneTTSLive(TTSProviderContractSuite):
#     provider_factory = ToneTTS
#     live = True
#     credential_env_var = "YOUR_TTS_API_KEY"
