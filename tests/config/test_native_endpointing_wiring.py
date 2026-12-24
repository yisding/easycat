"""Native provider-side endpointing leaves EasyCat's VAD only barge-in.

When the chosen STT does its own turn detection (Cartesia ink-2, ElevenLabs
realtime VAD — alongside the existing Deepgram Flux), ``create_session`` must
derive turns from STT finals (``auto_turn_from_stt_final``), or two endpointers
would double-fire and emit duplicate FINAL transcripts. The configured VAD is
still built, best effort, so the caller can interrupt the bot.
``tests/session/test_native_endpointing_barge_in.py`` covers what it does then.
"""

from __future__ import annotations

import logging
import sys

import pytest

from easycat import EasyConfig, create_session
from easycat.stt.cartesia_provider import CartesiaSTTConfig
from easycat.stt.elevenlabs_provider import ElevenLabsSTTConfig
from easycat.stubs import NoopVAD
from easycat.tts.openai_tts import OpenAITTSConfig
from easycat.vad import VADConfig
from easycat.vad.factory import _CATALOG as VAD_CATALOG
from tests.config._helpers import _DummyAgent, _stub_audio_backends


def _build(stt, **overrides) -> EasyConfig:
    return EasyConfig(stt=stt, tts=OpenAITTSConfig(api_key="k"), agent=_DummyAgent(), **overrides)


# ── Cartesia ink-2 (native semantic turn detection) ──────────────────


def test_cartesia_ink2_ends_turns_and_keeps_vad_for_barge_in(monkeypatch):
    _stub_audio_backends(monkeypatch)
    config = _build(CartesiaSTTConfig(api_key="k"))  # default resolves to ink-2 (en)
    assert config.smart_turn.enabled is False

    session = create_session(config)
    assert session._enable_vad is True
    assert session._auto_turn_from_stt_final is True


def test_cartesia_ink2_string_shortcut_keeps_vad_for_barge_in(monkeypatch):
    monkeypatch.setenv("CARTESIA_API_KEY", "k")
    _stub_audio_backends(monkeypatch)
    config = _build("cartesia/ink-2")

    session = create_session(config)
    assert session._enable_vad is True
    assert session._auto_turn_from_stt_final is True


def test_cartesia_ink_whisper_keeps_local_vad(monkeypatch):
    _stub_audio_backends(monkeypatch)
    config = _build(CartesiaSTTConfig(api_key="k", model="ink-whisper"))

    session = create_session(config)
    assert session._enable_vad is True
    assert session._auto_turn_from_stt_final is False


def test_cartesia_non_english_default_keeps_local_vad(monkeypatch):
    # Non-English resolves to ink-whisper (ink-2 is English-only), which has no
    # native turn detection, so EasyCat's VAD must stay on.
    _stub_audio_backends(monkeypatch)
    config = _build(CartesiaSTTConfig(api_key="k", language="fr"))

    session = create_session(config)
    assert session._enable_vad is True
    assert session._auto_turn_from_stt_final is False


# ── ElevenLabs realtime VAD commit strategy ──────────────────────────


def test_elevenlabs_realtime_vad_ends_turns_and_keeps_vad_for_barge_in(monkeypatch):
    _stub_audio_backends(monkeypatch)
    config = _build(ElevenLabsSTTConfig(api_key="k"))  # default: realtime + vad
    assert config.smart_turn.enabled is False

    session = create_session(config)
    assert session._enable_vad is True
    assert session._auto_turn_from_stt_final is True


def test_elevenlabs_manual_commit_keeps_local_vad(monkeypatch):
    _stub_audio_backends(monkeypatch)
    config = _build(ElevenLabsSTTConfig(api_key="k", realtime_commit_strategy="manual"))

    session = create_session(config)
    assert session._enable_vad is True
    assert session._auto_turn_from_stt_final is False


def test_elevenlabs_batch_keeps_local_vad(monkeypatch):
    _stub_audio_backends(monkeypatch)
    config = _build(ElevenLabsSTTConfig(api_key="k", mode="batch"))

    session = create_session(config)
    assert session._enable_vad is True
    assert session._auto_turn_from_stt_final is False


