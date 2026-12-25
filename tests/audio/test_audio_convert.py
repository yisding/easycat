"""Conversion of complete buffers and chunks: resampling and the mono downmix."""

import struct

import pytest

from easycat.audio.convert import (
    AudioFrameAligner,
    resample,
    resample_chunk,
    to_mono,
    to_mono_chunk,
)
from easycat.audio.format import (
    PCM16_MONO_8K,
    PCM16_MONO_16K,
    AudioChunk,
    AudioFormat,
)
from tests.audio._signals import alias_attenuation_db, tone_10khz

# ── Resampling tests ──────────────────────────────────────────────


def test_resample_clips_the_overshoot_of_a_full_scale_step():
    """An overshoot past the int16 range would wrap around to the other sign."""
    step = struct.pack("<400h", *([32767] * 200 + [-32768] * 200))
    result = resample(step, 16000, 48000)
    samples = struct.unpack(f"<{len(result) // 2}h", result)
    assert max(samples) == 32767
    assert min(samples) == -32768
    assert min(samples[:590]) > 0
    assert max(samples[610:]) < 0


def test_resample_chunk_same_rate_returns_same():
    chunk = AudioChunk(data=b"\x00\x00\x00\x00", format=PCM16_MONO_16K)
    result = resample_chunk(chunk, 16000)
    assert result is chunk


def test_resample_chunk_keeps_stereo_channels_apart():
    stereo = AudioFormat(sample_rate=8000, channels=2, sample_width=2)
    left = [(index * 97) % 9_000 for index in range(400)]
    right = [-(index * 31) % 5_000 for index in range(400)]
    interleaved = [sample for frame in zip(left, right, strict=True) for sample in frame]
    # The last left sample has no right one, so it is dropped.
    data = struct.pack("<801h", *interleaved, 999)

    result = resample_chunk(AudioChunk(data=data, format=stereo), 16_000)

    samples = struct.unpack("<1600h", result.data)
    for channel, source in enumerate((left, right)):
        alone = resample(struct.pack("<400h", *source), 8000, 16_000)
        assert samples[channel::2] == struct.unpack("<800h", alone)
    assert result.format == AudioFormat(sample_rate=16_000, channels=2, sample_width=2)


def test_resample_chunk_preserves_timestamp_and_routing_metadata():
    turn_ref = object()
    chunk = AudioChunk(data=struct.pack("<2h", 100, 200), format=PCM16_MONO_8K, timestamp=1.5)
    chunk._easycat_replay_chunk = True
    chunk._easycat_session_id = "session"
    chunk._easycat_turn_id = "turn"
    chunk._easycat_turn_ref = turn_ref
    chunk._easycat_capture_allowed = False

    result = resample_chunk(chunk, 16_000)

    assert result.timestamp == 1.5
    assert result._easycat_replay_chunk is True
    assert result._easycat_session_id == "session"
    assert result._easycat_turn_id == "turn"
    assert result._easycat_turn_ref is turn_ref
    assert result._easycat_capture_allowed is False


@pytest.mark.parametrize(
    "fmt",
    [
        AudioFormat(sample_rate=8000, channels=1, sample_width=1, encoding="pcm"),
        AudioFormat(sample_rate=8000, channels=1, sample_width=2, encoding="mulaw"),
    ],
)
def test_resample_chunk_rejects_non_pcm16_formats(fmt):
    with pytest.raises(ValueError, match="PCM16"):
        resample_chunk(AudioChunk(data=b"\x00\x00", format=fmt), 16_000)


@pytest.mark.parametrize("rate", [0, -8000, True, 16000.0, "8000"])
def test_resample_rejects_impossible_rates(rate):
    with pytest.raises(ValueError, match="from_rate must be a positive integer"):
        resample(b"\x00\x00", rate, 16_000)
    with pytest.raises(ValueError, match="to_rate must be a positive integer"):
        resample(b"\x00\x00", 16_000, rate)


# ── All rates ─────────────────────────────────────────────────────


RATE_PAIRS = [
    (8000, 24000),
    (8000, 48000),
    (16000, 24000),
    (16000, 48000),
    (24000, 8000),
    (24000, 16000),
    (24000, 48000),
    (48000, 8000),
    (48000, 16000),
    (48000, 24000),
    (24000, 44100),
    (44100, 16000),
    (44100, 48000),
    (48000, 44100),
    (24000, 22050),
    (48000, 22050),
]


@pytest.mark.parametrize("from_rate,to_rate", RATE_PAIRS)
def test_resample_rate_pairs_sample_count(from_rate: int, to_rate: int):
    """Verify output sample count is correct for all supported rate pairs."""
    n_input = 480  # enough for any rate
    data = struct.pack(f"<{n_input}h", *([500] * n_input))
    result = resample(data, from_rate, to_rate)
    n_output = len(result) // 2
    expected = int(n_input * to_rate / from_rate)
    assert n_output == expected


