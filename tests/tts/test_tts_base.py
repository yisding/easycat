"""What all text-to-speech providers share, above all the change to the output format."""

from __future__ import annotations

import struct
from collections.abc import Iterable

import pytest

from easycat.audio.format import PCM16_MONO_8K, PCM16_MONO_16K, PCM16_MONO_24K, AudioFormat
from easycat.events import TTSEvent, TTSEventType
from easycat.tts.base import TTSBase
from easycat.tts.input import TTSInput

_STEREO_24K = AudioFormat(sample_rate=24_000, channels=2, sample_width=2)
_STEREO_8K = AudioFormat(sample_rate=8_000, channels=2, sample_width=2)
_MULAW = AudioFormat(sample_rate=24_000, channels=1, sample_width=1, encoding="mulaw")


def _pcm(*samples: int) -> bytes:
    return struct.pack(f"<{len(samples)}h", *samples)


def _data(event: TTSEvent | None) -> bytes:
    assert event is not None and event.audio is not None
    assert event.type == TTSEventType.AUDIO
    return event.audio.data


def _join(events: Iterable[TTSEvent | None]) -> bytes:
    return b"".join(_data(event) for event in events if event is not None)


def _speaking(output_format: AudioFormat = PCM16_MONO_24K) -> TTSBase:
    base = TTSBase(output_format=output_format)
    base._start_synthesis()
    return base


# ── Whether it speaks ────────────────────────────────────────────


def test_it_is_active_from_the_start_of_an_utterance_to_its_end() -> None:
    base = TTSBase()
    assert not base.is_active

    base._start_synthesis()
    assert base.is_active

    base._end_synthesis()
    assert not base.is_active


async def test_stop_ends_the_utterance() -> None:
    base = _speaking()
    await base.stop()
    assert not base.is_active
    assert not base.is_cancelled


async def test_cancel_lasts_until_the_next_utterance() -> None:
    base = _speaking()
    await base.cancel()
    assert not base.is_active
    assert base.is_cancelled

    base._start_synthesis()
    assert not base.is_cancelled


def test_a_provider_must_write_synthesize_and_takes_plain_text() -> None:
    base = TTSBase()
    assert base.input_policy.accepted_formats == ("plain",)
    with pytest.raises(NotImplementedError):
        base.synthesize(TTSInput("hello"))


def test_word_times_are_passed_on_as_they_are() -> None:
    markers = [{"word": "hello", "start": 0.0, "end": 0.5}]
    event = TTSBase()._make_markers_event(markers)
    assert (event.type, event.markers) == (TTSEventType.MARKERS, markers)


# ── Formats ──────────────────────────────────────────────────────


@pytest.mark.parametrize("bad", [AudioFormat(24_000, 1, 1), _MULAW], ids=["8 bit", "mu-law"])
def test_only_pcm16_goes_in_and_out(bad: AudioFormat) -> None:
    with pytest.raises(ValueError, match="output_format must be PCM16"):
        TTSBase(output_format=bad)
    with pytest.raises(ValueError, match="source_format must be PCM16"):
        TTSBase()._make_audio_event(b"\x00", bad)


@pytest.mark.parametrize(
    ("output", "source", "data", "expected"),
    [
        (PCM16_MONO_24K, None, _pcm(1000, -1000), _pcm(1000, -1000)),
        (_STEREO_24K, _STEREO_24K, _pcm(1000, -1000), _pcm(1000, -1000)),
        (_STEREO_24K, PCM16_MONO_24K, _pcm(100, -200), _pcm(100, 100, -200, -200)),
        (PCM16_MONO_24K, _STEREO_24K, _pcm(100, 200, 300, 400), _pcm(150, 350)),
    ],
    ids=["same format", "stereo stays stereo", "mono to stereo", "stereo to mono"],
)
def test_channels(
    output: AudioFormat, source: AudioFormat | None, data: bytes, expected: bytes
) -> None:
    event = _speaking(output)._make_audio_event(data, source)

    assert _data(event) == expected
    assert event.audio.format == output