# ── A barge-in VAD that cannot be built ──────────────────────────────


@pytest.mark.parametrize("error", [RuntimeError, ImportError])
def test_missing_vad_backend_warns_once_and_keeps_the_session(monkeypatch, caplog, error):
    """The STT ends the turns, so a missing VAD costs barge-in, not the call."""
    _stub_audio_backends(monkeypatch)

    def _missing(*_args, **_kwargs):
        raise error("Install Silero VAD with: uv add 'easycat[silero-vad]'")

    monkeypatch.setattr("easycat.config._factory.create_vad", _missing)

    with caplog.at_level(logging.WARNING, logger="easycat"):
        session = create_session(_build(CartesiaSTTConfig(api_key="k"), debug="off"))

    assert session._enable_vad is False
    assert session._auto_turn_from_stt_final is True
    warnings = [r.getMessage() for r in caplog.records if "interrupt the bot" in r.getMessage()]
    assert len(warnings) == 1
    assert "easycat[silero-vad]" in warnings[0]


def test_missing_vad_backend_still_fails_when_the_vad_ends_turns(monkeypatch):
    _stub_audio_backends(monkeypatch)

    def _missing(*_args, **_kwargs):
        raise RuntimeError("No VAD backend available")

    monkeypatch.setattr("easycat.config._factory.create_vad", _missing)

    with pytest.raises(RuntimeError, match="No VAD backend available"):
        create_session(_build(CartesiaSTTConfig(api_key="k", model="ink-whisper")))


def test_invalid_vad_backend_still_fails_when_the_stt_ends_turns():
    config = _build(CartesiaSTTConfig(api_key="k"))
    config.vad.backend = "not-a-backend"

    with pytest.raises(ValueError, match="not-a-backend"):
        create_session(config)


def test_registered_vad_without_its_key_warns_when_the_stt_ends_turns(monkeypatch, caplog):
    """The provider catalog reports an unbuildable backend as ``EasyConfigError``."""

    class _KeyedVADConfig:
        api_key = None

    monkeypatch.setitem(VAD_CATALOG.providers, "keyedvad", (NoopVAD, _KeyedVADConfig))
    monkeypatch.setitem(VAD_CATALOG.env_vars, "keyedvad", "KEYED_VAD_API_KEY")
    monkeypatch.setitem(VAD_CATALOG.config_to_provider, _KeyedVADConfig, NoopVAD)

    with caplog.at_level(logging.WARNING, logger="easycat"):
        session = create_session(
            _build(CartesiaSTTConfig(api_key="k"), vad=_KeyedVADConfig(), debug="off")
        )

    assert session._enable_vad is False
    assert "API key is required for VAD provider 'keyedvad'" in caplog.text


def test_passthrough_vad_is_accepted_when_the_stt_ends_turns(caplog):
    """Injecting ``NoopVAD`` asks for no detection, which needs no warning."""
    with caplog.at_level(logging.WARNING, logger="easycat"):
        session = create_session(
            _build(CartesiaSTTConfig(api_key="k"), vad=NoopVAD(), debug="off")
        )

    assert session._enable_vad is False
    assert "interrupt the bot" not in caplog.text


def test_real_factory_and_planner_agree_on_a_missing_barge_in_backend(monkeypatch):
    """Without its SDK the real constructor fails, and the plan only warns."""
    from easycat.planning import build_provider_plan

    monkeypatch.setitem(sys.modules, "ten_vad", None)
    config = _build(
        CartesiaSTTConfig(api_key="k"),
        vad=VADConfig(backend="ten"),
        openai_api_key="k",
        debug="off",
    )

    assert create_session(config)._enable_vad is False
    plan = build_provider_plan(config, environ={"OPENAI_API_KEY": "k", "CARTESIA_API_KEY": "k"})
    assert "ten-vad" not in plan.missing_extras
    assert "vad_extra_ten-vad_missing_degraded" in plan.warnings
