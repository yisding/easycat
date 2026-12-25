"""Telling a built provider from its config."""

from __future__ import annotations

from typing import Any

import pytest

from easycat import providers
from easycat._internal import provider_instances as decisions
from easycat._internal.provider_instances import is_provider_instance
from easycat.audio.noise_reduction import NoiseReducerConfig

_ROLE_METHODS: dict[str, tuple[str, ...]] = {
    "stt": decisions.STT_INSTANCE_METHODS,
    "tts": decisions.TTS_INSTANCE_METHODS,
    "vad": decisions.VAD_INSTANCE_METHODS,
    "noise_reducer": decisions.NOISE_REDUCER_INSTANCE_METHODS,
    "echo_canceller": decisions.ECHO_CANCELLER_INSTANCE_METHODS,
}

_ROLES = tuple(_ROLE_METHODS)


def _shaped_class(methods: tuple[str, ...]) -> type:
    """A class exposing exactly ``methods`` as callables."""
    return type("Shaped", (), {name: (lambda self, *a, **k: None) for name in methods})


# The method tuples, transcribed a SECOND time by hand. ``_shaped_class`` builds
# its fixtures from the leaf's own constants, so without an independent spelling
# a typo (``"sendaudio"``) would grow a matching attribute on the fixture and
# every test would still pass.
_EXPECTED_METHODS: dict[str, tuple[str, ...]] = {
    "stt": ("start_stream", "send_audio", "commit_segment", "end_stream", "events"),
    "tts": ("synthesize", "stop", "cancel"),
    "vad": ("process", "configure"),
    "noise_reducer": ("process",),
    "echo_canceller": ("process", "feed_reference"),
}

_ROLE_PROTOCOLS: dict[str, type] = {
    "stt": providers.STTProvider,
    "tts": providers.TTSProvider,
    "vad": providers.VADProvider,
    "noise_reducer": providers.NoiseReducer,
    "echo_canceller": providers.EchoCanceller,
}


@pytest.mark.parametrize("role", _ROLES)
def test_method_tuples_match_an_independent_transcription(role: str) -> None:
    methods = _ROLE_METHODS[role]
    assert methods == _EXPECTED_METHODS[role]


@pytest.mark.parametrize("role", _ROLES)
def test_method_tuples_name_real_members_of_the_provider_protocol(role: str) -> None:
    """A typo cannot hide behind ``_shaped_class``: the names must exist upstream.

    ``easycat.providers`` is the protocol every provider implements, so a method
    the leaf's tuple names must be declared there. (The tuples are the SUBSET the
    duck check needs, so a protocol may legitimately carry more.)
    """
    methods = _ROLE_METHODS[role]
    declared = {name for name in vars(_ROLE_PROTOCOLS[role]) if not name.startswith("_")}
    assert set(methods) <= declared, sorted(set(methods) - declared)


@pytest.mark.parametrize("role", _ROLES)
def test_is_provider_instance_accepts_a_full_shape(role: str) -> None:
    methods = _ROLE_METHODS[role]
    assert is_provider_instance(_shaped_class(methods)(), methods) is True


@pytest.mark.parametrize(
    ("role", "dropped"),
    [(role, method) for role, methods in _ROLE_METHODS.items() for method in methods],
)
def test_is_provider_instance_rejects_a_partial_shape(role: str, dropped: str) -> None:
    methods = _ROLE_METHODS[role]
    partial = tuple(name for name in methods if name != dropped)
    assert is_provider_instance(_shaped_class(partial)(), methods) is False


@pytest.mark.parametrize("role", _ROLES)
def test_is_provider_instance_rejects_a_class_object(role: str) -> None:
    # A provider CLASS has the methods too, and it is not a provider to use.
    methods = _ROLE_METHODS[role]
    assert is_provider_instance(_shaped_class(methods), methods) is False


@pytest.mark.parametrize("role", _ROLES)
def test_is_provider_instance_rejects_a_config_and_a_string(role: str) -> None:
    methods = _ROLE_METHODS[role]
    assert is_provider_instance(None, methods) is False
    assert is_provider_instance("silero", methods) is False
    assert is_provider_instance(NoiseReducerConfig(), methods) is False


_LEAF_FACTORY_ROLES = ("vad", "noise_reducer", "echo_canceller")


def _leaf_factory(role: str) -> Any:
    from easycat.audio.echo_cancellation import create_echo_canceller
    from easycat.audio.noise_reduction import create_noise_reducer
    from easycat.vad.factory import create_vad

    return {
        "vad": create_vad,
        "noise_reducer": create_noise_reducer,
        "echo_canceller": create_echo_canceller,
    }[role]


@pytest.mark.parametrize("role", _LEAF_FACTORY_ROLES)
def test_leaf_factories_hand_back_exactly_the_shared_shape(role: str) -> None:
    """``create_vad`` / ``create_noise_reducer`` / ``create_echo_canceller`` agree.

    An object matching the stage's method tuple is returned unchanged, and
    dropping any one method takes it off the injected path entirely.
    """
    methods = _ROLE_METHODS[role]
    factory = _leaf_factory(role)

    injected = _shaped_class(methods)()
    assert factory(injected) is injected

    for dropped in methods:
        partial = _shaped_class(tuple(n for n in methods if n != dropped))()
        with pytest.raises(ValueError):
            factory(partial)


@pytest.mark.parametrize("role", _LEAF_FACTORY_ROLES)
def test_leaf_factories_reject_a_provider_class(role: str) -> None:
    methods = _ROLE_METHODS[role]
    with pytest.raises(ValueError, match="is a class, so create an instance of it first"):
        _leaf_factory(role)(_shaped_class(methods))
