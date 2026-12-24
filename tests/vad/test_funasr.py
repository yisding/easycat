"""VAD tests."""

from __future__ import annotations

import asyncio
import logging
import struct
import sys
from pathlib import Path
from types import ModuleType

import pytest

from easycat.audio.format import PCM16_MONO_8K, AudioChunk, AudioFormat
from easycat.events import VADStartSpeaking, VADStopSpeaking
from easycat.vad import (
    FunASROnnxVAD,
)
from easycat.vad import funasr as vad_funasr_module
from tests.vad._helpers import _assert_extra_hint, _make_chunk


def test_funasr_state_anomalies_use_logger_not_stdout(
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    numpy_stub = ModuleType("numpy")
    numpy_stub.ndarray = object  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "numpy", numpy_stub)
    # Import the module with this stand-in, and have the teardown forget that copy.
    monkeypatch.setitem(sys.modules, "easycat.vad._funasr_runtime.e2e_vad", ModuleType("unused"))
    del sys.modules["easycat.vad._funasr_runtime.e2e_vad"]

    from easycat.vad._funasr_runtime.e2e_vad import E2EVadModel

    model = E2EVadModel({})
    model.confirmed_start_frame = 12

    with caplog.at_level(logging.WARNING):
        model.OnVoiceStart(13, fake_result=True)

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    assert "FunASR VAD start frame was not reset: confirmed_start_frame=12" in caplog.text


def test_funasr_vad_fails_without_runtime_dependency(monkeypatch: pytest.MonkeyPatch):
    """FunASROnnxVAD should raise RuntimeError if runtime deps are missing."""

    def _require_module(module_name: str, **_: object) -> object:
        if module_name == "numpy":
            raise ImportError(
                "FunASR VAD requires the numpy package. Install with: "
                "uv add 'easycat[funasr-vad]'. From the EasyCat repo, use: "
                "uv sync --extra funasr-vad --group dev."
            )
        raise AssertionError(f"unexpected module load: {module_name}")

    monkeypatch.setattr(vad_funasr_module, "require_module", _require_module)

    with pytest.raises(RuntimeError) as exc_info:
        FunASROnnxVAD()
    message = str(exc_info.value)
    assert "FunASR" in message
    _assert_extra_hint(message, "funasr-vad")


