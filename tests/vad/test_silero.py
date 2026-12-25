"""The Silero backend, with a stand-in for its ONNX model."""

from __future__ import annotations

import os
import select
import sys
from types import SimpleNamespace

import numpy as np
import pytest

from easycat.audio.format import PCM16_MONO_8K, PCM16_MONO_16K, AudioChunk, AudioFormat
from easycat.events import VADStartSpeaking
from easycat.vad import SileroVAD, silero
from tests.vad._helpers import assert_extra_hint, events_of, make_chunk

_STUDIO = AudioFormat(sample_rate=48_000, channels=1, sample_width=2)


class _FakeModel:
    """Takes every loud frame for speech, and keeps the frames with their rates."""

    def __init__(self) -> None:
        self.frames: list[tuple[int, np.ndarray]] = []
        self.resets = 0
        self.closed = False

    def predict(self, samples: np.ndarray, sample_rate: int) -> float:
        assert samples.dtype == np.float32
        assert len(samples) == silero._FRAME_SAMPLES[sample_rate]
        self.frames.append((sample_rate, samples))
        return float(samples.any())

    def reset_states(self) -> None:
        self.resets += 1

    def close(self) -> None:
        self.closed = True

    @property
    def rates(self) -> list[int]:
        return [rate for rate, _samples in self.frames]


@pytest.fixture
def vad(monkeypatch: pytest.MonkeyPatch) -> SileroVAD:
    monkeypatch.setattr(
        SileroVAD, "_load_model", lambda self: setattr(self, "_model", _FakeModel())
    )
    return SileroVAD()


def _chunk(value: int, n_samples: int, fmt: AudioFormat) -> AudioChunk:
    return AudioChunk(data=make_chunk(value, n_samples).data, format=fmt)


# ── The model ────────────────────────────────────────────────────────


