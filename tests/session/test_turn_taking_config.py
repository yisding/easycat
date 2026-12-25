"""``TurnTakingConfig`` refuses values that would end every turn, or none."""

from __future__ import annotations

import math

import pytest

from easycat.session.turn_manager import TurnMode, TurnTakingConfig
from easycat.vad.factory import VADConfig


@pytest.mark.parametrize(
    "field",
    [
        "end_of_turn_silence_ms",
        "punctuated_end_of_turn_silence_ms",
        "stt_segment_silence_ms",
        "pre_roll_ms",
        "max_turn_audio_ms",
    ],
)
@pytest.mark.parametrize("value", [-1, math.nan, math.inf, -math.inf, True])
def test_a_time_is_a_finite_number_that_is_not_negative(field: str, value: float) -> None:
    with pytest.raises(ValueError, match=field):
        TurnTakingConfig(**{field: value})


@pytest.mark.parametrize("field", ["max_pre_roll_chunks", "max_turn_audio_chunks"])
@pytest.mark.parametrize("value", [0, -1, True, 1.5])
def test_a_limit_of_chunks_is_a_positive_integer(field: str, value: object) -> None:
    with pytest.raises(ValueError, match=field):
        TurnTakingConfig(**{field: value})


@pytest.mark.parametrize("value", [-0.1, 1.1, math.nan, math.inf, True, "0.5"])
def test_the_endpoint_threshold_is_a_probability(value: object) -> None:
    for allowed in (0.0, 1.0):
        assert TurnTakingConfig(endpoint_threshold=allowed).endpoint_threshold == allowed

    with pytest.raises(ValueError, match="endpoint_threshold"):
        TurnTakingConfig(endpoint_threshold=value)  # type: ignore[arg-type]


def test_the_mode_may_be_a_string() -> None:
    assert TurnTakingConfig(mode="push_to_talk").mode is TurnMode.PUSH_TO_TALK  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="Invalid mode"):
        TurnTakingConfig(mode="push-to-talk")  # type: ignore[arg-type]


def test_by_default_the_caller_can_go_on_after_a_pause() -> None:
    """The VAD must notice that the caller goes on before the turn is over."""
    vad, turns = VADConfig(), TurnTakingConfig()

    assert vad.min_silence_duration_ms == 50
    assert vad.min_speech_duration_ms == 250
    assert turns.end_of_turn_silence_ms == 500
    assert turns.punctuated_end_of_turn_silence_ms == 200
    assert turns.end_of_turn_silence_ms >= vad.min_speech_duration_ms + 100
