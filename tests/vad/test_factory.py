"""``VADConfig`` and the choice of a backend in ``create_vad``."""

from __future__ import annotations

import inspect
from unittest.mock import MagicMock

import pytest

from easycat.providers import VADProvider, close_if_supported
from easycat.session._silent import NoopVAD
from easycat.testing.scripted import ScriptedVAD
from easycat.vad import FunASROnnxVAD, SileroVAD, TenVAD, VADConfig, create_vad
from easycat.vad import factory as vad_factory
from easycat.vad.base import _VADBase
from tests.vad._helpers import LoudnessVAD, assert_extra_hint


def _broken(message: str) -> type:
    class _Broken:
        def __init__(self, **_kwargs: object) -> None:
            raise RuntimeError(message)

    return _Broken


class _FakeVAD:
    """Takes the place of a backend and keeps what it was built with."""

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs

    def configure(self, **kwargs: object) -> None:
        self.configured = kwargs


# ── VADConfig ────────────────────────────────────────────────────────


def test_every_vad_has_the_same_defaults() -> None:
    config = VADConfig()

    for vad in (VADProvider, _VADBase, FunASROnnxVAD, NoopVAD, ScriptedVAD):
        parameters = inspect.signature(vad.configure).parameters
        assert parameters["min_speech_duration_ms"].default == config.min_speech_duration_ms
        assert parameters["min_silence_duration_ms"].default == config.min_silence_duration_ms


def test_a_vad_built_by_hand_waits_as_long_as_one_from_the_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(vad_factory, "SileroVAD", LoudnessVAD)

    by_hand, from_factory = LoudnessVAD(), create_vad("silero")

    for name in ("_min_speech_duration_ms", "_min_silence_duration_ms", "_threshold"):
        assert getattr(by_hand, name) == getattr(from_factory, name), name


def test_the_config_rejects_an_unknown_backend() -> None:
    message = "VADConfig.backend must be one of .*'silero'.*, not 'silreo'"
    with pytest.raises(ValueError, match=message):
        VADConfig(backend="silreo")  # type: ignore[arg-type]

    config = VADConfig()
    config.backend = "silreo"  # type: ignore[assignment]
    with pytest.raises(ValueError, match=message):
        create_vad(config)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("min_speech_duration_ms", -1, "min_speech_duration_ms must be a non-negative number"),
        ("min_silence_duration_ms", -1, "min_silence_duration_ms must be a non-negative number"),
        ("min_silence_duration_ms", float("inf"), "min_silence_duration_ms"),
        ("sensitivity", 1.1, "sensitivity must be between 0 and 1"),
        ("sensitivity", float("nan"), "sensitivity must be a number between 0 and 1"),
        ("funasr_chunk_size_ms", 0, "funasr_chunk_size_ms must be a positive integer"),
        (
            "funasr_intra_op_num_threads",
            0,
            "funasr_intra_op_num_threads must be a positive integer",
        ),
    ],
)
def test_the_config_rejects_impossible_numbers(field: str, value: float, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        VADConfig(**{field: value})


# ── Choosing a backend ───────────────────────────────────────────────


def test_auto_takes_the_first_backend_that_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeSilero(_FakeVAD): ...

    class _FakeFunASR(_FakeVAD): ...

    class _FakeTen(_FakeVAD): ...

    monkeypatch.setattr(vad_factory, "SileroVAD", _FakeSilero)
    monkeypatch.setattr(vad_factory, "FunASROnnxVAD", _FakeFunASR)
    monkeypatch.setattr(vad_factory, "TenVAD", _FakeTen)

    assert isinstance(create_vad(), _FakeSilero)
    monkeypatch.setattr(vad_factory, "SileroVAD", _broken("silero missing"))
    assert isinstance(create_vad(), _FakeFunASR)
    monkeypatch.setattr(vad_factory, "FunASROnnxVAD", _broken("funasr missing"))
    assert isinstance(create_vad(), _FakeTen)


def test_auto_without_any_backend_says_how_to_install_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(vad_factory, "SileroVAD", _broken("silero missing"))
    monkeypatch.setattr(vad_factory, "FunASROnnxVAD", _broken("funasr missing"))
    monkeypatch.setattr(vad_factory, "TenVAD", _broken("ten missing"))

    with pytest.raises(RuntimeError, match="No VAD backend") as exc_info:
        create_vad()

    for extra in ("silero-vad", "funasr-vad", "ten-vad"):
        assert_extra_hint(str(exc_info.value), extra)
    assert exc_info.value.__notes__ == [
        "silero: RuntimeError: silero missing",
        "funasr: RuntimeError: funasr missing",
        "ten: RuntimeError: ten missing",
    ]
    assert str(exc_info.value.__cause__) == "ten missing"


@pytest.mark.parametrize(
    ("backend", "class_name"),
    [("silero", "SileroVAD"), ("funasr", "FunASROnnxVAD"), ("ten", "TenVAD")],
)
def test_a_named_backend_has_no_fallback(
    monkeypatch: pytest.MonkeyPatch, backend: str, class_name: str
) -> None:
    monkeypatch.setattr(vad_factory, class_name, _broken(f"{backend} missing"))

    with pytest.raises(RuntimeError, match=f"{backend} missing"):
        create_vad(backend)


def test_funasr_gets_its_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vad_factory, "FunASROnnxVAD", _FakeVAD)

    vad = create_vad(
        VADConfig(
            backend="funasr",
            funasr_model_dir="local-funasr-model",
            funasr_chunk_size_ms=160,
            funasr_device_id=0,
            funasr_quantize=True,
            funasr_intra_op_num_threads=2,
        )
    )

    assert vad.kwargs == {
        "model_dir": "local-funasr-model",
        "chunk_size_ms": 160,
        "device_id": 0,
        "quantize": True,
        "intra_op_num_threads": 2,
    }


@pytest.mark.parametrize(
    ("backend", "class_name", "default"),
    [("silero", "SileroVAD", 0.5), ("ten", "TenVAD", 0.4)],
)
def test_the_config_sets_the_rules_of_the_vad(
    monkeypatch: pytest.MonkeyPatch, backend: str, class_name: str, default: float
) -> None:
    monkeypatch.setattr(vad_factory, class_name, _FakeVAD)

    vad = create_vad(VADConfig(backend=backend, min_speech_duration_ms=100))  # type: ignore[arg-type]
    assert vad.configured == {
        "min_speech_duration_ms": 100,
        "min_silence_duration_ms": 50,
        "sensitivity": default,
    }

    vad = create_vad(VADConfig(backend=backend, sensitivity=0.7))  # type: ignore[arg-type]
    assert vad.configured["sensitivity"] == 0.7


@pytest.mark.parametrize("vad_class", [SileroVAD, FunASROnnxVAD, TenVAD])
async def test_the_session_can_release_the_model(
    monkeypatch: pytest.MonkeyPatch, vad_class: type[_VADBase]
) -> None:
    monkeypatch.setattr(
        vad_class, "_load_model", lambda self: setattr(self, "_model", MagicMock())
    )
    vad = vad_class()
    assert vad._model is not None

    await close_if_supported(vad)

    assert vad._model is None
