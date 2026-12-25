"""Audio data and what EasyCat does to it between the microphone and the models.

``format`` defines :class:`AudioChunk`, the unit of audio that every provider
takes and returns. ``convert`` and ``g711`` change its rate and encoding,
``queue`` bounds how much of it may wait, and ``dtmf_tones`` makes key tones.
``echo_cancellation`` and ``noise_reduction`` clean the microphone signal.
"""

from easycat.audio.echo_cancellation import EchoCancellationConfig, create_echo_canceller
from easycat.audio.format import (
    PCM16_MONO_8K,
    PCM16_MONO_16K,
    PCM16_MONO_24K,
    PCM16_MONO_48K,
    AudioChunk,
    AudioFormat,
)
from easycat.audio.noise_reduction import NoiseReducerConfig, create_noise_reducer

__all__ = [
    "PCM16_MONO_8K",
    "PCM16_MONO_16K",
    "PCM16_MONO_24K",
    "PCM16_MONO_48K",
    "AudioChunk",
    "AudioFormat",
    "EchoCancellationConfig",
    "NoiseReducerConfig",
    "create_echo_canceller",
    "create_noise_reducer",
]
