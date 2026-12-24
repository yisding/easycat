"""Match the TTS output format to the transport.

:meth:`EasyConfig.__post_init__` calls :func:`align_tts_config_to_transport`,
so a Twilio 8 kHz mulaw stream does not get the 24 kHz studio default. Each TTS
config knows which rates its provider can return, so the config does the work in
its optional ``with_output_format(target)`` method.
"""

from __future__ import annotations

from typing import TypeVar

from easycat.audio.format import AudioFormat

ConfigT = TypeVar("ConfigT")


def _transport_tts_output_format(transport: object) -> AudioFormat | None:
    preferred = getattr(transport, "preferred_tts_output_format", None)
    if isinstance(preferred, AudioFormat):
        return preferred

    transport_fmt = getattr(transport, "audio_format", None)
    if isinstance(transport_fmt, AudioFormat):
        return transport_fmt
    return None


def align_tts_config_to_transport(tts_config: ConfigT, transport: object) -> ConfigT:
    """Return ``tts_config`` retargeted to the transport's preferred PCM format.

    The config is returned unchanged when the transport states no format, or
    when the config does not define ``with_output_format``.
    """
    target = _transport_tts_output_format(transport)
    adapt = getattr(tts_config, "with_output_format", None)
    if target is None or not callable(adapt):
        return tts_config
    return adapt(target)
