"""A caller must not be reported as silent because the checks stopped reading too early.

A recording holds one artifact for each different chunk that speech recognition received, often
20 ms of audio. The audio checks read only the first ``_MAX_ARTIFACTS_PER_SIDE`` different ones
of the caller. A turn of which only quiet chunks were read is then reported as "nearly silent
for the whole turn", although the caller spoke in the chunks that were not read.
"""

from __future__ import annotations

from hashlib import sha256
from typing import Any

import numpy as np
import pytest

from easycat.bundles.audio_health import _MAX_ARTIFACTS_PER_SIDE
from easycat.bundles.issues import build_issues

_FRAME_SAMPLES = 320  # 20 ms at 16 kHz
_LEAD_IN_FRAMES = 10  # 200 ms of the pre-roll are from before the first word
_SPEECH_FRAMES = 100


class _Caller:
    """Records turns of a caller. As in a session, equal frames share one artifact."""

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []
        self.artifacts: dict[str, bytes] = {}
        self._noise = np.random.default_rng(0)

    def frames(self, turn_id: str, count: int, *, level: float) -> None:
        for _ in range(count):
            sequence = len(self.records) + 1
            samples = self._noise.normal(0, level, _FRAME_SAMPLES).clip(-30_000, 30_000)
            pcm = samples.astype("<i2").tobytes()
            ref = sha256(pcm).hexdigest()
            self.artifacts[ref] = pcm
            self.records.append(
                {
                    "sequence": sequence,
                    "name": "stage_start",
                    "turn_id": turn_id,
                    "input_ref": ref,
                    "timing": {"wall_ns": sequence * 20_000_000},
                    "data": {"stage": "stt", "sample_width": 2, "encoding": "pcm"},
                }
            )

    def digital_silence(self, turn_id: str, count: int) -> None:
        self.frames(turn_id, count, level=0)

    def quiet(self, turn_id: str, count: int) -> None:
        self.frames(turn_id, count, level=20)

    def speech(self, turn_id: str, count: int) -> None:
        self.frames(turn_id, count, level=4_000)

    def silent_turns(self) -> list[str]:
        report = build_issues(self.records, artifact_resolver=self.artifacts.get)
        return [i["turn_id"] for i in report["issues"] if i["code"] == "near_silent_capture"]


_reported_by_mistake = pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="a turn that is only partly read counts as silent for the whole turn",
)


@_reported_by_mistake
@pytest.mark.parametrize("frames_read", [1, _LEAD_IN_FRAMES])
def test_a_caller_who_speaks_after_the_limit_is_not_silent(frames_read: int) -> None:
    caller = _Caller()
    caller.speech("first", _MAX_ARTIFACTS_PER_SIDE - frames_read)
    caller.quiet("second", _LEAD_IN_FRAMES)
    caller.speech("second", _SPEECH_FRAMES)

    assert caller.silent_turns() == []


@_reported_by_mistake
def test_a_shared_silent_frame_does_not_make_later_turns_silent() -> None:
    """A frame of zeros was read in the first turn, so it still counts after the limit."""
    caller = _Caller()
    for turn in range(2 * _MAX_ARTIFACTS_PER_SIDE // _SPEECH_FRAMES):
        caller.digital_silence(f"turn{turn}", _LEAD_IN_FRAMES)
        caller.speech(f"turn{turn}", _SPEECH_FRAMES)

    assert caller.silent_turns() == []


@pytest.mark.parametrize("frames_read", [0, _LEAD_IN_FRAMES + 1])
def test_the_same_turn_is_not_silent_when_the_limit_falls_elsewhere(frames_read: int) -> None:
    """The limit comes before the turn, or after its first word."""
    caller = _Caller()
    caller.speech("first", _MAX_ARTIFACTS_PER_SIDE - frames_read)
    caller.quiet("second", _LEAD_IN_FRAMES)
    caller.speech("second", _SPEECH_FRAMES)

    assert caller.silent_turns() == []


def test_a_silent_turn_within_the_limit_is_still_reported() -> None:
    caller = _Caller()
    caller.quiet("muted", _LEAD_IN_FRAMES + _SPEECH_FRAMES)
    caller.speech("audible", _MAX_ARTIFACTS_PER_SIDE)

    assert caller.silent_turns() == ["muted"]
