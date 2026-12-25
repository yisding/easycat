"""Keep Chapter 2's temporary microphone audio scoped and privacy-explicit."""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

from easycat.testing.turns import load_bundle

ROOT = Path(__file__).resolve().parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "02-transcribe"


def _load_batch(monkeypatch: pytest.MonkeyPatch):
    sounddevice = types.ModuleType("sounddevice")
    monkeypatch.setitem(sys.modules, "sounddevice", sounddevice)

    path = CHAPTER / "batch.py"
    spec = importlib.util.spec_from_file_location("teaching_ch02_batch", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.asyncio
async def test_batch_deletes_raw_wav_before_export(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    chapter = _load_batch(monkeypatch)
    chapter.RUNS_DIR = tmp_path / "runs"
    chapter.SESSION_ID = "ch02-batch-retention-test"
    monkeypatch.setenv("OPENAI_API_KEY", "provider-free-probe")
    observed_paths: list[Path] = []

    def fake_record(path: Path) -> float:
        path.write_bytes(b"raw microphone bytes")
        return 1_500.0

    def fake_transcribe(path: Path):
        assert path.exists()
        observed_paths.append(path)

        async def result() -> str:
            return "sensitive transcript"

        return result()

    monkeypatch.setattr(chapter, "record_wav", fake_record)
    monkeypatch.setattr(chapter, "transcribe_file", fake_transcribe)

    await chapter.main()

    wav_path = observed_paths[0]
    assert not wav_path.exists()
    assert not wav_path.parent.exists()

    bundle_path = chapter.RUNS_DIR / f"{chapter.SESSION_ID}.bundle"
    records = list(load_bundle(bundle_path).records())
    by_name = {record["name"]: record for record in records}
    assert by_name["recording.complete"]["data"] == {
        "duration_s": chapter.DURATION_S,
        "filename": "ch02-batch.wav",
        "retention": "temporary",
    }
    assert by_name["recording.cleaned"]["data"] == {
        "deleted": True,
        "filename": "ch02-batch.wav",
    }
    assert by_name["stt.final"]["data"]["text"] == "sensitive transcript"
    # The wait is counted from the last sound, so the quiet end of the recording is in it.
    assert by_name["stt.final"]["data"]["last_sound_to_text_ms"] >= 1_500
    assert str(wav_path.parent) not in json.dumps(records)


@pytest.mark.asyncio
async def test_batch_deletes_raw_wav_when_transcription_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    chapter = _load_batch(monkeypatch)
    chapter.RUNS_DIR = tmp_path / "runs"
    monkeypatch.setenv("OPENAI_API_KEY", "provider-free-probe")
    observed_paths: list[Path] = []

    def fake_record(path: Path) -> float:
        path.write_bytes(b"raw microphone bytes")
        return 1_500.0

    def failing_transcribe(path: Path):
        assert path.exists()
        observed_paths.append(path)

        async def result() -> str:
            raise RuntimeError("provider failed")

        return result()

    monkeypatch.setattr(chapter, "record_wav", fake_record)
    monkeypatch.setattr(chapter, "transcribe_file", failing_transcribe)

    with pytest.raises(RuntimeError, match="provider failed"):
        await chapter.main()

    wav_path = observed_paths[0]
    assert not wav_path.exists()
    assert not wav_path.parent.exists()
    assert not chapter.RUNS_DIR.exists()


def test_batch_finds_where_the_speaker_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    np = pytest.importorskip("numpy")
    chapter = _load_batch(monkeypatch)
    recording = np.zeros(5 * chapter.SAMPLE_RATE, dtype=np.int16)

    assert chapter.quiet_tail_ms(recording) == 0.0  # nothing loud at all

    recording[16_000:48_000] = 3_000  # sound from 1 s to 3 s, then 2 s of quiet
    assert chapter.quiet_tail_ms(recording) == 2_000.0
