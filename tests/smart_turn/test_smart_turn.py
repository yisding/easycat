"""``SmartTurnONNX``, with a stand-in for ONNX Runtime."""

from __future__ import annotations

import asyncio
import gc
import logging
import threading
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from easycat.audio.format import PCM16_MONO_16K, PCM16_MONO_24K, AudioChunk, AudioFormat
from easycat.smart_turn import SmartTurnConfig, SmartTurnONNX, SmartTurnResult, create_smart_turn
from easycat.smart_turn import onnx as smart_turn_onnx

_WAIT_S = 2.0
_UNDECIDED = SmartTurnResult(prediction=0, probability=0.0)
_WINDOW = 8 * 16_000


def _chunk(
    value: int = 1000, n_samples: int = 320, fmt: AudioFormat = PCM16_MONO_16K
) -> AudioChunk:
    data = np.full(n_samples * fmt.channels, value, dtype="<i2").tobytes()
    return AudioChunk(data=data, format=fmt)


class _FakeOnnxRuntime:
    """The parts of ``onnxruntime`` that the provider uses. The model always answers 0.87."""

    ExecutionMode = SimpleNamespace(ORT_SEQUENTIAL="sequential")
    GraphOptimizationLevel = SimpleNamespace(ORT_ENABLE_ALL="all")
    SessionOptions = SimpleNamespace

    def __init__(self) -> None:
        self.loaded: list[tuple[str, SimpleNamespace]] = []
        self.inputs: list[np.ndarray] = []
        self.may_load = threading.Event()
        self.may_load.set()
        self.loading = threading.Event()

    def InferenceSession(self, path: str, *, sess_options: SimpleNamespace) -> SimpleNamespace:
        self.loaded.append((path, sess_options))
        self.loading.set()
        assert self.may_load.wait(_WAIT_S)
        return SimpleNamespace(run=self._run)

    def _run(self, _names: None, inputs: dict[str, np.ndarray]) -> list[np.ndarray]:
        self.inputs.append(inputs["input_features"])
        return [np.array([[0.87]])]


@pytest.fixture
def runtime(monkeypatch: pytest.MonkeyPatch) -> _FakeOnnxRuntime:
    runtime = _FakeOnnxRuntime()

    def require_module(name: str, *, extra: str, purpose: str) -> _FakeOnnxRuntime:
        assert (name, extra) == ("onnxruntime", "smart-turn")
        return runtime

    monkeypatch.setattr(smart_turn_onnx, "require_module", require_module)
    return runtime


def _provider_with_probability(
    probability: float = 0.25, **options: float
) -> tuple[SmartTurnONNX, list[np.ndarray]]:
    """Return a loaded provider, and the list that gets each window that the model sees."""
    provider = SmartTurnONNX("unused.onnx", **options)
    windows: list[np.ndarray] = []

    def features(audio: np.ndarray) -> np.ndarray:
        windows.append(audio)
        return audio

    provider._features = features
    provider._session = SimpleNamespace(run=lambda *_args: [np.array([[probability]])])
    return provider, windows


# ── Settings ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("value", [-0.1, 1.1, True, "strict"])
def test_the_threshold_is_a_probability(value: object) -> None:
    for build in (SmartTurnConfig, lambda **kwargs: SmartTurnONNX("unused.onnx", **kwargs)):
        with pytest.raises(ValueError, match="threshold"):
            build(threshold=value)


@pytest.mark.parametrize("field", ["timeout_s", "max_audio_seconds"])
@pytest.mark.parametrize("value", [True, "1", None, float("nan"), float("inf"), 10**1000, 0, -1])
def test_durations_are_positive_numbers(field: str, value: object) -> None:
    for build in (SmartTurnConfig, lambda **kwargs: SmartTurnONNX("unused.onnx", **kwargs)):
        with pytest.raises(ValueError, match=f"{field} must be a finite positive number"):
            build(**{field: value})


def test_a_window_without_a_sample_is_an_error() -> None:
    with pytest.raises(ValueError, match="max_audio_seconds"):
        SmartTurnONNX("unused.onnx", max_audio_seconds=5e-324)