def test_funasr_vad_initializes_in_tree_runtime(monkeypatch: pytest.MonkeyPatch):
    """FunASROnnxVAD should use EasyCat's in-tree runtime, not funasr_onnx."""
    import easycat.vad._funasr_runtime as runtime_pkg

    seen: dict[str, object] = {}

    class _FakeRuntime:
        def __init__(self, **kwargs: object) -> None:
            seen.update(kwargs)
            self.max_end_sil = kwargs.get("max_end_sil")

    monkeypatch.setattr(vad_funasr_module, "require_module", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(runtime_pkg, "FunASROnlineRuntime", _FakeRuntime)

    vad = FunASROnnxVAD(device_id=0, quantize=True, intra_op_num_threads=2)

    assert vad._model is not None
    assert seen == {
        "model_dir": str(vad_funasr_module._FUNASR_BUNDLED_MODEL_DIR),
        "device_id": 0,
        "quantize": True,
        "intra_op_num_threads": 2,
        "max_end_sil": 150,
    }


@pytest.mark.asyncio
async def test_funasr_vad_process_streaming_segments(monkeypatch: pytest.MonkeyPatch):  # noqa: C901
    """FunASR boundaries should map to EasyCat start/stop events."""

    class _FakeWaveform:
        def __init__(self, data: bytes) -> None:
            self.data = data
            self.dtype = None
            self.divisor = None

        def astype(self, dtype: object) -> _FakeWaveform:
            self.dtype = dtype
            return self

        def __truediv__(self, value: float) -> _FakeWaveform:
            self.divisor = value
            return self

    class _FakeNumpy:
        int16 = "int16"
        float32 = "float32"

        @staticmethod
        def frombuffer(data: bytes, dtype: object) -> _FakeWaveform:
            assert dtype == "int16"
            return _FakeWaveform(data)

    class _FakeModel:
        def __init__(self) -> None:
            self.calls = 0
            self.max_end_sil = None

        def __call__(self, audio_in: object, param_dict: dict[str, object]) -> list[list[int]]:
            self.calls += 1
            assert isinstance(audio_in, _FakeWaveform)
            assert audio_in.dtype == "float32"
            assert audio_in.divisor == 32768.0
            param_dict.setdefault("in_cache", [])
            if self.calls == 1:
                return [[0, -1]]
            if self.calls == 2:
                return [[-1, 240]]
            return []

    def _initialize(self: FunASROnnxVAD) -> None:
        self._numpy = _FakeNumpy()
        self._model = _FakeModel()
        self._param_dict = {"in_cache": []}

    monkeypatch.setattr(FunASROnnxVAD, "_initialize", _initialize)

    vad = FunASROnnxVAD(chunk_size_ms=32)
    vad._min_speech_duration_ms = 0
    vad._min_silence_duration_ms = 0

    events = []
    async for event in vad.process(_make_chunk(1000)):
        events.append(event)
    # With min_silence_duration_ms=0 the stop event fires on the first silent
    # frame, mirroring the speech path (no extra empty frame needed).
    async for event in vad.process(_make_chunk(0)):
        events.append(event)

    assert any(isinstance(e, VADStartSpeaking) for e in events)
    assert any(isinstance(e, VADStopSpeaking) for e in events)


@pytest.mark.asyncio
async def test_funasr_vad_emits_complete_same_frame_segment(
    monkeypatch: pytest.MonkeyPatch,
):
    """Complete FunASR segments in one model result should not be dropped."""

    class _FakeWaveform:
        def astype(self, _dtype: object) -> _FakeWaveform:
            return self

        def __truediv__(self, _value: float) -> _FakeWaveform:
            return self

    class _FakeNumpy:
        int16 = "int16"
        float32 = "float32"

        @staticmethod
        def frombuffer(_data: bytes, dtype: object) -> _FakeWaveform:
            assert dtype == "int16"
            return _FakeWaveform()

    class _FakeModel:
        def __call__(self, audio_in: object, param_dict: dict[str, object]) -> list[list[int]]:
            param_dict.setdefault("in_cache", [])
            return [[0, 240]]

    def _initialize(self: FunASROnnxVAD) -> None:
        self._numpy = _FakeNumpy()
        self._model = _FakeModel()
        self._param_dict = {"in_cache": []}

    monkeypatch.setattr(FunASROnnxVAD, "_initialize", _initialize)

    vad = FunASROnnxVAD(chunk_size_ms=32)
    vad._min_speech_duration_ms = 0
    vad._min_silence_duration_ms = 0

    events = [event async for event in vad.process(_make_chunk(1000))]

    assert [type(event) for event in events] == [VADStartSpeaking, VADStopSpeaking]
    assert vad._funasr_active is False


@pytest.mark.asyncio
async def test_funasr_vad_inference_errors_are_not_silenced(monkeypatch: pytest.MonkeyPatch):
    """Runtime failures should not make FunASR behave like permanent silence."""

    class _FakeWaveform:
        def astype(self, _dtype: object) -> _FakeWaveform:
            return self

        def __truediv__(self, _value: float) -> _FakeWaveform:
            return self

    class _FakeNumpy:
        int16 = "int16"
        float32 = "float32"

        @staticmethod
        def frombuffer(_data: bytes, dtype: object) -> _FakeWaveform:
            assert dtype == "int16"
            return _FakeWaveform()

    class _BrokenModel:
        def __call__(self, audio_in: object, param_dict: dict[str, object]) -> list[list[int]]:
            raise RuntimeError("ORT shape mismatch")

    def _initialize(self: FunASROnnxVAD) -> None:
        self._numpy = _FakeNumpy()
        self._model = _BrokenModel()
        self._param_dict = {"in_cache": []}

    monkeypatch.setattr(FunASROnnxVAD, "_initialize", _initialize)

    vad = FunASROnnxVAD(chunk_size_ms=32)

    with pytest.raises(RuntimeError, match="FunASR ONNX VAD inference failed"):
        async for _ in vad.process(_make_chunk(1000)):
            pass


@pytest.mark.asyncio
async def test_funasr_vad_resamples_8k_input(monkeypatch: pytest.MonkeyPatch):
    """FunASR VAD should resample telephony audio to 16 kHz before inference."""
    model_calls = 0

    class _FakeWaveform:
        def astype(self, _dtype: object) -> _FakeWaveform:
            return self

        def __truediv__(self, _value: float) -> _FakeWaveform:
            return self

    class _FakeNumpy:
        int16 = "int16"
        float32 = "float32"

        @staticmethod
        def frombuffer(_data: bytes, dtype: object) -> _FakeWaveform:
            assert dtype == "int16"
            return _FakeWaveform()

    class _FakeModel:
        def __call__(self, audio_in: object, param_dict: dict[str, object]) -> list[list[int]]:
            nonlocal model_calls
            model_calls += 1
            param_dict.setdefault("in_cache", [])
            return []

    def _initialize(self: FunASROnnxVAD) -> None:
        self._numpy = _FakeNumpy()
        self._model = _FakeModel()
        self._param_dict = {"in_cache": []}

    monkeypatch.setattr(FunASROnnxVAD, "_initialize", _initialize)

    vad = FunASROnnxVAD(chunk_size_ms=32)
    chunk_8k = AudioChunk(data=bytes(256 * 2), format=PCM16_MONO_8K)
    events = []
    for _ in range(4):
        events += [event async for event in vad.process(chunk_8k)]

    assert events == []
    assert vad._audio_resampler.source_rate == 8000
    assert model_calls >= 1
    assert len(vad._buffer) < vad._chunk_samples * 2


@pytest.mark.asyncio
async def test_funasr_preserves_stereo_frames_split_across_chunks(
    monkeypatch: pytest.MonkeyPatch,
):
    """A split interleaved frame must be downmixed only after reassembly."""

    def _initialize(self: FunASROnnxVAD) -> None:
        self._numpy = object()
        self._model = object()
        self._param_dict = {"in_cache": []}

    monkeypatch.setattr(FunASROnnxVAD, "_initialize", _initialize)
    vad = FunASROnnxVAD()
    fmt = AudioFormat(sample_rate=16_000, channels=2, sample_width=2)
    data = struct.pack("<6h", 100, 300, 1_000, 2_000, 3_000, 4_000)

    async for _ in vad.process(AudioChunk(data=data[:6], format=fmt)):
        pass
    async for _ in vad.process(AudioChunk(data=data[6:], format=fmt)):
        pass

    assert vad._buffer == struct.pack("<3h", 200, 1_500, 3_500)


@pytest.mark.asyncio
async def test_funasr_vad_yields_to_event_loop_while_draining_backlog(
    monkeypatch: pytest.MonkeyPatch,
):
    """Large silent chunks must not defer cancellation behind the whole backlog."""

    class _FakeWaveform:
        def astype(self, _dtype: object) -> _FakeWaveform:
            return self

        def __truediv__(self, _value: float) -> _FakeWaveform:
            return self

    class _FakeNumpy:
        int16 = "int16"
        float32 = "float32"

        @staticmethod
        def frombuffer(_data: bytes, dtype: object) -> _FakeWaveform:
            assert dtype == "int16"
            return _FakeWaveform()

    class _SilentModel:
        def __call__(self, **_kwargs: object) -> list[object]:
            return []

    def _initialize(self: FunASROnnxVAD) -> None:
        self._numpy = _FakeNumpy()
        self._model = _SilentModel()
        self._param_dict = {"in_cache": []}

    monkeypatch.setattr(FunASROnnxVAD, "_initialize", _initialize)
    vad = FunASROnnxVAD()
    observer_ran = False

    async def observe_loop() -> None:
        nonlocal observer_ran
        observer_ran = True

    observer = asyncio.create_task(observe_loop())
    try:
        events = [
            event async for event in vad.process(_make_chunk(n_samples=vad._chunk_samples * 3))
        ]
        assert events == []
        assert observer_ran
    finally:
        await observer


def test_funasr_vad_configure_updates_model_silence(monkeypatch: pytest.MonkeyPatch):
    """Configuring FunASR VAD should update the runtime silence threshold."""

    class _FakeModel:
        def __init__(self) -> None:
            self.max_end_sil = 0

    def _initialize(self: FunASROnnxVAD) -> None:
        self._numpy = object()
        self._model = _FakeModel()
        self._param_dict = {"in_cache": []}

    monkeypatch.setattr(FunASROnnxVAD, "_initialize", _initialize)

    vad = FunASROnnxVAD()
    vad.configure(min_silence_duration_ms=320)
    assert vad._model.max_end_sil == 320


class _ScriptedFunASRRuntime:
    """Fake in-tree runtime: start on call 1, segment end on call ``end_call``."""

    def __init__(self, *, end_call: int = 10, **kwargs: object) -> None:
        self.max_end_sil = kwargs["max_end_sil"]
        self.calls = 0
        self.end_call = end_call

    def __call__(self, audio_in: object, param_dict: dict[str, object]) -> list[list[int]]:
        self.calls += 1
        if self.calls == 1:
            return [[0, -1]]
        if self.calls == self.end_call:
            return [[-1, 450]]
        return []


def _install_scripted_funasr_runtime(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    import easycat.vad._funasr_runtime as runtime_pkg

    seen_max_end_sil: list[object] = []

    def _factory(**kwargs: object) -> _ScriptedFunASRRuntime:
        seen_max_end_sil.append(kwargs["max_end_sil"])
        return _ScriptedFunASRRuntime(**kwargs)

    monkeypatch.setattr(runtime_pkg, "FunASROnlineRuntime", _factory)
    return seen_max_end_sil


async def _funasr_event_chunks(vad: FunASROnnxVAD, n_chunks: int) -> list[tuple[int, str]]:
    observed: list[tuple[int, str]] = []
    for index in range(1, n_chunks + 1):
        chunk = _make_chunk(n_samples=vad._chunk_samples)
        async for event in vad.process(chunk):
            observed.append((index, type(event).__name__))
    return observed


@pytest.mark.asyncio
async def test_funasr_vad_direct_construction_stops_on_model_end_frame(
    monkeypatch: pytest.MonkeyPatch,
):
    """A directly built FunASROnnxVAD must not wait for silence twice.

    FunASR applies min_silence_duration_ms inside the model via max_end_sil,
    but the shared state machine's silence gate used to be disabled only in
    configure().  A FunASROnnxVAD() passed straight to a session therefore
    delayed VADStopSpeaking by another 150 ms after the model's segment end.
    """
    _install_scripted_funasr_runtime(monkeypatch)

    direct = FunASROnnxVAD()
    direct._min_speech_duration_ms = 0
    configured = FunASROnnxVAD()
    configured.configure(min_speech_duration_ms=0, min_silence_duration_ms=150)

    direct_events = await _funasr_event_chunks(direct, 19)
    configured_events = await _funasr_event_chunks(configured, 19)

    assert direct_events == [(1, "VADStartSpeaking"), (10, "VADStopSpeaking")]
    assert direct_events == configured_events
    assert direct._model.max_end_sil == 150


@pytest.mark.asyncio
@pytest.mark.parametrize("silence_ms", [150, 400])
async def test_funasr_vad_reinitialize_after_close_keeps_configured_silence(
    monkeypatch: pytest.MonkeyPatch, silence_ms: int
):
    """A runtime rebuilt after close() must keep the configured max_end_sil.

    _initialize used to read max_end_sil from the shared silence gate, which
    configure() zeroes, so the model re-created by process() after close()
    was built with max_end_sil=0 instead of the configured duration.
    """
    seen_max_end_sil = _install_scripted_funasr_runtime(monkeypatch)

    vad = FunASROnnxVAD()
    vad.configure(min_speech_duration_ms=0, min_silence_duration_ms=silence_ms)
    assert vad._model.max_end_sil == silence_ms
    vad.close()
    vad.reset()

    events = await _funasr_event_chunks(vad, 12)

    assert seen_max_end_sil == [150, silence_ms]
    assert vad._model.max_end_sil == silence_ms
    assert vad._min_silence_duration_ms == 0
    assert events == [(1, "VADStartSpeaking"), (10, "VADStopSpeaking")]


@pytest.mark.asyncio
async def test_funasr_vad_default_reinitialize_after_close_uses_default_silence(
    monkeypatch: pytest.MonkeyPatch,
):
    """Without configure(), a runtime rebuilt after close() gets the 150 ms default."""
    seen_max_end_sil = _install_scripted_funasr_runtime(monkeypatch)

    vad = FunASROnnxVAD()
    vad.close()
    await _funasr_event_chunks(vad, 1)

    assert seen_max_end_sil == [150, 150]


def test_funasr_vad_reset_clears_streaming_state(monkeypatch: pytest.MonkeyPatch):
    """Reset should clear buffered audio and cached FunASR state."""

    def _initialize(self: FunASROnnxVAD) -> None:
        self._numpy = object()
        self._model = object()
        self._param_dict = {"in_cache": ["cached"], "frontend": object()}

    monkeypatch.setattr(FunASROnnxVAD, "_initialize", _initialize)

    vad = FunASROnnxVAD()
    vad._buffer = b"abc"
    vad._is_speaking = True

    vad.reset()

    assert vad._buffer == b""
    assert vad._param_dict == {"in_cache": []}
    assert vad._is_speaking is False


def test_resolve_funasr_model_dir_uses_bundled_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Default FunASR model id should resolve to the bundled asset directory."""

    bundled = tmp_path / "funasr"
    bundled.mkdir()
    for name in ("model.onnx", "config.yaml", "am.mvn"):
        (bundled / name).write_bytes(b"x")

    monkeypatch.setattr(vad_funasr_module, "_FUNASR_BUNDLED_MODEL_DIR", bundled)

    resolved = vad_funasr_module._resolve_funasr_model_dir(vad_funasr_module._FUNASR_DEFAULT_MODEL)
    assert resolved == str(bundled)


@pytest.mark.asyncio
@pytest.mark.parametrize("lead_chunks", range(8))
async def test_funasr_vad_default_start_debounce_is_independent_of_lead_in(
    monkeypatch: pytest.MonkeyPatch, lead_chunks: int
):
    """Default 50 ms chunks / 250 ms debounce always confirm speech 300 ms after onset.

    Float accumulation of the consumed-audio clock used to delay the start
    event to 350 ms when 50-250 ms of silence preceded the speech.
    """

    class _FakeWaveform:
        def astype(self, _dtype: object) -> _FakeWaveform:
            return self

        def __truediv__(self, _value: float) -> _FakeWaveform:
            return self

    class _FakeNumpy:
        int16 = "int16"
        float32 = "float32"

        @staticmethod
        def frombuffer(_data: bytes, dtype: object) -> _FakeWaveform:
            return _FakeWaveform()

    class _FakeModel:
        def __init__(self) -> None:
            self.calls = 0

        def __call__(self, audio_in: object, param_dict: dict[str, object]) -> list[list[int]]:
            self.calls += 1
            if self.calls == lead_chunks + 1:
                return [[self.calls * 50, -1]]
            return []

    def _initialize(self: FunASROnnxVAD) -> None:
        self._numpy = _FakeNumpy()
        self._model = _FakeModel()
        self._param_dict = {"in_cache": []}

    monkeypatch.setattr(FunASROnnxVAD, "_initialize", _initialize)

    vad = FunASROnnxVAD()
    vad.configure()
    chunks = 0
    while True:
        chunks += 1
        events = [event async for event in vad.process(_make_chunk(0, n_samples=800))]
        if events:
            assert [type(event) for event in events] == [VADStartSpeaking]
            break
        assert chunks < 50

    assert (chunks - lead_chunks) * 50 == 300


def _install_counting_funasr(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Patch FunASR with fakes that record how many samples each frame carries."""
    frame_samples: list[int] = []

    class _FakeWaveform:
        def __init__(self, data: bytes) -> None:
            self.samples = len(data) // 2

        def astype(self, _dtype: object) -> _FakeWaveform:
            return self

        def __truediv__(self, _value: float) -> _FakeWaveform:
            return self

    class _FakeNumpy:
        int16 = "int16"
        float32 = "float32"

        @staticmethod
        def frombuffer(data: bytes, dtype: object) -> _FakeWaveform:
            assert dtype == "int16"
            return _FakeWaveform(data)

    class _FakeModel:
        def __call__(self, audio_in: _FakeWaveform, param_dict: dict[str, object]) -> list[int]:
            frame_samples.append(audio_in.samples)
            return []

    def _initialize(self: FunASROnnxVAD) -> None:
        self._numpy = _FakeNumpy()
        self._model = _FakeModel()
        self._param_dict = {"in_cache": []}

    monkeypatch.setattr(FunASROnnxVAD, "_initialize", _initialize)
    return frame_samples


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first_rate", "second_rate"),
    [(48_000, 16_000), (24_000, 16_000), (8_000, 16_000), (48_000, 24_000), (16_000, 48_000)],
)
async def test_funasr_vad_keeps_buffered_audio_across_source_rate_switch(
    monkeypatch: pytest.MonkeyPatch, first_rate: int, second_rate: int
):
    """A mid-stream source-rate switch must not drop already-resampled 16 kHz audio.

    The buffer always holds 16 kHz model-rate PCM, but it used to be cleared
    whenever the *source* rate changed, and the resampler tail was reset
    instead of flushed. A 48 kHz segment followed by native 16 kHz input
    therefore lost up to one model frame plus the interpolation tail, and
    the VAD clock fell behind the audio actually fed.
    """
    frame_samples = _install_counting_funasr(monkeypatch)
    vad = FunASROnnxVAD()
    fed_samples_16k = 0
    for rate, chunks in ((first_rate, 2), (second_rate, 10)):
        fmt = AudioFormat(sample_rate=rate, channels=1, sample_width=2)
        samples_per_chunk = rate // 50  # 20 ms
        for _ in range(chunks):
            chunk = AudioChunk(data=bytes(samples_per_chunk * 2), format=fmt)
            async for _ in vad.process(chunk):
                pass
            fed_samples_16k += 320

    assert all(n == vad._chunk_samples for n in frame_samples)
    accounted = (
        sum(frame_samples) + len(vad._buffer) // 2 + vad._audio_resampler.pending_output_bytes // 2
    )
    assert abs(accounted - fed_samples_16k) <= 1
    assert float(vad._audio_time) == pytest.approx(len(frame_samples) * vad._chunk_size_ms / 1000)


@pytest.mark.asyncio
async def test_the_bundled_model_runs() -> None:
    """The other tests replace the model, so only this one sees what it accepts."""
    pytest.importorskip("kaldi_native_fbank")
    pytest.importorskip("onnxruntime")
    vad = FunASROnnxVAD()

    silence = _make_chunk(0, n_samples=16_000)

    assert [event async for event in vad.process(silence)] == []
