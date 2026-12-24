from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "00-hello-audio"


def _load_chapter(monkeypatch):
    monkeypatch.setitem(sys.modules, "sounddevice", types.SimpleNamespace(OutputStream=None))
    monkeypatch.syspath_prepend(str(CHAPTER))
    spec = importlib.util.spec_from_file_location("teaching_00_hello_audio", CHAPTER / "main.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_chunk_demo_models_source_wait_without_claiming_acoustic_latency(
    monkeypatch, capsys
) -> None:
    np = pytest.importorskip("numpy")
    chapter = _load_chapter(monkeypatch)
    events: list[object] = []
    now = 10.0

    class FakeStream:
        def __enter__(self):
            events.append("start")
            return self

        def __exit__(self, _exc_type, _exc, _traceback) -> None:
            events.extend(("stop", "close"))

        def write(self, block) -> None:
            events.append(("write", len(block)))

    def output_stream(**kwargs):
        events.append(("open", kwargs))
        return FakeStream()

    def monotonic() -> float:
        return now

    def sleep(seconds: float) -> None:
        nonlocal now
        events.append(("sleep", seconds))
        now += seconds

    monkeypatch.setattr(chapter.sd, "OutputStream", output_stream)
    monkeypatch.setattr(chapter.time, "monotonic", monotonic)
    monkeypatch.setattr(chapter.time, "sleep", sleep)

    chapter.play_chunked(np.zeros(3_200, dtype=np.int16), chunk_ms=200)

    assert events == [
        ("sleep", 0.2),
        (
            "open",
            {
                "blocksize": 3_200,
                "channels": 1,
                "dtype": "int16",
                "latency": "low",
                "samplerate": 16_000,
            },
        ),
        "start",
        ("write", 3_200),
        "stop",
        "close",
    ]
    output = capsys.readouterr().out
    assert "collecting first chunk" in output
    assert "time-to-first-write-return= 200.0ms" in output
    assert "time-to-first-sound" not in output


def test_recording_summary_reports_bytes_loudness_and_clipping(monkeypatch, capsys) -> None:
    np = pytest.importorskip("numpy")
    chapter = _load_chapter(monkeypatch)
    recording = np.zeros(chapter.DURATION_S * chapter.SAMPLE_RATE, dtype=np.int16)
    recording[16_000:32_000] = 3_277  # a tenth of full scale: -20 dBFS

    chapter.explain(recording)
    output = capsys.readouterr().out
    assert output.count("96000 B") == 2
    assert "Peak:     3277 of 32768\n" in output
    assert "Loudest 20 ms: -20.0 dBFS   Quietest 20 ms: -90.3 dBFS" in output

    recording[20_000] = -32_768
    chapter.explain(recording)
    assert "clipped" in capsys.readouterr().out


def test_playback_compares_phone_quality_and_a_wrong_sample_rate(monkeypatch) -> None:
    np = pytest.importorskip("numpy")
    chapter = _load_chapter(monkeypatch)
    tone_6khz = np.rint(8_000 * np.sin(2 * np.pi * 6_000 * np.arange(48_000) / 16_000))
    played: list[tuple[object, int]] = []
    chunked: list[int] = []
    monkeypatch.setattr(chapter, "record", lambda _seconds: tone_6khz.astype(np.int16))
    monkeypatch.setattr(
        chapter.sd, "play", lambda s, rate: played.append((s, rate)), raising=False
    )
    monkeypatch.setattr(chapter.sd, "wait", lambda: None, raising=False)
    monkeypatch.setattr(chapter, "play_chunked", lambda _samples, ms: chunked.append(ms))

    chapter.main()

    recorded, phone, mislabelled = played
    assert [rate for _, rate in played] == [16_000, 16_000, 24_000]
    assert np.abs(recorded[0]).max() == 8_000
    assert np.abs(phone[0]).max() == 0  # 6 kHz does not fit through an 8 kHz line
    assert np.array_equal(mislabelled[0], recorded[0])
    assert chunked == [10, 50, 200]
