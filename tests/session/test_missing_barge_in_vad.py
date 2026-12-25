"""A VAD that cannot be built costs only barge-in when the STT provider ends the turns."""

from __future__ import annotations

import logging
import sys
from typing import Any

import pytest

from easycat import Session, VADConfig
from easycat._internal.provider_catalog import ProviderSpec
from easycat.session import _build, _resolve
from easycat.session._silent import NoopVAD
from easycat.stt.cartesia import CartesiaSTTConfig
from easycat.vad.factory import _CATALOG
from tests._sessions import make_session

INK_2 = CartesiaSTTConfig(api_key="k")
INK_WHISPER = CartesiaSTTConfig(api_key="k", model="ink-whisper")


@pytest.fixture(autouse=True)
def _every_extra_is_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_resolve, "is_installed", lambda _module: True)


def _session(stt: Any = INK_2, vad: Any = None) -> Session:
    return make_session(stt=stt, vad=vad or VADConfig(), debug="off")


def _missing_backend(monkeypatch: pytest.MonkeyPatch, error: type[Exception]) -> None:
    def fail(_config: object) -> object:
        raise error("Install Silero VAD with: uv add 'easycat[silero-vad]'")

    monkeypatch.setattr(_build, "create_vad", fail)


@pytest.mark.parametrize("error", [RuntimeError, ImportError])
def test_a_missing_backend_is_one_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, error: type[Exception]
) -> None:
    _missing_backend(monkeypatch, error)

    with caplog.at_level(logging.WARNING, logger="easycat"):
        session = _session()

    assert session._enable_vad is False
    assert session._auto_turn_from_stt_final is True
    [warning] = [r.getMessage() for r in caplog.records if "interrupt the bot" in r.getMessage()]
    assert "easycat[silero-vad]" in warning


def test_a_missing_backend_is_an_error_when_the_vad_ends_the_turns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _missing_backend(monkeypatch, RuntimeError)

    with pytest.raises(RuntimeError, match="Install Silero VAD"):
        _session(INK_WHISPER)


def test_an_unknown_backend_is_always_an_error() -> None:
    vad = VADConfig()
    vad.backend = "not-a-backend"  # type: ignore[assignment]

    with pytest.raises(ValueError, match="not-a-backend"):
        _session(vad=vad)


def test_a_backend_that_is_not_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "ten_vad", None)

    assert _session(vad=VADConfig(backend="ten"))._enable_vad is False


def test_a_backend_without_its_key(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class KeyedVADConfig:
        api_key = None

    spec = ProviderSpec(NoopVAD, KeyedVADConfig, env_var="KEYED_VAD_API_KEY")
    monkeypatch.setitem(_CATALOG.specs, "keyedvad", spec)

    with caplog.at_level(logging.WARNING, logger="easycat"):
        session = _session(vad=KeyedVADConfig())

    assert session._enable_vad is False
    assert "Missing API key: KEYED_VAD_API_KEY" in caplog.text


def test_a_vad_that_detects_nothing_needs_no_warning(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="easycat"):
        session = _session(vad=NoopVAD())

    assert session._enable_vad is False
    assert "interrupt the bot" not in caplog.text