def test_nothing_is_built_without_a_model(caplog: pytest.LogCaptureFixture) -> None:
    assert create_smart_turn(None) is None
    assert create_smart_turn(SmartTurnConfig(enabled=False)) is None
    assert caplog.text == ""
    assert create_smart_turn(SmartTurnConfig(model_path="")) is None
    assert "model_path is empty" in caplog.text


# ── Loading ──────────────────────────────────────────────────────────


async def test_warmup_loads_the_model_and_runs_it_once(
    runtime: _FakeOnnxRuntime, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(smart_turn_onnx, "_intra_op_thread_count", lambda: 3)
    provider = SmartTurnONNX(str(tmp_path / "smart-turn.onnx"))

    await provider.warmup()

    [(path, options)] = runtime.loaded
    assert path == str(tmp_path / "smart-turn.onnx")
    assert vars(options) == {
        "execution_mode": "sequential",
        "inter_op_num_threads": 1,
        "intra_op_num_threads": 3,
        "graph_optimization_level": "all",
    }
    assert [features.shape for features in runtime.inputs] == [(1, 80, 800)]


async def test_a_failed_warmup_does_not_stop_the_session(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise ImportError("onnxruntime unavailable")

    monkeypatch.setattr(smart_turn_onnx, "require_module", fail)

    await SmartTurnONNX("unused.onnx").warmup()


async def test_a_detection_during_the_warmup_waits_for_the_same_model(
    runtime: _FakeOnnxRuntime,
) -> None:
    runtime.may_load.clear()
    provider = SmartTurnONNX("unused.onnx")
    warmup = asyncio.create_task(provider.warmup())
    assert await asyncio.to_thread(runtime.loading.wait, _WAIT_S)

    detection = asyncio.create_task(provider.detect([_chunk()]))
    await asyncio.sleep(0.05)
    assert not detection.done()
    runtime.may_load.set()

    assert await detection == SmartTurnResult(prediction=1, probability=0.87)
    await warmup
    assert len(runtime.loaded) == 1


async def test_the_bundled_model_runs() -> None:
    """The other tests replace the model, so only this one sees what it accepts."""
    pytest.importorskip("onnxruntime")
    provider = create_smart_turn(SmartTurnConfig(timeout_s=30))
    assert provider is not None

    result = await provider.detect([_chunk(0)])

    assert 0 < result.probability < 1


# ── What the model sees ──────────────────────────────────────────────


@pytest.mark.parametrize(("probability", "prediction"), [(0.49, 0), (0.5, 0), (0.51, 1)])
async def test_a_turn_is_complete_only_above_the_threshold(
    probability: float, prediction: int
) -> None:
    provider, _windows = _provider_with_probability(probability, threshold=0.5)

    result = await provider.detect([_chunk()])

    assert result == SmartTurnResult(prediction=prediction, probability=probability)


async def test_no_audio_is_undecided() -> None:
    provider, windows = _provider_with_probability(0.9)

    assert await provider.detect([]) == _UNDECIDED
    assert windows == []


async def test_a_short_turn_ends_at_the_end_of_the_window() -> None:
    """With silence behind the speech, every turn would look finished."""
    provider, windows = _provider_with_probability()

    await provider.detect([_chunk(1000, 16_000)])

    [window] = windows
    assert window.shape == (_WINDOW,)
    assert not window[:-16_000].any()
    assert (window[-16_000:] == np.float32(1000 / 32768)).all()


@pytest.mark.parametrize(("max_audio_seconds", "kept"), [(2.0, 2), (8.0, 8), (100.0, 8)])
async def test_only_the_end_of_a_long_turn_is_used(max_audio_seconds: float, kept: int) -> None:
    provider, windows = _provider_with_probability(max_audio_seconds=max_audio_seconds)

    # Ten seconds, with the number of the second in each sample.
    await provider.detect([_chunk(second, 16_000) for second in range(1, 11)])

    [window] = windows
    seconds = (window.reshape(8, 16_000) * 32768).round()
    assert seconds[:, 0].tolist() == [0] * (8 - kept) + list(range(11 - kept, 11))
    assert (seconds == seconds[:, :1]).all()


async def test_audio_of_one_rate_is_resampled_in_one_piece(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, windows = _provider_with_probability()
    resampled: list[tuple[int, int]] = []
    real_resample = smart_turn_onnx.resample

    def counting_resample(data: bytes, from_rate: int, to_rate: int) -> bytes:
        resampled.append((len(data) // 2, from_rate))
        return real_resample(data, from_rate, to_rate)

    monkeypatch.setattr(smart_turn_onnx, "resample", counting_resample)

    # 1 second at 24 kHz and then 2 seconds at 16 kHz, in 20 ms chunks.
    old = [_chunk(500, 480, PCM16_MONO_24K) for _ in range(50)]
    new = [_chunk(1000, 320) for _ in range(100)]
    await provider.detect(old + new)

    assert resampled == [(32_000, 16_000), (24_000, 24_000)]
    [window] = windows
    assert np.count_nonzero(window) == pytest.approx(3 * 16_000, abs=200)
    assert window[-1] == np.float32(1000 / 32768)


async def test_stereo_is_mixed_down() -> None:
    provider, windows = _provider_with_probability()
    data = np.array([1000, 3000, 2000, 4000], dtype="<i2").tobytes()
    stereo = AudioFormat(sample_rate=16_000, channels=2, sample_width=2)

    await provider.detect([AudioChunk(data=data, format=stereo)])

    assert (windows[0][-2:] * 32768).tolist() == [2000, 3000]


# ── One detection at a time ──────────────────────────────────────────


class _SlowSmartTurn(SmartTurnONNX):
    """Its worker goes on until ``finish`` is set, and then raises when it has an ``error``."""

    def __init__(self, error: Exception | None = None) -> None:
        super().__init__("unused.onnx", timeout_s=0.05)
        self.error = error
        self.started = threading.Event()
        self.finish = threading.Event()
        self.calls = 0

    def _detect_sync(self, audio_chunks: list[AudioChunk]) -> SmartTurnResult:
        self.calls += 1
        self.started.set()
        assert self.finish.wait(_WAIT_S)
        if self.error is not None:
            raise self.error
        return SmartTurnResult(prediction=1, probability=0.9)


async def test_a_cancelled_detection_blocks_the_next_one_until_its_thread_is_done() -> None:
    provider = _SlowSmartTurn()
    first = asyncio.create_task(provider.detect([_chunk()]))
    try:
        assert await asyncio.to_thread(provider.started.wait, _WAIT_S)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first

        assert await provider.detect([_chunk()]) == _UNDECIDED
        assert provider.calls == 1
    finally:
        provider.finish.set()

    async with asyncio.timeout(_WAIT_S), provider._detect_semaphore:
        pass
    assert await provider.detect([_chunk()]) == SmartTurnResult(prediction=1, probability=0.9)


async def test_an_error_after_the_timeout_goes_to_the_debug_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Otherwise asyncio reports an exception that was never retrieved."""
    provider = _SlowSmartTurn(error=RuntimeError("smart-turn worker boom"))

    with caplog.at_level(logging.DEBUG):
        try:
            assert await provider.detect([_chunk()]) == _UNDECIDED
        finally:
            provider.finish.set()
        async with asyncio.timeout(_WAIT_S), provider._detect_semaphore:
            pass
        gc.collect()

    assert "smart-turn worker boom" in caplog.text
    assert "never retrieved" not in caplog.text


async def test_a_detection_that_cannot_start_does_not_block_the_next_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, _windows = _provider_with_probability()

    def reject(*_args: object) -> None:
        raise RuntimeError("default executor is shut down")

    with monkeypatch.context() as patched:
        patched.setattr(asyncio.get_running_loop(), "run_in_executor", reject)
        with pytest.raises(RuntimeError, match="default executor is shut down"):
            await provider.detect([])

    assert (await provider.detect([_chunk()])).probability == 0.25
