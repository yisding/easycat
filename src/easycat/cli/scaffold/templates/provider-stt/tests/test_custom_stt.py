"""Offline tests: EasyCat's contract for an STT provider, then how this one is chosen.

Run them with ``uv run pytest``.
"""

import pytest
from easycat.stt import available_stt_providers, create_stt
from easycat.testing import STTProviderContractSuite

from custom_stt import ScriptedSTT, ScriptedSTTConfig, register


class TestScriptedSTTContract(STTProviderContractSuite):
    provider_factory = ScriptedSTT


def test_register_makes_the_name_available() -> None:
    register()
    assert "scripted" in available_stt_providers()
    assert isinstance(create_stt("scripted"), ScriptedSTT)


def test_the_model_and_options_reach_the_config() -> None:
    register()
    provider = create_stt("scripted/custom-model", transcript="Hi.")

    assert isinstance(provider, ScriptedSTT)
    assert provider.config == ScriptedSTTConfig(model="custom-model", transcript="Hi.")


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
# class TestScriptedSTTLive(STTProviderContractSuite):
#     provider_factory = ScriptedSTT
#     live = True
#     credential_env_var = "YOUR_STT_API_KEY"
