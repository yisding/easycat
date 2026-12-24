"""Small pipeline rules that several modules must answer the same way.

* Is this value already a provider, or only its config? Session construction and
  the provider catalogs behind ``create_stt``, ``create_vad`` and the others all
  ask it.
* Is a noise reducer built? Session construction and the startup banner ask it.

The module imports only the standard library, so any of them can import it.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

# The duck-typed method tuples that discriminate a live provider *instance*
# from a provider *config*.
# ``tests/config/test_pipeline_decisions.py`` pins them against an independent
# transcription and against the ``easycat.providers`` protocols.
STT_INSTANCE_METHODS: tuple[str, ...] = (
    "start_stream",
    "send_audio",
    "commit_segment",
    "end_stream",
    "events",
)
TTS_INSTANCE_METHODS: tuple[str, ...] = ("synthesize", "stop", "cancel")
VAD_INSTANCE_METHODS: tuple[str, ...] = ("process", "configure")
NOISE_REDUCER_INSTANCE_METHODS: tuple[str, ...] = ("process",)
ECHO_CANCELLER_INSTANCE_METHODS: tuple[str, ...] = ("process", "feed_reference")


def is_provider_instance(value: Any, methods: Sequence[str]) -> bool:
    """Whether ``value`` is a live object exposing every method in ``methods``.

    A provider *class* has the methods too, but it is not a built provider.
    """
    return not isinstance(value, type) and all(
        callable(getattr(value, name, None)) for name in methods
    )


def is_stt_provider_instance(value: Any) -> bool:
    """Whether ``value`` is a live STT provider rather than an STT config."""
    return is_provider_instance(value, STT_INSTANCE_METHODS)


def is_tts_provider_instance(value: Any) -> bool:
    """Whether ``value`` is a live TTS provider rather than a TTS config."""
    return is_provider_instance(value, TTS_INSTANCE_METHODS)


def is_vad_provider_instance(value: Any) -> bool:
    """Whether ``value`` is a live VAD provider rather than a VAD config."""
    return is_provider_instance(value, VAD_INSTANCE_METHODS)


def is_noise_reducer_instance(value: Any) -> bool:
    """Whether ``value`` is a live noise reducer rather than a reducer config."""
    return is_provider_instance(value, NOISE_REDUCER_INSTANCE_METHODS)


def is_echo_canceller_instance(value: Any) -> bool:
    """Whether ``value`` is a live echo canceller rather than an AEC config."""
    return is_provider_instance(value, ECHO_CANCELLER_INSTANCE_METHODS)


def noise_reduction_enabled(*, enable_noise_reduction: Any, noise_reduction: Any) -> bool:
    """The single expression that decides whether a reducer is built at all.

    An explicit ``noise_reduction=`` value opts in on its own, so the flag only
    has to carry the "default reducer, please" case.
    """
    return bool(enable_noise_reduction or noise_reduction is not None)
