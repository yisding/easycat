"""The FunASR backend, with a stand-in for its runtime."""

from __future__ import annotations

import logging
import sys

import numpy as np
import pytest

from easycat.events import VADStartSpeaking, VADStopSpeaking
from easycat.vad import FunASROnnxVAD, _funasr_runtime
from easycat.vad._funasr_runtime.e2e_vad import E2EVadModel
from easycat.vad.funasr import FUNASR_DEFAULT_MODEL
from tests.vad._helpers import assert_extra_hint, events_of, make_chunk

_FRAME = make_chunk(1000, n_samples=800)


class _FakeRuntime:
    """Reports the segments of ``script``, one entry per call, and then nothing."""

    built: list[dict[str, object]]
    script: list[list[list[int]]]

    def __init__(self, **kwargs: object) -> None:
        self.built.append(kwargs)
        self.max_end_sil = kwargs["max_end_sil"]
        self.calls = 0
        self.resets = 0

    def __call__(self, waveform: np.ndarray) -> list[list[int]]:
        assert waveform.dtype == np.float32
        assert abs(waveform).max() <= 1
        self.calls += 1
        return self.script[self.calls - 1] if self.calls <= len(self.script) else []

    def reset(self) -> None:
        self.resets += 1


@pytest.fixture
def runtime(monkeypatch: pytest.MonkeyPatch) -> type[_FakeRuntime]:
    class _Runtime(_FakeRuntime):
        built = []
        script = []

    monkeypatch.setattr(_funasr_runtime, "FunASROnlineRuntime", _Runtime)
    return _Runtime


# ── The runtime ──────────────────────────────────────────────────────


def test_a_strange_state_of_the_model_goes_to_the_log_and_not_to_stdout(
    caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    model = E2EVadModel({})
    model.confirmed_start_frame = 12

    with caplog.at_level(logging.WARNING):
        model.OnVoiceStart(13, fake_result=True)

    assert capsys.readouterr() == ("", "")
    assert "FunASR VAD start frame was not reset: confirmed_start_frame=12" in caplog.text


def test_funasr_without_its_packages_says_what_to_install(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "kaldi_native_fbank", None)

    with pytest.raises(RuntimeError, match="FunASR") as exc_info:
        FunASROnnxVAD()

    assert_extra_hint(str(exc_info.value), "funasr-vad")


async def test_the_bundled_model_runs() -> None:
    """The other tests replace the model, so only this one sees what it accepts."""
    pytest.importorskip("kaldi_native_fbank")
    pytest.importorskip("onnxruntime")
    vad = FunASROnnxVAD()

    assert await events_of(vad, make_chunk(0, n_samples=16_000)) == []
    vad.reset()
    assert await events_of(vad, make_chunk(0, n_samples=16_000)) == []


# ── The provider ─────────────────────────────────────────────────────


def test_the_runtime_gets_the_settings(runtime: type[_FakeRuntime]) -> None:
    FunASROnnxVAD(device_id=0, quantize=True, intra_op_num_threads=2)

    assert runtime.built == [
        {
            "model_dir": FUNASR_DEFAULT_MODEL,
            "device_id": 0,
            "quantize": True,
            "intra_op_num_threads": 2,
            "max_end_sil": 50,
        }
    ]


async def test_the_segments_of_the_model_become_events(runtime: type[_FakeRuntime]) -> None:
    runtime.script = [[[0, -1]], [[-1, 240]]]
    vad = FunASROnnxVAD()
    vad.configure(min_speech_duration_ms=0)

    assert await events_of(vad, _FRAME) == [VADStartSpeaking]
    assert await events_of(vad, _FRAME) == [VADStopSpeaking]


async def test_a_segment_inside_one_frame_starts_and_stops(runtime: type[_FakeRuntime]) -> None:
    runtime.script = [[[0, 240]]]
    vad = FunASROnnxVAD()
    vad.configure(min_speech_duration_ms=0)

    assert await events_of(vad, _FRAME) == [VADStartSpeaking, VADStopSpeaking]


@pytest.mark.parametrize("lead_frames", [0, 1, 7])
async def test_speech_starts_after_the_minimum_length(
    runtime: type[_FakeRuntime], lead_frames: int
) -> None:
    runtime.script = [[]] * lead_frames + [[[lead_frames * 50, -1]]]
    vad = FunASROnnxVAD()

    # 250 ms after the end of the first frame with speech.
    assert await events_of(vad, *[_FRAME] * (lead_frames + 5)) == []
    assert await events_of(vad, _FRAME) == [VADStartSpeaking]


@pytest.mark.parametrize("configured_ms", [None, 0, 400])
async def test_only_the_model_waits_for_silence(
    runtime: type[_FakeRuntime], configured_ms: int | None
) -> None:
    """It waits before it ends a segment, so a second wait would make every turn longer."""
    runtime.script = [[[0, -1]], [], [[-1, 450]]]
    vad = FunASROnnxVAD()
    if configured_ms is None:
        vad._min_speech_duration_ms = 0
    else:
        vad.configure(min_speech_duration_ms=0, min_silence_duration_ms=configured_ms)

    assert vad._model.max_end_sil == (50 if configured_ms is None else configured_ms)
    assert await events_of(vad, _FRAME, _FRAME) == [VADStartSpeaking]
    assert await events_of(vad, _FRAME) == [VADStopSpeaking]


async def test_a_reloaded_model_waits_as_long_as_before(runtime: type[_FakeRuntime]) -> None:
    vad = FunASROnnxVAD()
    vad.configure(min_silence_duration_ms=400)
    vad.close()
    vad.reset()

    await events_of(vad, _FRAME)

    assert [kwargs["max_end_sil"] for kwargs in runtime.built] == [50, 400]


async def test_a_failure_of_the_model_is_not_taken_for_silence(
    runtime: type[_FakeRuntime], monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(_self: object, _waveform: np.ndarray) -> list[list[int]]:
        raise RuntimeError("ORT shape mismatch")

    monkeypatch.setattr(runtime, "__call__", fail)

    with pytest.raises(RuntimeError, match="FunASR ONNX VAD inference failed"):
        await events_of(FunASROnnxVAD(), _FRAME)


async def test_reset_forgets_an_open_segment(runtime: type[_FakeRuntime]) -> None:
    runtime.script = [[[0, -1]]]
    vad = FunASROnnxVAD()
    vad.configure(min_speech_duration_ms=100)
    await events_of(vad, _FRAME)

    vad.reset()

    assert vad._model.resets == 1
    assert await events_of(vad, *[_FRAME] * 5) == []
