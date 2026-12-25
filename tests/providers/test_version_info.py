"""What each built-in provider reports about itself in ``version_info()``."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from easycat._internal.extras import get_package_version, make_version_info
from easycat.audio.echo_cancellation import LiveKitAEC, PassthroughAEC
from easycat.audio.noise_reduction import PassthroughNoiseReducer, RNNoiseReducer
from easycat.stt import create_stt
from easycat.transports.local import LocalTransport
from easycat.transports.telnyx import TelnyxConnectionTransport, TelnyxTransport
from easycat.transports.twilio import TwilioConnectionTransport, TwilioTransport
from easycat.transports.webrtc import WebRTCTransport
from easycat.transports.websocket import WebSocketConnectionTransport, WebSocketTransport
from easycat.transports.webtransport import (
    WebTransportConnectionTransport,
    WebTransportTransport,
)
from easycat.tts import create_tts
from easycat.vad import FunASROnnxVAD, SileroVAD, TenVAD


def _stt(spec: str) -> Callable[[], Any]:
    return lambda: create_stt(spec, api_key="test")


def _tts(spec: str) -> Callable[[], Any]:
    return lambda: create_tts(spec, api_key="test")


def _unbuilt(provider_class: type) -> Callable[[], Any]:
    """Return the provider without running ``__init__``, which needs an extra or a socket.

    ``__del__`` goes too: RNNoise frees there what ``__init__`` made.
    """
    bare = type(provider_class.__name__, (provider_class,), {"__del__": lambda self: None})
    return lambda: bare.__new__(bare)


_WEBSOCKETS = get_package_version("websockets")
_HTTPX = get_package_version("httpx")


@pytest.mark.parametrize(
    ("build", "provider", "model", "api_version", "sdk_version"),
    [
        (_stt("openai"), "openai", "gpt-4o-transcribe", "v1", _HTTPX),
        (_stt("openai-realtime"), "openai-realtime", "gpt-realtime-whisper", "v1", _WEBSOCKETS),
        (_stt("deepgram"), "deepgram", "nova-2", "v1", _WEBSOCKETS),
        (_stt("deepgram/flux-general-en"), "deepgram", "flux-general-en", "v2", _WEBSOCKETS),
        (_stt("elevenlabs"), "elevenlabs", "scribe_v2_realtime", "v1", _WEBSOCKETS),
        (_stt("cartesia"), "cartesia", "ink-2", "2026-03-01", _WEBSOCKETS),
        (_tts("openai"), "openai", "gpt-4o-mini-tts", "v1", _HTTPX),
        (_tts("deepgram"), "deepgram", "aura-asteria-en", "v1", _WEBSOCKETS),
        (_tts("elevenlabs"), "elevenlabs", "eleven_flash_v2_5", "v1", _WEBSOCKETS),
        (_tts("elevenlabs/eleven_v3"), "elevenlabs", "eleven_v3", "v1", _HTTPX),
        (_tts("cartesia"), "cartesia", "sonic-3", "2026-03-01", _WEBSOCKETS),
        (PassthroughAEC, "passthrough", "unknown", "unknown", "unknown"),
        (PassthroughNoiseReducer, "passthrough", "unknown", "unknown", "unknown"),
        (WebSocketTransport, "websocket", "unknown", "unknown", _WEBSOCKETS),
        (
            _unbuilt(WebSocketConnectionTransport),
            "websocket-connection",
            "unknown",
            "unknown",
            _WEBSOCKETS,
        ),
        (_unbuilt(TwilioTransport), "twilio", "unknown", "unknown", _WEBSOCKETS),
        (
            _unbuilt(TwilioConnectionTransport),
            "twilio-connection",
            "unknown",
            "unknown",
            _WEBSOCKETS,
        ),
        (_unbuilt(TelnyxTransport), "telnyx", "unknown", "unknown", _WEBSOCKETS),
        (
            _unbuilt(TelnyxConnectionTransport),
            "telnyx-connection",
            "unknown",
            "unknown",
            _WEBSOCKETS,
        ),
    ],
)
def test_a_provider_names_its_backend(
    build: Callable[[], Any], provider: str, model: str, api_version: str, sdk_version: str
) -> None:
    assert build().version_info() == {
        "provider": provider,
        "model": model,
        "api_version": api_version,
        "sdk_version": sdk_version,
    }


@pytest.mark.parametrize(
    ("provider_class", "provider"),
    [
        (SileroVAD, "silero"),
        (TenVAD, "ten"),
        (LiveKitAEC, "livekit"),
        (RNNoiseReducer, "rnnoise"),
        (LocalTransport, "local"),
        (WebRTCTransport, "webrtc"),
        (WebTransportTransport, "webtransport"),
        (WebTransportConnectionTransport, "webtransport-connection"),
    ],
)
def test_a_provider_works_without_its_extra(provider_class: type, provider: str) -> None:
    """The package behind it is often not installed here, so its version is not checked."""
    info = _unbuilt(provider_class)().version_info()

    assert info["provider"] == provider
    assert set(info) == {"provider", "model", "api_version", "sdk_version"}
    assert all(info.values())


def test_a_custom_funasr_model_is_named() -> None:
    vad = FunASROnnxVAD.__new__(FunASROnnxVAD)
    vad._model_dir = "/models/my-vad"
    assert vad.version_info()["model"] == "/models/my-vad"


def test_what_is_not_known_is_said_so() -> None:
    assert make_version_info("x", package="definitely-not-a-real-pkg") == {
        "provider": "x",
        "model": "unknown",
        "api_version": "unknown",
        "sdk_version": "unknown",
    }
