"""What ``create_session`` builds for each way to describe a bot.

The provider constructors are recorded and never run (see
``_construction_recorder.py``), so every row checks the exact spec each role
receives, and how the session is wired, without an extra, a key, or a device.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace

import pytest

from easycat.config import EasyConfig, TelephonyConfig
from easycat.errors import EasyCatError
from easycat.stt.deepgram_provider import DeepgramSTTConfig
from easycat.stt.openai_realtime_provider import OpenAIRealtimeSTTConfig
from easycat.transports._webrtc_config import WebRTCTransportConfig
from easycat.transports.local import LocalTransportConfig
from easycat.transports.websocket import WebSocketTransportConfig
from easycat.tts.openai_tts import OpenAITTSConfig
from easycat.turn_manager import TurnManagerConfig, TurnMode
from easycat.vad import VADConfig
from tests.config._construction_recorder import ConstructedInputs, capture_construction


class _Agent:
    async def run(self, text: str) -> str:
        return "ok"


class _DuckSTT:
    async def start_stream(self) -> None:
        pass

    async def send_audio(self, _chunk: object) -> None:
        pass

    async def commit_segment(self) -> None:
        pass

    async def end_stream(self) -> None:
        pass

    async def events(self):
        if False:
            yield None


class _DuckTTS:
    async def synthesize(self, _text: str):
        if False:
            yield None

    async def stop(self) -> None:
        pass

    async def cancel(self) -> None:
        pass


class _DuckVAD:
    def configure(self, **_kwargs: object) -> None:
        pass

    async def process(self, _chunk: object):
        if False:
            yield None


class _DuckNoiseReducer:
    async def process(self, chunk: object) -> object:
        return chunk


class _DuckEchoCanceller:
    async def process(self, chunk: object) -> object:
        return chunk

    def feed_reference(self, _chunk: object) -> None:
        pass


class _DuckTransport:
    async def connect(self) -> None:
        pass

    async def disconnect(self) -> None:
        pass

    async def receive_audio(self):
        return
        yield

    async def send_audio(self, _chunk: object) -> bool:
        return True


@pytest.fixture(autouse=True)
def provider_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("DEEPGRAM_API_KEY", "dg-test")


@contextmanager
def _constructed(
    monkeypatch: pytest.MonkeyPatch, config: EasyConfig
) -> Iterator[ConstructedInputs]:
    built = capture_construction(monkeypatch, config)
    try:
        yield built
    finally:
        asyncio.run(built.session.stop(force=True))


def _assert_speech_specs_only_gain_the_session_bus(
    built: ConstructedInputs, config: EasyConfig
) -> None:
    """Each constructor gets the caller's own settings; the caller's config stays as it was."""
    bus = built.session_config.event_bus
    assert bus is not None
    for received, given in ((built.stt_spec, config.stt), (built.tts_spec, config.tts)):
        assert given.event_bus is None
        assert received == replace(given, event_bus=bus)


def _config(**fields: object) -> EasyConfig:
    fields = {
        "transport": WebSocketTransportConfig(),
        "agent": _Agent(),
        "debug": "off",
        **fields,
    }
    return EasyConfig(**fields)


# ── Defaults, shortcuts, and presets ──────────────────────────────────


@pytest.mark.parametrize(
    ("build", "stt", "tts", "transport"),
    [
        (
            lambda: EasyConfig(agent=_Agent(), debug="off"),
            "OpenAIRealtimeSTTConfig",
            "OpenAITTSConfig",
            "LocalTransportConfig",
        ),
        (
            lambda: _config(stt="deepgram/nova-2"),
            "DeepgramSTTConfig",
            "OpenAITTSConfig",
            "WebSocketTransportConfig",
        ),
        (
            lambda: EasyConfig.browser(agent=_Agent(), debug="off"),
            "OpenAIRealtimeSTTConfig",
            "OpenAITTSConfig",
            "WebRTCTransportConfig",
        ),
        (
            lambda: EasyConfig.phone(agent=_Agent(), debug="off"),
            "OpenAIRealtimeSTTConfig",
            "OpenAITTSConfig",
            "TwilioTransportConfig",
        ),
    ],
    ids=["zero-config", "shortcut", "browser", "phone"],
)
def test_each_role_gets_the_provider_the_config_names(
    monkeypatch: pytest.MonkeyPatch,
    build: Callable[[], EasyConfig],
    stt: str,
    tts: str,
    transport: str,
) -> None:
    config = build()
    with _constructed(monkeypatch, config) as built:
        assert type(built.stt_spec).__name__ == stt
        assert type(built.tts_spec).__name__ == tts
        assert type(built.transport_spec).__name__ == transport
        assert built.vad is not None


def test_typed_provider_configs_reach_their_constructors_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(
        stt=OpenAIRealtimeSTTConfig(api_key="sk-test"),
        tts=OpenAITTSConfig(api_key="sk-test"),
        vad=VADConfig(backend="silero"),
        transport=LocalTransportConfig(),
    )
    with _constructed(monkeypatch, config) as built:
        _assert_speech_specs_only_gain_the_session_bus(built, config)
        assert built.vad_spec is config.vad
        assert built.transport_spec is config.transport


@pytest.mark.parametrize("shortcut", ["deepgram", "deepgram/nova-2"])
def test_a_shortcut_resolves_the_providers_default_model(
    monkeypatch: pytest.MonkeyPatch, shortcut: str
) -> None:
    with _constructed(monkeypatch, _config(stt=shortcut)) as built:
        assert built.stt_spec.model == "nova-2"


@pytest.mark.parametrize(
    ("build", "expected"),
    [
        (lambda: EasyConfig.mic(agent=_Agent(), debug="off"), True),
        (lambda: EasyConfig.browser(agent=_Agent(), debug="off"), True),
        # Only the preset turns it on for WebRTC; a bare transport config does not.
        (lambda: _config(transport=WebRTCTransportConfig()), False),
        (lambda: _config(), False),
        (lambda: EasyConfig.phone(agent=_Agent(), debug="off"), False),
    ],
    ids=["mic", "browser", "bare-webrtc", "websocket", "phone"],
)
def test_echo_cancellation_follows_the_transport(
    monkeypatch: pytest.MonkeyPatch, build: Callable[[], EasyConfig], expected: bool
) -> None:
    with _constructed(monkeypatch, build()) as built:
        assert built.enable_echo_cancellation is expected


@pytest.mark.parametrize("enabled", [False, True])
def test_a_noise_reducer_is_built_only_on_request(
    monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    with _constructed(monkeypatch, _config(enable_noise_reduction=enabled)) as built:
        assert (built.session_config.noise_reducer is not None) is enabled
        assert ("noise" in built.called) is enabled


# ── Who ends the turn ─────────────────────────────────────────────────


def test_an_stt_that_ends_turns_leaves_the_vad_for_barge_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(stt="deepgram/flux-general-en", vad=VADConfig(backend="silero"))
    with _constructed(monkeypatch, config) as built:
        assert built.vad is not None
        assert built.enable_vad is True
        assert built.auto_turn_from_stt_final is True


def _late_smart_turn() -> EasyConfig:
    config = _config(stt="deepgram/flux-general-en")
    config.smart_turn = True  # a bool, which ``create_session`` still has to normalize
    return config


def _late_smart_turn_sensitivity() -> EasyConfig:
    config = _config(stt="deepgram/flux-general-en")
    assert config.smart_turn.enabled is False
    config.smart_turn_sensitivity = 0.7  # setting it enables smart turn
    return config


@pytest.mark.parametrize(
    "build",
    [
        lambda: _config(stt="deepgram/flux-general-en", smart_turn=True),
        lambda: _config(
            stt="deepgram/flux-general-en",
            turn_taking=TurnManagerConfig(mode=TurnMode.PUSH_TO_TALK),
        ),
        lambda: _config(
            stt="deepgram/flux-general-en",
            telephony=TelephonyConfig(enable_voicemail_detector=True),
        ),
        _late_smart_turn,
        _late_smart_turn_sensitivity,
    ],
    ids=[
        "smart-turn",
        "push-to-talk",
        "voicemail-detector",
        "smart-turn-set-later",
        "sensitivity-set-later",
    ],
)
def test_an_explicit_choice_takes_turn_taking_back_from_the_stt(
    monkeypatch: pytest.MonkeyPatch, build: Callable[[], EasyConfig]
) -> None:
    with _constructed(monkeypatch, build()) as built:
        assert built.vad is not None
        assert built.enable_vad is True
        assert built.auto_turn_from_stt_final is False


# ── Live providers ────────────────────────────────────────────────────


def test_live_providers_are_used_as_they_are(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing is copied, wrapped, or rebuilt, and no constructor runs."""
    config = _config(
        stt=_DuckSTT(),
        tts=_DuckTTS(),
        vad=_DuckVAD(),
        noise_reduction=_DuckNoiseReducer(),
        echo_cancellation=_DuckEchoCanceller(),
        transport=_DuckTransport(),
        enable_noise_reduction=True,
    )
    with _constructed(monkeypatch, config) as built:
        assert built.called == ()
        session_config = built.session_config
        assert session_config.stt is config.stt
        assert session_config.tts is config.tts
        assert session_config.vad is config.vad
        assert session_config.noise_reducer is config.noise_reduction
        assert session_config.echo_canceller is config.echo_cancellation
        assert built.enable_echo_cancellation is False
        assert session_config.transport is config.transport


