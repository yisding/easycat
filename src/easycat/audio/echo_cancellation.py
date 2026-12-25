"""Echo cancellation with LiveKit's AudioProcessingModule (WebRTC AEC3).

It takes the bot's own voice out of the microphone audio, before noise reduction and VAD.
``feed_reference`` gets what the speaker plays. Needs ``easycat[aec]``.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, get_args

from easycat._internal.choices import FallbackPolicy, require_choice
from easycat._internal.extras import make_version_info, require_module
from easycat._internal.logging import warn_once
from easycat._internal.provider_catalog import ProviderCatalog
from easycat._internal.provider_instances import ECHO_CANCELLER_INSTANCE_METHODS
from easycat.audio.format import AudioChunk, AudioFormat

logger = logging.getLogger(__name__)

# 10 ms frame sizes at common sample rates (samples per frame).
_FRAME_SAMPLES_BY_RATE: dict[int, int] = {
    8000: 80,
    16000: 160,
    24000: 240,
    48000: 480,
}


def _frame_samples_for_rate(sample_rate: int) -> int:
    """Return the samples in 10 ms, or raise for a rate that WebRTC does not support."""
    samples = _FRAME_SAMPLES_BY_RATE.get(sample_rate)
    if samples is None:
        supported = ", ".join(str(r) for r in sorted(_FRAME_SAMPLES_BY_RATE))
        raise ValueError(
            f"Unsupported sample rate {sample_rate} Hz for WebRTC AEC. "
            f"Supported rates: {supported}. Resample to one of these "
            "(e.g. 16000 or 48000) before echo cancellation."
        )
    return samples


# ── LiveKit AEC ───────────────────────────────────────────────────


class LiveKitAEC:
    """Echo canceller using LiveKit's AudioProcessingModule (WebRTC AEC3)."""

    def __init__(self) -> None:
        self._rtc = require_module("livekit.rtc", extra="aec", purpose="Echo cancellation")
        self._apm: Any = self._rtc.AudioProcessingModule(echo_cancellation=True)
        # Both streams must have one rate, and the first chunk of either sets it.
        self._stream_rate: int | None = None
        self._near = _FrameBuffer()
        self._far = _FrameBuffer()
        logger.info("LiveKit AEC initialized")

    async def process(self, chunk: AudioChunk) -> AudioChunk:
        """Take the echo out of microphone audio.

        The result covers the 10 ms frames that are complete, so it can be up to one frame
        shorter or longer than *chunk*.
        """
        # The module writes its result into the frame that it gets.
        cleaned = [
            bytes(frame.data) for frame in self._run_frames(chunk, self._near, "process_stream")
        ]
        return AudioChunk(data=b"".join(cleaned), format=chunk.format, timestamp=chunk.timestamp)

    def feed_reference(self, chunk: AudioChunk) -> None:
        """Take in audio that the speaker plays, which is what the echo consists of."""
        for _frame in self._run_frames(chunk, self._far, "process_reverse_stream"):
            pass

    def _run_frames(self, chunk: AudioChunk, buffer: _FrameBuffer, method: str) -> Iterator[Any]:
        """Give each complete 10 ms frame to *method* of the module, and yield it after that.

        A partial frame waits in *buffer* for the next chunk. Silence in its place would go
        into the filter and move the two streams apart.
        """
        fmt = chunk.format
        frame_samples = _frame_samples_for_rate(fmt.sample_rate)
        self._check_stream_rate(fmt.sample_rate)
        frame_bytes = frame_samples * fmt.frame_size

        if buffer.format != fmt:
            buffer.data = b""
            buffer.format = fmt
        buffer.data += chunk.data
        while len(buffer.data) >= frame_bytes:
            # Shorten the buffer before the call, so that a frame that fails is not tried again.
            data, buffer.data = buffer.data[:frame_bytes], buffer.data[frame_bytes:]
            frame = self._rtc.AudioFrame(
                data=data,
                sample_rate=fmt.sample_rate,
                num_channels=fmt.channels,
                samples_per_channel=frame_samples,
            )
            getattr(self._apm, method)(frame)
            yield frame

    def _check_stream_rate(self, sample_rate: int) -> None:
        if self._stream_rate is None:
            self._stream_rate = sample_rate
        elif sample_rate != self._stream_rate:
            raise ValueError(
                "AEC near-end and far-end sample rates must match: "
                f"already processing at {self._stream_rate} Hz but received "
                f"{sample_rate} Hz. Resample both streams to a common rate."
            )

    def close(self) -> None:
        """Release the module."""
        self._apm = None
        self._near = _FrameBuffer()
        self._far = _FrameBuffer()

    def version_info(self) -> dict[str, str]:
        return make_version_info("livekit", model="webrtc-aec3", package="livekit")


@dataclass
class _FrameBuffer:
    """The audio of one direction that does not fill a frame yet, and its format."""

    data: bytes = b""
    format: AudioFormat | None = None


# ── Passthrough (no-op) ──────────────────────────────────────────


class PassthroughAEC:
    """No-op echo canceller that passes audio through unchanged."""

    is_passthrough_provider = True

    async def process(self, chunk: AudioChunk) -> AudioChunk:
        return chunk

    def feed_reference(self, chunk: AudioChunk) -> None:
        pass

    def version_info(self) -> dict[str, str]:
        return make_version_info("passthrough")


# ── Config & factory ─────────────────────────────────────────────


@dataclass
class EchoCancellationConfig:
    """Remove the bot's own voice from what the microphone hears.

    Needs ``easycat[aec]``. With the ``"passthrough"`` policy a bot without the extra
    runs with a warning, and with ``"error"`` it does not start.
    """

    enabled: bool = True
    fallback_policy: FallbackPolicy = "passthrough"

    def __post_init__(self) -> None:
        require_choice(
            "EchoCancellationConfig.fallback_policy",
            self.fallback_policy,
            get_args(FallbackPolicy),
        )


_CATALOG = ProviderCatalog(
    "echo canceller",
    instance_methods=ECHO_CANCELLER_INSTANCE_METHODS,
    entry_point_group="easycat.echo_canceller_providers",
    builtin_names=("livekit", "passthrough"),
    builtin_config=lambda name: EchoCancellationConfig(enabled=name == "livekit"),
)

register_echo_canceller_provider = _CATALOG.register
available_echo_canceller_providers = _CATALOG.available_names


def create_echo_canceller(config: Any = None) -> Any:
    """Build an echo canceller from a name or a config. ``None`` cancels nothing.

    Without LiveKit the ``fallback_policy`` of the config decides between audio that passes
    through and ``RuntimeError``.
    """
    if isinstance(config, str):
        config = _CATALOG.parse_string(config)
    if config is None:
        return PassthroughAEC()
    if not isinstance(config, EchoCancellationConfig):
        return _CATALOG.create(config)
    if not config.enabled:
        return PassthroughAEC()

    try:
        return LiveKitAEC()
    except (ImportError, RuntimeError) as exc:
        if config.fallback_policy == "error":
            raise RuntimeError(
                f"Echo cancellation requested but LiveKit AEC is unavailable: {exc}"
            ) from exc
        warn_once(logger, "LiveKit AEC not available, falling back to passthrough: %s", exc)
        return PassthroughAEC()