class _FakeOnnxRuntime:
    """The parts of ``onnxruntime`` that the model uses. Its result counts up."""

    SessionOptions = SimpleNamespace

    def __init__(self) -> None:
        self.sessions: list[object] = []
        self.inputs: list[dict[str, np.ndarray]] = []

    def InferenceSession(self, *_args: object, **_kwargs: object) -> object:
        self.sessions.append(SimpleNamespace(run=self._run))
        return self.sessions[-1]

    def _run(self, _names: None, inputs: dict[str, np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
        self.inputs.append(inputs)
        return np.array([[0.25]], dtype=np.float32), inputs["state"] + 1


@pytest.fixture
def runtime(monkeypatch: pytest.MonkeyPatch) -> _FakeOnnxRuntime:
    runtime = _FakeOnnxRuntime()
    monkeypatch.setattr(silero, "require_module", lambda *_args, **_kwargs: runtime)
    monkeypatch.setattr(silero, "_ONNX_SESSION_CACHE", {})
    return runtime


def test_models_share_the_onnx_session_until_the_last_one_closes(
    runtime: _FakeOnnxRuntime,
) -> None:
    first = silero._SileroOnnxModel("model.onnx")
    second = silero._SileroOnnxModel("model.onnx")

    assert len(runtime.sessions) == 1
    first.close()
    first.close()
    assert second._session is runtime.sessions[0]
    assert len(silero._ONNX_SESSION_CACHE) == 1
    second.close()
    assert silero._ONNX_SESSION_CACHE == {}


def test_a_model_that_cannot_be_built_releases_the_session(
    runtime: _FakeOnnxRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(_self: object) -> None:
        raise RuntimeError("state allocation failed")

    monkeypatch.setattr(silero._SileroOnnxModel, "reset_states", fail)

    with pytest.raises(RuntimeError, match="state allocation failed"):
        silero._SileroOnnxModel("model.onnx")

    assert silero._ONNX_SESSION_CACHE == {}


def test_a_frame_goes_in_with_the_end_of_the_frame_before(runtime: _FakeOnnxRuntime) -> None:
    model = silero._SileroOnnxModel("model.onnx")
    first = np.arange(512, dtype=np.float32)

    assert model.predict(first, 16_000) == 0.25
    model.predict(first, 16_000)
    # The other rate has another context, so nothing carries over.
    model.predict(np.ones(256, dtype=np.float32), 8_000)

    contexts = [inputs["input"][0, :-512] for inputs in runtime.inputs[:2]]
    assert not contexts[0].any()
    assert contexts[1].tolist() == first[-64:].tolist()
    assert runtime.inputs[2]["input"].shape == (1, 32 + 256)
    assert not runtime.inputs[2]["input"][0, :32].any()
    assert [float(inputs["state"].max()) for inputs in runtime.inputs] == [0.0, 1.0, 0.0]


@pytest.mark.serial
@pytest.mark.timeout(0)
@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires os.fork")
def test_silero_cache_lock_is_reset_after_fork() -> None:
    read_fd, write_fd = os.pipe()
    silero._ONNX_SESSION_CACHE_LOCK.acquire()
    pid = os.fork()
    if pid == 0:
        os.close(read_fd)
        try:
            with silero._ONNX_SESSION_CACHE_LOCK:
                os.write(write_fd, b"ok")
        finally:
            os._exit(0)

    os.close(write_fd)
    silero._ONNX_SESSION_CACHE_LOCK.release()
    try:
        ready, _, _ = select.select([read_fd], [], [], 2.0)
        assert ready and os.read(read_fd, 2) == b"ok"
    finally:
        os.close(read_fd)
        waited_pid, _ = os.waitpid(pid, os.WNOHANG)
        if waited_pid == 0:
            os.kill(pid, 9)
            os.waitpid(pid, 0)


def test_silero_without_onnxruntime_says_what_to_install(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "onnxruntime", None)

    with pytest.raises(RuntimeError, match="Silero") as exc_info:
        SileroVAD()

    assert_extra_hint(str(exc_info.value), "silero-vad")


async def test_the_bundled_model_runs() -> None:
    """The other tests replace the model, so only this one sees what it accepts."""
    pytest.importorskip("onnxruntime")
    vad = SileroVAD()

    await vad.warmup()

    for fmt in (PCM16_MONO_16K, PCM16_MONO_8K, _STUDIO):
        assert await events_of(vad, _chunk(0, fmt.sample_rate, fmt)) == []


# ── The provider ─────────────────────────────────────────────────────


async def test_silero_reports_speech(vad: SileroVAD) -> None:
    vad.configure(min_speech_duration_ms=0)

    assert await events_of(vad, make_chunk(1000)) == [VADStartSpeaking]
    assert vad._model.rates == [16_000]


async def test_warmup_runs_one_silent_frame_and_forgets_it(vad: SileroVAD) -> None:
    await vad.warmup()

    [(rate, samples)] = vad._model.frames
    assert rate == 16_000
    assert not samples.any()
    assert vad._model.resets == 1


async def test_a_failed_warmup_does_not_stop_the_session(vad: SileroVAD) -> None:
    def fail(*_args: object) -> float:
        raise RuntimeError("boom")

    vad._model.predict = fail

    await vad.warmup()


async def test_the_model_forgets_the_stream_with_the_vad(vad: SileroVAD) -> None:
    model = vad._model
    vad.reset()
    assert model.resets == 1

    vad.close()
    assert model.closed


async def test_audio_at_the_old_rate_is_not_mixed_into_a_frame_at_the_new_one(
    vad: SileroVAD,
) -> None:
    # One frame of 256 samples, and 100 that are left over.
    await events_of(vad, _chunk(1000, 356, PCM16_MONO_8K), _chunk(2000, 512, PCM16_MONO_16K))

    assert vad._model.rates == [8_000, 16_000]
    _rate, samples = vad._model.frames[1]
    assert set(samples.tolist()) == {2000 / 32768}


@pytest.mark.parametrize(
    ("native_format", "expected"),
    [
        # 3,200 resampled samples fill six 16 kHz frames, and the rest is dropped.
        (PCM16_MONO_8K, [16_000] * 6 + [8_000] * 2),
        # At the same model rate the rest joins the native samples.
        (PCM16_MONO_16K, [16_000] * 7),
    ],
)
async def test_silero_hears_the_resampler_tail_before_a_native_rate_chunk(
    vad: SileroVAD, native_format: AudioFormat, expected: list[int]
) -> None:
    """The resampler still holds audio when the input switches to a native rate."""
    await events_of(vad, _chunk(1, 9_600, _STUDIO))
    assert vad._audio_resampler.pending_output_bytes > 0

    await events_of(vad, _chunk(1, 512, native_format))

    assert vad._model.rates == expected
