"""The TEN backend, with a stand-in for the ``ten_vad`` package."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import numpy as np
import pytest

from easycat.events import VADStartSpeaking
from easycat.vad import TenVAD
from tests.vad._helpers import assert_extra_hint, events_of, make_chunk


class _FakeTenVad:
    def __init__(self, hop_size: int, threshold: float) -> None:
        self.hop_size = hop_size
        self.calls = 0

    def process(self, frame: np.ndarray) -> tuple[float, int]:
        # The package checks the type and the size, and wants an array that it may change.
        assert frame.dtype == np.int16
        assert frame.shape == (self.hop_size,)
        assert frame.flags.writeable
        self.calls += 1
        return 0.9, 1


def test_ten_without_its_package_says_what_to_install(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "ten_vad", None)

    with pytest.raises(RuntimeError, match="TEN VAD") as exc_info:
        TenVAD()

    assert_extra_hint(str(exc_info.value), "ten-vad")


async def test_ten_reports_speech(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "ten_vad", SimpleNamespace(TenVad=_FakeTenVad))
    vad = TenVAD()
    vad.configure(min_speech_duration_ms=0, sensitivity=0.5)

    assert await events_of(vad, make_chunk(1000, n_samples=512)) == [VADStartSpeaking]
    assert vad._model.calls == 2
