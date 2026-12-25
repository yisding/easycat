"""Is this value a built provider, or only the config of one?

Session construction and the provider catalogs behind ``create_stt``,
``create_vad`` and the others all ask it. This module imports only the standard
library, so any of them can import it.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

# The duck-typed method tuples that discriminate a live provider *instance*
# from a provider *config*.
# ``tests/providers/test_provider_instances.py`` pins them against an independent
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
