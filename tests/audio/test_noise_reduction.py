"""Noise reduction, with a stand-in for the RNNoise bindings."""

from __future__ import annotations

import logging
import struct

import numpy as np
import pytest

from easycat.audio import noise_reduction
from easycat.audio.format import PCM16_MONO_16K, PCM16_MONO_48K, AudioChunk, AudioFormat
from easycat.audio.noise_reduction import (
    NoiseReducerConfig,
    PassthroughNoiseReducer,
    RNNoiseReducer,
    create_noise_reducer,
)

_STEREO_48K = AudioFormat(sample_rate=48_000, channels=2, sample_width=2)


class _FakeRNNoise:
    """Returns each frame as it is, and keeps them all."""

    def __init__(self) -> None:
        self.frames: list[np.ndarray] = []
        self.open_states = 0

    def create(self) -> object:
        self.open_states += 1
        return object()

    def destroy(self, _state: object) -> None:
        self.open_states -= 1

    def process_mono_frame(self, state: object, frame: np.ndarray) -> tuple[np.ndarray, float]:
        assert state is not None
        assert frame.dtype == np.int16
        assert frame.shape == (480,)
        self.frames.append(frame)
        return frame.copy(), 0.0


@pytest.fixture
def rnnoise(monkeypatch: pytest.MonkeyPatch) -> _FakeRNNoise:
    fake = _FakeRNNoise()
    monkeypatch.setattr(noise_reduction, "require_module", lambda *_args, **_kwargs: fake)
    return fake


@pytest.fixture
def no_rnnoise(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise ImportError("RNNoise unavailable")

    monkeypatch.setattr(noise_reduction, "require_module", fail)


def _chunk(samples: list[int], fmt: AudioFormat = PCM16_MONO_48K) -> AudioChunk:
    return AudioChunk(data=struct.pack(f"<{len(samples)}h", *samples), format=fmt)


async def _clean(reducer: RNNoiseReducer, *chunks: AudioChunk) -> list[int]:
    """Return all samples that come out for *chunks*, with the ones from ``flush()``."""
    data = b"".join([(await reducer.process(chunk)).data for chunk in chunks])
    data += reducer.flush().data
    return list(struct.unpack(f"<{len(data) // 2}h", data))


# ── RNNoiseReducer ───────────────────────────────────────────────────


async def test_audio_comes_back_at_its_own_rate(rnnoise: _FakeRNNoise) -> None:
    reducer = RNNoiseReducer()

    result = await reducer.process(_chunk([1000] * 320, PCM16_MONO_16K))
    tail = reducer.flush()

    assert result.format == tail.format == PCM16_MONO_16K
    assert len(result.data) + len(tail.data) == 320 * 2
    assert rnnoise.frames


async def test_a_partial_frame_waits_for_the_next_chunk(rnnoise: _FakeRNNoise) -> None:
    """Silence in its place would disturb the network, which has state."""
    reducer = RNNoiseReducer()

    output = await _clean(reducer, _chunk([1000] * 500), _chunk([2000] * 480))

    assert output == [1000] * 500 + [2000] * 480
    assert len(rnnoise.frames) == 3
    # Only the last frame of the stream is filled up.
    assert all(frame.all() for frame in rnnoise.frames[:2])
    assert not rnnoise.frames[2][20:].any()


async def test_stereo_becomes_mono(rnnoise: _FakeRNNoise) -> None:
    reducer = RNNoiseReducer()

    result = await reducer.process(_chunk([1000, -400] * 480, _STEREO_48K))

    assert result.format == PCM16_MONO_48K
    assert result.data == _chunk([300] * 480).data


async def test_a_stereo_frame_that_was_cut_in_two_is_joined(rnnoise: _FakeRNNoise) -> None:
    output = await _clean(
        RNNoiseReducer(),
        _chunk([100, 300, 1000], _STEREO_48K),
        _chunk([2000, 3000, 4000], _STEREO_48K),
    )

    assert output == [200, 1500, 3500]


async def test_another_channel_count_keeps_the_audio_but_not_half_a_frame(
    rnnoise: _FakeRNNoise,
) -> None:
    output = await _clean(
        RNNoiseReducer(), _chunk([200, 200, 999], _STEREO_48K), _chunk([300] * 100)
    )

    assert output == [200] + [300] * 100


async def test_another_rate_starts_over(rnnoise: _FakeRNNoise) -> None:
    reducer = RNNoiseReducer()
    await reducer.process(_chunk([1000] * 100))

    result = await reducer.process(_chunk([0] * 160, PCM16_MONO_16K))
    tail = reducer.flush()

    assert not any(result.data + tail.data)


@pytest.mark.parametrize(
    "fmt",
    [
        AudioFormat(sample_rate=48_000, channels=1, sample_width=1),
        AudioFormat(sample_rate=48_000, channels=1, sample_width=2, encoding="mulaw"),
    ],
)
async def test_only_pcm16_is_accepted(rnnoise: _FakeRNNoise, fmt: AudioFormat) -> None:
    with pytest.raises(ValueError, match="PCM16"):
        await RNNoiseReducer().process(AudioChunk(data=bytes(480), format=fmt))


def test_close_releases_the_network_once(rnnoise: _FakeRNNoise) -> None:
    reducer = RNNoiseReducer()
    assert rnnoise.open_states == 1

    reducer.close()
    reducer.close()

    assert rnnoise.open_states == 0


# ── create_noise_reducer ─────────────────────────────────────────────


def test_rnnoise_is_used_when_it_is_installed(rnnoise: _FakeRNNoise) -> None:
    for config in (None, "auto", "rnnoise", NoiseReducerConfig()):
        assert isinstance(create_noise_reducer(config), RNNoiseReducer)


async def test_without_rnnoise_the_audio_passes_through_and_a_warning_says_so(
    no_rnnoise: None, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="easycat.audio.noise_reduction"):
        reducer = create_noise_reducer()

    assert isinstance(reducer, PassthroughNoiseReducer)
    chunk = _chunk([1, 2, 3])
    assert await reducer.process(chunk) is chunk
    assert "passthrough" in caplog.text
    assert "uv add 'easycat[rnnoise]'" in caplog.text
    assert "uv sync --extra rnnoise --group dev" in caplog.text


def test_without_rnnoise_a_strict_config_fails(no_rnnoise: None) -> None:
    with pytest.raises(RuntimeError, match=r"uv add 'easycat\[rnnoise\]'"):
        create_noise_reducer(NoiseReducerConfig(fallback_policy="error"))
    with pytest.raises(RuntimeError, match="RNNoise unavailable"):
        create_noise_reducer("rnnoise")


def test_the_config_rejects_unknown_words() -> None:
    with pytest.raises(ValueError, match="backend must be one of .*, not 'rnnoize'"):
        NoiseReducerConfig(backend="rnnoize")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="fallback_policy must be one of .*, not 'boom'"):
        NoiseReducerConfig(fallback_policy="boom")  # type: ignore[arg-type]

    config = NoiseReducerConfig()
    config.backend = "rnnoize"  # type: ignore[assignment]
    with pytest.raises(ValueError, match="backend must be one of .*, not 'rnnoize'"):
        create_noise_reducer(config)