@pytest.mark.parametrize(
    ("output", "source", "samples_in", "samples_out"),
    [
        (PCM16_MONO_24K, PCM16_MONO_16K, 1600, 2400),
        (PCM16_MONO_8K, PCM16_MONO_24K, 2400, 800),
        (_STEREO_8K, PCM16_MONO_24K, 2400, 800),
    ],
    ids=["up", "down", "down and to stereo"],
)
def test_another_sample_rate_keeps_the_length(
    output: AudioFormat, source: AudioFormat, samples_in: int, samples_out: int
) -> None:
    """The resampler holds the last samples back until the end of the utterance."""
    base = _speaking(output)
    first = base._make_audio_event(_pcm(*[1000] * samples_in), source)
    last = base._finish_audio_event()

    assert first is not None and last is not None
    assert first.audio.format == last.audio.format == output
    audio = _join([first, last])
    assert len(audio) == samples_out * output.frame_size
    if output.channels == 2:
        samples = struct.unpack(f"<{len(audio) // 2}h", audio)
        assert samples[::2] == samples[1::2]


def test_the_end_of_an_utterance_drops_what_the_resampler_holds() -> None:
    base = _speaking(PCM16_MONO_8K)
    base._make_audio_event(_pcm(*[1000] * 2400), PCM16_MONO_24K)

    base._end_synthesis()

    assert base._finish_audio_event() is None


# ── Half a sample ────────────────────────────────────────────────


@pytest.mark.parametrize("source", [None, PCM16_MONO_24K])
def test_half_a_sample_waits_for_its_other_half(source: AudioFormat | None) -> None:
    base = _speaking()

    assert _data(base._make_audio_event(b"\xaa\xbb\xcc", source)) == b"\xaa\xbb"
    assert _data(base._make_audio_event(b"\xdd", source)) == b"\xcc\xdd"


def test_half_a_sample_also_waits_when_the_rate_changes() -> None:
    samples = _pcm(*range(0, 1600, 2))
    whole, split = _speaking(), _speaking()

    expected = [whole._make_audio_event(samples, PCM16_MONO_16K), whole._finish_audio_event()]
    actual = [
        split._make_audio_event(samples[:401], PCM16_MONO_16K),
        split._make_audio_event(samples[401:], PCM16_MONO_16K),
        split._finish_audio_event(),
    ]

    assert _join(actual) == _join(expected)


def test_half_a_frame_is_dropped_when_the_format_changes() -> None:
    """Audio in one format cannot complete a frame of another."""
    base = _speaking()

    assert base._make_audio_event(_pcm(100), _STEREO_24K) is None
    assert _data(base._make_audio_event(_pcm(200), PCM16_MONO_24K)) == _pcm(200)


@pytest.mark.parametrize("end_first", [True, False], ids=["after the end", "without an end"])
def test_half_a_sample_does_not_reach_the_next_utterance(end_first: bool) -> None:
    base = _speaking()
    base._make_audio_event(b"\x01\x02\x03")

    if end_first:
        base._end_synthesis()
    base._start_synthesis()

    assert _data(base._make_audio_event(_pcm(200))) == _pcm(200)


def test_two_streams_at_the_same_time_do_not_mix() -> None:
    base = TTSBase(output_format=PCM16_MONO_16K)
    one, two = _pcm(*[100] * 2400), _pcm(*[-200] * 2400)
    cut = 2401  # In the middle of a sample.

    def render(*parts: bytes) -> bytes:
        state = base._new_audio_conversion_state()
        events = [base._make_audio_event(part, PCM16_MONO_24K, state=state) for part in parts]
        return _join([*events, base._finish_audio_event(state=state)])

    first, second = base._new_audio_conversion_state(), base._new_audio_conversion_state()
    start = base._make_audio_event(one[:cut], PCM16_MONO_24K, state=first)
    between = [
        base._make_audio_event(two, PCM16_MONO_24K, state=second),
        base._finish_audio_event(state=second),
    ]
    rest = base._make_audio_event(one[cut:], PCM16_MONO_24K, state=first)

    assert _join([start, rest, base._finish_audio_event(state=first)]) == render(one)
    assert _join(between) == render(two)
