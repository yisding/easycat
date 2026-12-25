"""Noise reduction with RNNoise.

:func:`create_noise_reducer` uses RNNoise when it is installed, and otherwise lets the audio
through unchanged. Needs ``easycat[rnnoise]``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Literal, TypeAlias, get_args

from easycat._internal.choices import FallbackPolicy, require_choice
from easycat._internal.extras import make_version_info, require_module
from easycat._internal.logging import warn_once
from easycat._internal.provider_catalog import ProviderCatalog
from easycat._internal.provider_instances import NOISE_REDUCER_INSTANCE_METHODS
from easycat.audio.convert import (
    AudioFrameAligner,
    PCM16StreamResampler,
    to_mono_chunk,
    validate_pcm16_format,
)
from easycat.audio.format import AudioChunk, AudioFormat

logger = logging.getLogger(__name__)

# RNNoise takes 10 ms of mono audio at 48 kHz.
_RNNOISE_RATE = 48_000
_RNNOISE_FRAME_SAMPLES = 480

NoiseReducerBackend: TypeAlias = Literal["auto", "rnnoise"]
_BACKENDS: tuple[NoiseReducerBackend, ...] = get_args(NoiseReducerBackend)

_INSTALL_HINT = (
    "No noise-reduction backend is installed. Install RNNoise with: "
    "uv add 'easycat[rnnoise]'. From the EasyCat repo, use: "
    "uv sync --extra rnnoise --group dev. "
    "Pass NoiseReducerConfig(backend='rnnoise') to require it, or "
    "fallback_policy='error' to fail loudly instead of "
    "passing audio through unchanged."
)


class RNNoiseReducer:
    """Noise reducer with RNNoise, a recurrent network that removes steady noise.

    It takes PCM16 of any rate and channel count, and returns mono at the same rate.
    """

    def __init__(self) -> None:
        self._state: Any = None
        self._stream_rate: int | None = None
        self._source_frame_aligner = AudioFrameAligner()
        self._input_resampler = PCM16StreamResampler(_RNNOISE_RATE)
        self._output_resampler = PCM16StreamResampler(_RNNOISE_RATE)
        # Audio at 48 kHz that does not fill a frame yet. The network carries state from
        # frame to frame, so silence in the place of the missing audio would disturb it.
        self._buffer_48k = b""
        try:
            self._rnnoise: Any = require_module(
                "pyrnnoise.rnnoise", extra="rnnoise", purpose="RNNoise"
            )
        except ImportError as exc:
            raise RuntimeError(str(exc)) from exc
        self._state = self._rnnoise.create()
        if not self._state:
            raise RuntimeError("Failed to create RNNoise state.")
        logger.info("RNNoise loaded")

    async def process(self, chunk: AudioChunk) -> AudioChunk:
        """Take the noise out of an audio chunk.

        The result covers the frames that are complete, so it can be a little shorter or
        longer than *chunk*. :meth:`flush` returns the rest.
        """
        fmt = chunk.format
        validate_pcm16_format("RNNoiseReducer input", fmt)
        if fmt.sample_rate != self._stream_rate:
            # The result has the rate of the input, and one chunk cannot hold two rates.
            self._drop_audio()
            self._stream_rate = fmt.sample_rate
            self._output_resampler = PCM16StreamResampler(fmt.sample_rate)

        mono = to_mono_chunk(self._source_frame_aligner.align(chunk))
        self._buffer_48k += self._input_resampler.process(mono.data, fmt.sample_rate)
        cleaned = self._output_resampler.process(self._run_frames(), _RNNOISE_RATE)
        return AudioChunk(data=cleaned, format=mono.format, timestamp=chunk.timestamp)

    def flush(self) -> AudioChunk:
        """Return the audio that is still inside, at the end of a stream."""
        rate = self._stream_rate or _RNNOISE_RATE
        self._buffer_48k += self._input_resampler.finish()
        rest_bytes = len(self._buffer_48k) % (_RNNOISE_FRAME_SAMPLES * 2)
        padding = bytes(_RNNOISE_FRAME_SAMPLES * 2 - rest_bytes) if rest_bytes else b""
        self._buffer_48k += padding
        cleaned_48k = self._run_frames()
        cleaned = self._output_resampler.process(
            cleaned_48k[: len(cleaned_48k) - len(padding)], _RNNOISE_RATE
        )
        cleaned += self._output_resampler.finish()
        self._drop_audio()
        return AudioChunk(
            data=cleaned, format=AudioFormat(sample_rate=rate, channels=1, sample_width=2)
        )

    def _run_frames(self) -> bytes:
        """Run RNNoise on every complete frame of the buffer."""
        import numpy as np

        frame_bytes = _RNNOISE_FRAME_SAMPLES * 2
        cleaned: list[bytes] = []
        while len(self._buffer_48k) >= frame_bytes:
            frame = np.frombuffer(self._buffer_48k[:frame_bytes], dtype="<i2")
            self._buffer_48k = self._buffer_48k[frame_bytes:]
            samples, _speech_prob = self._rnnoise.process_mono_frame(self._state, frame)
            cleaned.append(samples.astype("<i2").tobytes())
        return b"".join(cleaned)

    def _drop_audio(self) -> None:
        self._stream_rate = None
        self._source_frame_aligner.reset()
        self._input_resampler.reset()
        self._output_resampler.reset()
        self._buffer_48k = b""

    def close(self) -> None:
        """Release the memory of the network."""
        self._drop_audio()
        if self._state:
            self._rnnoise.destroy(self._state)
            self._state = None

    def __del__(self) -> None:
        # The state is memory of a C library, which Python does not free.
        if self._state:
            self.close()

    def version_info(self) -> dict[str, str]:
        return make_version_info("rnnoise", model="rnnoise", package="pyrnnoise")


class PassthroughNoiseReducer:
    """No-op reducer that passes audio through unchanged."""

    is_passthrough_provider = True

    async def process(self, chunk: AudioChunk) -> AudioChunk:
        return chunk

    def version_info(self) -> dict[str, str]:
        return make_version_info("passthrough")


# ── Config & factory ─────────────────────────────────────────────


@dataclass
class NoiseReducerConfig:
    """Remove steady noise, such as a fan, from the microphone audio.

    Needs ``easycat[rnnoise]``. ``"auto"`` uses RNNoise when it is installed, and
    ``fallback_policy`` says what happens when it is not. ``"rnnoise"`` always needs it.
    """

    backend: NoiseReducerBackend = "auto"
    fallback_policy: FallbackPolicy = "passthrough"

    def __post_init__(self) -> None:
        require_choice("NoiseReducerConfig.backend", self.backend, _BACKENDS)
        require_choice(
            "NoiseReducerConfig.fallback_policy", self.fallback_policy, get_args(FallbackPolicy)
        )


_CATALOG = ProviderCatalog(
    "noise reducer",
    instance_methods=NOISE_REDUCER_INSTANCE_METHODS,
    entry_point_group="easycat.noise_reducer_providers",
    builtin_names=_BACKENDS,
    builtin_config=lambda name: NoiseReducerConfig(backend=name),  # type: ignore[arg-type]
)

register_noise_reducer_provider = _CATALOG.register
available_noise_reducer_providers = _CATALOG.available_names


def create_noise_reducer(config: Any = None) -> Any:
    """Build a noise reducer from a name, a config, or nothing for RNNoise if installed."""
    if isinstance(config, str):
        config = _CATALOG.parse_string(config)
    if config is None:
        config = NoiseReducerConfig()
    if not isinstance(config, NoiseReducerConfig):
        return _CATALOG.create(config)

    require_choice("NoiseReducerConfig.backend", config.backend, _BACKENDS)
    try:
        return RNNoiseReducer()
    except (RuntimeError, ImportError) as exc:
        if config.backend == "rnnoise":
            raise
        if config.fallback_policy == "error":
            raise RuntimeError(_INSTALL_HINT) from exc
    warn_once(logger, "%s Falling back to passthrough (no noise reduction).", _INSTALL_HINT)
    return PassthroughNoiseReducer()
