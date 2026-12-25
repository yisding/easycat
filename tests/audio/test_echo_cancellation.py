"""Echo cancellation, with a stand-in for LiveKit's audio module."""

from __future__ import annotations

import struct
from types import SimpleNamespace

import pytest

from easycat.audio import echo_cancellation
from easycat.audio.echo_cancellation import (
    EchoCancellationConfig,
    LiveKitAEC,
    PassthroughAEC,
    create_echo_canceller,
)
from easycat.audio.format import PCM16_MONO_16K, PCM16_MONO_48K, AudioChunk, AudioFormat

_STEREO_16K = AudioFormat(sample_rate=16000, channels=2, sample_width=2)


class _FakeModule:
    """Keeps the frames of both streams. Its result is the frame with 1 added to each byte."""

    def __init__(self, *, echo_cancellation: bool) -> None:
        assert echo_cancellation
        self.near: list[bytes] = []
        self.far: list[bytes] = []

    def process_stream(self, frame: SimpleNamespace) -> None:
        self.near.append(bytes(frame.data))
        # The real module also writes its result into the frame.
        frame.data = bytes((byte + 1) % 256 for byte in frame.data)

    def process_reverse_stream(self, frame: SimpleNamespace) -> None:
        self.far.append(bytes(frame.data))


def _audio_frame(
    *, data: bytes, sample_rate: int, num_channels: int, samples_per_channel: int
) -> SimpleNamespace:
    assert samples_per_channel == sample_rate // 100
    assert len(data) == samples_per_channel * num_channels * 2
    return SimpleNamespace(data=data)


@pytest.fixture
def livekit(monkeypatch: pytest.MonkeyPatch) -> None:
    rtc = SimpleNamespace(AudioProcessingModule=_FakeModule, AudioFrame=_audio_frame)
    monkeypatch.setattr(echo_cancellation, "require_module", lambda *_args, **_kwargs: rtc)


@pytest.fixture
def no_livekit(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise ImportError("livekit unavailable")

    monkeypatch.setattr(echo_cancellation, "require_module", fail)


def _chunk(value: int, n_samples: int, fmt: AudioFormat = PCM16_MONO_16K) -> AudioChunk:
    return AudioChunk(data=struct.pack("<h", value) * n_samples, format=fmt, timestamp=1.5)


# ── LiveKitAEC ───────────────────────────────────────────────────────


async def test_the_result_of_the_module_comes_back(livekit: None) -> None:
    aec = LiveKitAEC()

    # 20 ms at 16 kHz is two frames.
    result = await aec.process(_chunk(0x0101, 320))

    assert result == _chunk(0x0202, 320)
    assert len(aec._apm.near) == 2


@pytest.mark.parametrize("sample_rate", [8000, 16000, 24000, 48000])
def test_the_reference_goes_in_as_10_ms_frames(livekit: None, sample_rate: int) -> None:
    aec = LiveKitAEC()
    fmt = AudioFormat(sample_rate=sample_rate, channels=1, sample_width=2)

    aec.feed_reference(_chunk(75, sample_rate * 30 // 1000, fmt))

    assert len(aec._apm.far) == 3


async def test_a_partial_frame_waits_for_the_next_chunk(livekit: None) -> None:
    """Silence in its place would go into the filter and move the two streams apart."""
    aec = LiveKitAEC()

    first = await aec.process(_chunk(200, 240))
    second = await aec.process(_chunk(200, 80))
    for n_samples in (240, 80):
        aec.feed_reference(_chunk(200, n_samples))

    assert [len(first.data), len(second.data)] == [320, 320]
    assert aec._apm.near == aec._apm.far == [_chunk(200, 160).data] * 2


async def test_a_partial_frame_of_another_format_is_dropped(livekit: None) -> None:
    """One mono sample too many would swap the left and right channels of all that follows."""
    aec = LiveKitAEC()
    stereo = AudioChunk(struct.pack("<2h", 1000, -1000) * 320, _STEREO_16K)

    await aec.process(_chunk(7, 161))
    await aec.process(stereo)
    aec.feed_reference(_chunk(7, 161))
    aec.feed_reference(stereo)

    assert aec._apm.near[1:] == aec._apm.far[1:] == [stereo.data[:640], stereo.data[640:]]


async def test_both_streams_need_the_same_rate(livekit: None) -> None:
    aec = LiveKitAEC()
    await aec.process(_chunk(0, 160))

    with pytest.raises(ValueError, match="sample rates must match"):
        aec.feed_reference(_chunk(0, 480, PCM16_MONO_48K))


async def test_a_rate_that_webrtc_does_not_support_is_an_error(livekit: None) -> None:
    fmt = AudioFormat(sample_rate=44_100, channels=1, sample_width=2)

    with pytest.raises(ValueError, match="Unsupported sample rate 44100"):
        await LiveKitAEC().process(_chunk(0, 441, fmt))


# ── create_echo_canceller ────────────────────────────────────────────


async def test_nothing_is_cancelled_unless_asked_for(livekit: None) -> None:
    for config in (None, "passthrough", EchoCancellationConfig(enabled=False)):
        aec = create_echo_canceller(config)
        assert isinstance(aec, PassthroughAEC)

    chunk = _chunk(1, 80)
    aec.feed_reference(chunk)
    assert await aec.process(chunk) is chunk


def test_an_enabled_config_builds_the_real_one(livekit: None) -> None:
    assert isinstance(create_echo_canceller(EchoCancellationConfig()), LiveKitAEC)
    assert isinstance(create_echo_canceller("livekit"), LiveKitAEC)


def test_without_livekit_the_policy_decides(no_livekit: None) -> None:
    assert isinstance(create_echo_canceller(EchoCancellationConfig()), PassthroughAEC)
    with pytest.raises(RuntimeError, match="LiveKit AEC is unavailable"):
        create_echo_canceller(EchoCancellationConfig(fallback_policy="error"))


def test_the_config_rejects_an_unknown_policy() -> None:
    with pytest.raises(ValueError, match="fallback_policy must be one of .*, not 'silent'"):
        EchoCancellationConfig(fallback_policy="silent")  # type: ignore[arg-type]
