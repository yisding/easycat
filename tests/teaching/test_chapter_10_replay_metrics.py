"""Keep Chapter 10's recordings, replay order and replay numbers executable."""

from __future__ import annotations

import array
import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "10-cleaning-signal"
RECORDINGS = CHAPTER / "recordings"


def load_script(stem: str):
    module_name = f"test_chapter_10_{stem}"
    spec = importlib.util.spec_from_file_location(module_name, CHAPTER / f"{stem}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(module_name, None)
    return module


class Stage:
    """A cleaning stage that scales the samples and notes when it was called."""

    def __init__(self, name: str, calls: list[str], scale: float = 1.0) -> None:
        self.name = name
        self.calls = calls
        self.scale = scale

    def version_info(self) -> dict[str, str]:
        return {"provider": self.name}

    def feed_reference(self, _chunk) -> None:
        self.calls.append(f"{self.name}.feed_reference")

    async def process(self, chunk):
        self.calls.append(f"{self.name}.process")
        samples = array.array("h", (int(s * self.scale) for s in array.array("h", chunk.data)))
        return type(chunk)(data=samples.tobytes(), format=chunk.format)


class OneStartVAD:
    def __init__(self, event_type) -> None:
        self.events = [event_type()]

    async def process(self, _chunk):
        if self.events:
            yield self.events.pop()


@pytest.fixture
def replay(monkeypatch, tmp_path: Path):
    """``replay.py`` with scripted stages: the canceller quarters the signal."""
    module = load_script("replay")
    module.calls = []
    module.records = []
    fmt = module.AudioFormat(sample_rate=8_000, channels=1, sample_width=2)
    two_frames = array.array("h", [1000] * 320).tobytes()
    files = {"mic.wav": two_frames, "ref.wav": two_frames, "short.wav": two_frames[:320]}
    monkeypatch.setattr(module, "_read_wav", lambda path: (files[path.name], fmt))
    monkeypatch.setattr(module, "create_noise_reducer", lambda _c: Stage("nr", module.calls))
    monkeypatch.setattr(
        module, "create_echo_canceller", lambda _c: Stage("aec", module.calls, scale=0.25)
    )
    monkeypatch.setattr(module, "create_vad", lambda _c: OneStartVAD(module.VADStartSpeaking))
    monkeypatch.setattr(
        module,
        "export_debug_bundle",
        lambda shim, _path, **_kwargs: module.records.extend(shim.journal.read()),
    )
    monkeypatch.setattr(module, "RUNS_DIR", tmp_path)
    return module


def test_replay_needs_a_reference_as_long_as_the_recording(replay) -> None:
    with pytest.raises(SystemExit, match="--ref is required when --aec on"):
        asyncio.run(replay.run(Path("mic.wav"), None, "off", "on"))
    with pytest.raises(SystemExit, match="frame counts differ for AEC: 2 vs 1"):
        asyncio.run(replay.run(Path("mic.wav"), Path("short.wav"), "off", "on"))


def test_replay_records_every_frame_and_the_change_in_level(replay, capsys) -> None:
    summary = asyncio.run(replay.run(Path("mic.wav"), Path("ref.wav"), "off", "on"))

    assert summary == {
        "stage": "audio",
        "vad_starts": 1,
        "speech_starts_s": [0.02],
        "mic_frames": 2,
        "reference_frames_fed": 2,
        "input_rms": 1000.0,
        "cleaned_rms": 250.0,
        "rms_change_db": -12.041,
    }
    assert [record.name for record in replay.records] == [
        "audio.config",
        "replay.frame",
        "replay.frame",
        "replay.summary",
    ]
    assert replay.records[0].data["aec"] == "aec"
    assert replay.records[0].data["nr"] == "off"
    assert replay.records[1].data == {
        "stage": "audio",
        "frame_index": 1,
        "input_rms": 1000.0,
        "cleaned_rms": 250.0,
        "reference_fed": True,
        "vad_starts": 1,
    }
    printed = capsys.readouterr().out
    assert "Echo cancellation: aec   Noise reduction: off" in printed
    assert "-12 dB" in printed
    assert "VAD heard speech start at: 0.02 s" in printed


def test_replay_runs_aec_before_nr_and_counts_only_fed_reference(replay) -> None:
    summary = asyncio.run(replay.run(Path("mic.wav"), Path("ref.wav"), "on", "on"))
    assert replay.calls == ["aec.feed_reference", "aec.process", "nr.process"] * 2
    assert summary["reference_frames_fed"] == 2

    # With --aec off a --ref file is read but never reaches an echo canceller.
    replay.calls.clear()
    summary = asyncio.run(replay.run(Path("mic.wav"), Path("ref.wav"), "on", "off"))
    assert replay.calls == ["nr.process"] * 2
    assert summary["reference_frames_fed"] == 0


def test_replay_can_hand_over_the_reference_too_early() -> None:
    replay = load_script("replay")
    fmt = replay.AudioFormat(sample_rate=1_000, channels=1, sample_width=2)
    reference = array.array("h", range(1, 6)).tobytes()

    assert replay._make_early(reference, fmt, 0) == reference
    shifted = array.array("h", replay._make_early(reference, fmt, 2))
    assert list(shifted) == [3, 4, 5, 0, 0]
    assert list(array.array("h", replay._make_early(reference, fmt, 99))) == [0] * 5


def test_replay_journal_retains_more_than_default_capacity() -> None:
    replay = load_script("replay")
    audio_format = replay.AudioFormat(sample_rate=8_000, channels=1, sample_width=2)
    frame_bytes = audio_format.sample_rate * replay.FRAME_MS // 1000 * audio_format.frame_size
    frame_count = 10_050
    capacity = (
        replay._frame_count(bytes(frame_bytes * frame_count), audio_format)
        + replay.REPLAY_METADATA_RECORDS
    )
    journal = replay.InMemoryRingBuffer(capacity=capacity)

    for name in ["audio.config", *(["replay.frame"] * frame_count), "replay.summary"]:
        journal.append(
            kind=replay.JournalRecordKind.EVENT,
            name=name,
            session_id="retention-regression",
        )

    records = journal.read()
    assert len(records) == frame_count + 2
    assert records[0].name == "audio.config"
    assert sum(record.name == "replay.frame" for record in records) == frame_count
    assert records[-1].name == "replay.summary"


def test_fixture_generator_reproduces_the_checked_in_recordings(monkeypatch, tmp_path) -> None:
    pytest.importorskip("numpy")
    fixtures = load_script("generate_fixtures")
    sources = ("speakerphone_loop.ref.wav", "user_alone.wav")
    for name in sources:
        (tmp_path / name).write_bytes((RECORDINGS / name).read_bytes())
    monkeypatch.setattr(fixtures, "RECORDINGS", tmp_path)

    fixtures.main()

    replay = load_script("replay")
    for name in ("speakerphone_loop.mic.wav", "noisy_alone.wav"):
        built, fmt = replay._read_wav(tmp_path / name)
        kept, kept_fmt = replay._read_wav(RECORDINGS / name)
        assert fmt == kept_fmt
        pairs = zip(array.array("h", built), array.array("h", kept), strict=True)
        assert max(abs(a - b) for a, b in pairs) <= 1  # rounding may differ between numpy builds


def _real_replay(monkeypatch, tmp_path: Path, **options) -> dict[str, object]:
    pytest.importorskip("livekit.rtc")
    pytest.importorskip("onnxruntime")
    replay = load_script("replay")
    monkeypatch.setattr(replay, "RUNS_DIR", tmp_path)
    return asyncio.run(
        replay.run(
            RECORDINGS / "speakerphone_loop.mic.wav",
            RECORDINGS / "speakerphone_loop.ref.wav",
            "off",
            options.pop("aec", "on"),
            **options,
        )
    )


def test_real_canceller_hides_the_bot_and_keeps_the_user(monkeypatch, tmp_path: Path) -> None:
    """The chapter's main claim, with the real AEC3 and the real Silero VAD.

    The bot speaks from 0.5 s, the user from 4.5 s.
    """
    without = _real_replay(monkeypatch, tmp_path, aec="off")
    assert without["speech_starts_s"][0] < 2.0

    cleaned = _real_replay(monkeypatch, tmp_path)
    assert [4.5 < start < 5.5 for start in cleaned["speech_starts_s"]] == [True]

    early = _real_replay(monkeypatch, tmp_path, ref_early_ms=1_000)
    assert early["speech_starts_s"][0] < 4.5
