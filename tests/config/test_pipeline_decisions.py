"""The small pipeline rules several modules must answer the same way."""

from __future__ import annotations

from typing import Any

import pytest

from easycat import _pipeline_decisions as decisions
from easycat import providers
from easycat.noise_reduction import NoiseReducerConfig

_ROLE_PREDICATES: dict[str, tuple[Any, tuple[str, ...]]] = {
    "stt": (decisions.is_stt_provider_instance, decisions.STT_INSTANCE_METHODS),
    "tts": (decisions.is_tts_provider_instance, decisions.TTS_INSTANCE_METHODS),
    "vad": (decisions.is_vad_provider_instance, decisions.VAD_INSTANCE_METHODS),
    "noise_reducer": (
        decisions.is_noise_reducer_instance,
        decisions.NOISE_REDUCER_INSTANCE_METHODS,
    ),
    "echo_canceller": (
        decisions.is_echo_canceller_instance,
        decisions.ECHO_CANCELLER_INSTANCE_METHODS,
    ),
}

_ROLES = tuple(_ROLE_PREDICATES)


def _shaped_class(methods: tuple[str, ...]) -> type:
    """A class exposing exactly ``methods`` as callables."""
    return type("Shaped", (), {name: (lambda self, *a, **k: None) for name in methods})


# The method tuples, transcribed a SECOND time by hand. ``_shaped_class`` builds
# its fixtures from the leaf's own constants, so without an independent spelling
# a typo (``"sendaudio"``) would grow a matching attribute on the fixture and
# every predicate test would still pass.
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
    _predicate, methods = _ROLE_PREDICATES[role]
    assert methods == _EXPECTED_METHODS[role]


@pytest.mark.parametrize("role", _ROLES)
def test_method_tuples_name_real_members_of_the_provider_protocol(role: str) -> None:
    """A typo cannot hide behind ``_shaped_class``: the names must exist upstream.

    ``easycat.providers`` is the protocol every provider implements, so a method
    the leaf's tuple names must be declared there. (The tuples are the SUBSET the
    duck check needs, so a protocol may legitimately carry more.)
    """
    _predicate, methods = _ROLE_PREDICATES[role]
    declared = {name for name in vars(_ROLE_PROTOCOLS[role]) if not name.startswith("_")}
    assert set(methods) <= declared, sorted(set(methods) - declared)


@pytest.mark.parametrize("role", _ROLES)
def test_instance_predicates_accept_a_full_shape(role: str) -> None:
    predicate, methods = _ROLE_PREDICATES[role]
    assert predicate(_shaped_class(methods)()) is True


@pytest.mark.parametrize(
    ("role", "dropped"),
    [(role, method) for role, (_p, methods) in _ROLE_PREDICATES.items() for method in methods],
)
def test_instance_predicates_reject_a_partial_shape(role: str, dropped: str) -> None:
    predicate, methods = _ROLE_PREDICATES[role]
    partial = tuple(name for name in methods if name != dropped)
    assert predicate(_shaped_class(partial)()) is False


@pytest.mark.parametrize("role", _ROLES)
def test_instance_predicates_reject_a_class_object(role: str) -> None:
    # ``config/_factory.py``'s predicates guard with ``not isinstance(v, type)``
    # so a provider CLASS is never routed into ``inject_event_bus``.
    predicate, methods = _ROLE_PREDICATES[role]
    assert predicate(_shaped_class(methods)) is False


@pytest.mark.parametrize("role", _ROLES)
def test_provider_shape_accepts_a_class_object(role: str) -> None:
    # The looser predicate the leaf factories apply: ``create_vad`` and friends
    # hand a shape-matching CLASS straight back.
    _predicate, methods = _ROLE_PREDICATES[role]
    assert decisions.has_provider_shape(_shaped_class(methods), methods) is True
    assert decisions.has_provider_shape(_shaped_class(methods)(), methods) is True
    assert decisions.has_provider_shape(None, methods) is False


@pytest.mark.parametrize("role", _ROLES)
def test_instance_predicates_reject_a_config_and_a_string(role: str) -> None:
    predicate, _methods = _ROLE_PREDICATES[role]
    assert predicate(None) is False
    assert predicate("silero") is False
    assert predicate(NoiseReducerConfig()) is False


_LEAF_FACTORY_ROLES = ("vad", "noise_reducer", "echo_canceller")


def _leaf_factory(role: str) -> Any:
    from easycat.echo_cancellation import create_echo_canceller
    from easycat.noise_reduction import create_noise_reducer
    from easycat.vad.factory import create_vad

    return {
        "vad": create_vad,
        "noise_reducer": create_noise_reducer,
        "echo_canceller": create_echo_canceller,
    }[role]


@pytest.mark.parametrize("role", _LEAF_FACTORY_ROLES)
def test_leaf_factories_hand_back_exactly_the_shared_shape(role: str) -> None:
    """``create_vad`` / ``create_noise_reducer`` / ``create_echo_canceller`` agree.

    An object matching the shared tuple is returned unchanged, and dropping any
    one method takes it off the injected path entirely.
    """
    _predicate, methods = _ROLE_PREDICATES[role]
    factory = _leaf_factory(role)

    injected = _shaped_class(methods)()
    assert factory(injected) is injected

    for dropped in methods:
        partial = _shaped_class(tuple(n for n in methods if n != dropped))()
        with pytest.raises(ValueError):
            factory(partial)


@pytest.mark.parametrize("role", _LEAF_FACTORY_ROLES)
def test_leaf_factories_hand_back_a_shape_matching_class(role: str) -> None:
    # Unlike ``is_provider_instance``, these factories have no class-object guard.
    _predicate, methods = _ROLE_PREDICATES[role]
    shaped = _shaped_class(methods)
    assert _leaf_factory(role)(shaped) is shaped


def test_noise_reduction_enabled_table() -> None:
    cfg = NoiseReducerConfig()
    assert (
        decisions.noise_reduction_enabled(enable_noise_reduction=False, noise_reduction=None)
        is False
    )
    assert (
        decisions.noise_reduction_enabled(enable_noise_reduction=True, noise_reduction=None)
        is True
    )
    assert (
        decisions.noise_reduction_enabled(enable_noise_reduction=False, noise_reduction=cfg)
        is True
    )
    assert (
        decisions.noise_reduction_enabled(enable_noise_reduction=True, noise_reduction=cfg) is True
    )