@pytest.mark.parametrize("from_rate,to_rate", RATE_PAIRS)
def test_resample_rate_pairs_dc_preservation(from_rate: int, to_rate: int):
    """DC signal should be preserved across all rate pairs in the
    steady-state body.  Boundary samples ring (FIR edge artifact)
    and are excluded by trimming 15% from each end."""
    value = 2000
    n_input = 2048
    data = struct.pack(f"<{n_input}h", *([value] * n_input))
    result = resample(data, from_rate, to_rate)
    samples = struct.unpack(f"<{len(result) // 2}h", result)
    trim = (len(samples) * 15) // 100
    body = samples[trim : len(samples) - trim]
    for s in body:
        assert abs(s - value) <= 1


def _dc_body(samples: tuple[int, ...]) -> tuple[int, ...]:
    trim = (len(samples) * 15) // 100
    return samples[trim : len(samples) - trim]


@pytest.mark.parametrize("value", [1000, -1000, 12345, -12345, 32767, -32768])
@pytest.mark.parametrize("from_rate,to_rate", [(16000, 48000), (48000, 16000), (24000, 16000)])
def test_resample_rounds_to_the_nearest_sample(value: int, from_rate: int, to_rate: int):
    """Without rounding, an output of 999.9999 becomes 999, and loud audio gets quieter."""
    n_input = 1600
    data = struct.pack(f"<{n_input}h", *([value] * n_input))
    result = resample(data, from_rate, to_rate)
    body = _dc_body(struct.unpack(f"<{len(result) // 2}h", result))
    assert body
    assert set(body) == {value}


# ── Odd-length chunk handling (split 16-bit sample) ───────────────


def test_resample_odd_length_does_not_crash():
    """An odd byte count (a sample split across a streaming chunk) must not
    raise struct.error; the trailing byte is dropped instead."""
    result = resample(b"\x01\x02\x03", 16000, 24000)
    assert isinstance(result, bytes)


def test_resample_single_byte_returns_empty():
    """A lone byte carries no complete sample and resamples to nothing."""
    assert resample(b"\x01", 16000, 24000) == b""


def test_downsampling_suppresses_aliases():
    """Every install must use the native anti-aliased path by default."""
    tone = tone_10khz(48_000)
    assert alias_attenuation_db(resample(tone, 48_000, 16_000), 16_000) < -60


# ── Mono downmix tests ────────────────────────────────────────────


def test_to_mono_stereo():
    # An average of .5 goes to the even neighbour, and an incomplete frame is dropped.
    data = struct.pack("<9h", 100, 300, 1, 2, 3, 4, -32768, -32768, 7)
    assert struct.unpack("<4h", to_mono(data, channels=2)) == (200, 2, 4, -32768)


@pytest.mark.parametrize("channels", [0, -1, True, 2.0, "2"])
def test_to_mono_rejects_impossible_channel_counts(channels):
    with pytest.raises(ValueError, match="channels must be a positive integer"):
        to_mono(b"\x00\x00", channels=channels)


def test_to_mono_chunk_returns_mono_format():
    stereo_fmt = AudioFormat(sample_rate=16000, channels=2, sample_width=2)
    data = struct.pack("<4h", 100, 200, 300, 400)
    chunk = AudioChunk(data=data, format=stereo_fmt)
    result = to_mono_chunk(chunk)
    assert result.format.channels == 1
    assert result.format.sample_rate == 16000


def test_to_mono_chunk_already_mono():
    chunk = AudioChunk(data=b"\x00\x00", format=PCM16_MONO_16K)
    result = to_mono_chunk(chunk)
    assert result is chunk


def test_audio_frame_aligner_preserves_split_stereo_frames():
    fmt = AudioFormat(sample_rate=16_000, channels=2, sample_width=2)
    data = struct.pack("<6h", 100, 300, 1_000, 2_000, 3_000, 4_000)
    aligner = AudioFrameAligner()

    first = aligner.align(AudioChunk(data=data[:6], format=fmt))
    second = aligner.align(AudioChunk(data=data[6:], format=fmt))

    assert to_mono_chunk(first).data == struct.pack("<h", 200)
    assert to_mono_chunk(second).data == struct.pack("<2h", 1_500, 3_500)


def test_audio_frame_aligner_discards_partial_frame_on_format_change():
    stereo = AudioFormat(sample_rate=16_000, channels=2, sample_width=2)
    mono = PCM16_MONO_16K
    aligner = AudioFrameAligner()

    assert aligner.align(AudioChunk(data=b"\x00\x00", format=stereo)).data == b""
    assert aligner.align(AudioChunk(data=b"\x01\x00", format=mono)).data == b"\x01\x00"