# ── Credentials ───────────────────────────────────────────────────────


def test_a_missing_key_is_reported_when_the_config_is_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DEEPGRAM_API_KEY")

    with pytest.raises(EasyCatError) as raised:
        EasyConfig(stt="deepgram", agent=_Agent(), debug="off")

    assert raised.value.code == "EASYCAT_E203"


def test_a_key_in_the_provider_config_needs_no_environment_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY")
    config = _config(
        stt=OpenAIRealtimeSTTConfig(api_key="sk-inline"),
        tts=OpenAITTSConfig(api_key="sk-inline"),
        vad=_DuckVAD(),
    )
    with _constructed(monkeypatch, config) as built:
        assert built.stt_spec.api_key == built.tts_spec.api_key == "sk-inline"
        _assert_speech_specs_only_gain_the_session_bus(built, config)


# ── Changing the config after writing it ──────────────────────────────


def test_a_provider_changed_later_is_the_one_that_gets_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config()
    config.stt = "deepgram/nova-2"

    with _constructed(monkeypatch, config) as built:
        assert type(built.stt_spec) is DeepgramSTTConfig


def test_changing_the_stt_back_restores_the_presets_turn_taking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = EasyConfig.mic(agent=_Agent(), debug="off")
    assert config.smart_turn.enabled is True

    config.stt = "deepgram/flux-general-en"
    with _constructed(monkeypatch, config) as built:
        assert built.auto_turn_from_stt_final is True

    config.stt = "openai-realtime"
    with _constructed(monkeypatch, config) as built:
        assert config.smart_turn.enabled is True
        assert built.auto_turn_from_stt_final is False
