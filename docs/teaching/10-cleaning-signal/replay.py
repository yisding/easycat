"""Chapter 10: run recordings through the real cleaning stages. No microphone, no keys.

    uv run python docs/teaching/10-cleaning-signal/replay.py \\
        --mic docs/teaching/10-cleaning-signal/recordings/speakerphone_loop.mic.wav \\
        --ref docs/teaching/10-cleaning-signal/recordings/speakerphone_loop.ref.wav \\
        --aec on

The microphone file and the reference file are read side by side, 20 ms at a time, in
the same order as in ``main.py``: reference, AEC, NR, VAD. The script prints how loud
each second was before and after, and when the VAD heard someone start to speak.

``--ref-early-ms 1000`` hands over the reference one second too early, the mistake
that ``wrong_order.py`` makes. ``--nr on`` needs the ``rnnoise`` extra.

Each run saves a bundle in ``runs/`` with one ``replay.frame`` record per 20 ms.

Dependencies:
    uv sync --extra quickstart --group dev                    # AEC and VAD
    uv sync --extra quickstart --extra rnnoise --group dev    # and noise reduction
"""

from __future__ import annotations

import argparse
import array
import asyncio
import math
import sys
import time
import types
import wave
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path

from easycat.audio.echo_cancellation import EchoCancellationConfig, create_echo_canceller
from easycat.audio.format import AudioChunk, AudioFormat
from easycat.audio.noise_reduction import NoiseReducerConfig, create_noise_reducer
from easycat.bundles.export import export_debug_bundle
from easycat.events import VADStartSpeaking
from easycat.journal import InMemoryRingBuffer, JournalRecordKind
from easycat.providers import close_if_supported
from easycat.vad import VADConfig
from easycat.vad.factory import create_vad

FRAME_MS = 20
END_SILENCE_MS = 500
REPLAY_METADATA_RECORDS = 2  # audio.config + replay.summary
RUNS_DIR = Path(__file__).parent / "runs"


class Off:
    """Stands in for a stage that is switched off."""

    async def process(self, chunk):
        return chunk

    def feed_reference(self, chunk) -> None:
        pass

    def version_info(self) -> dict[str, str]:
        return {"provider": "off"}


# ── Reading the files ─────────────────────────────────────────────


def _read_wav(path: Path) -> tuple[bytes, AudioFormat]:
    with wave.open(str(path), "rb") as wav:
        if wav.getsampwidth() != 2:
            raise SystemExit(f"{path} is not a 16-bit WAV")
        audio_format = AudioFormat(
            sample_rate=wav.getframerate(), channels=wav.getnchannels(), sample_width=2
        )
        return wav.readframes(wav.getnframes()), audio_format


def _bytes_per_ms(audio_format: AudioFormat) -> int:
    return audio_format.sample_rate * audio_format.frame_size // 1000


def _frame_count(data: bytes, audio_format: AudioFormat) -> int:
    return len(data) // (_bytes_per_ms(audio_format) * FRAME_MS)


def _chunks(data: bytes, audio_format: AudioFormat):
    """Whole 20 ms chunks. A shorter tail is dropped."""
    size = _bytes_per_ms(audio_format) * FRAME_MS
    for index in range(_frame_count(data, audio_format)):
        yield AudioChunk(data=data[index * size : (index + 1) * size], format=audio_format)


def _make_early(reference: bytes, audio_format: AudioFormat, early_ms: int) -> bytes:
    """Shift the reference forward, as if the canceller got it before it was played."""
    skip = _bytes_per_ms(audio_format) * early_ms
    return reference[skip:] + bytes(min(skip, len(reference)))


def _check_reference(mic: bytes, reference: bytes, audio_format, ref_path, aec_flag) -> None:
    if aec_flag != "on":
        return
    if ref_path is None:
        raise SystemExit("--ref is required when --aec on")
    mic_frames = _frame_count(mic, audio_format)
    ref_frames = _frame_count(reference, audio_format)
    if mic_frames != ref_frames:
        raise SystemExit(f"mic and ref frame counts differ for AEC: {mic_frames} vs {ref_frames}")


# ── Measuring ─────────────────────────────────────────────────────


def _pcm16_power(data: bytes) -> tuple[int, int]:
    """Sum of squares and number of samples."""
    samples = array.array("h")
    samples.frombytes(data)
    if sys.byteorder == "big":
        samples.byteswap()
    return sum(sample * sample for sample in samples), len(samples)


@dataclass
class Level:
    """Adds up audio and says how loud it was on average."""

    power: int = 0
    samples: int = 0

    def add(self, data: bytes) -> Level:
        power, samples = _pcm16_power(data)
        self.power += power
        self.samples += samples
        return self

    @property
    def rms(self) -> float:
        return math.sqrt(self.power / self.samples) if self.samples else 0.0

    @property
    def dbfs(self) -> float:
        """Decibels relative to the loudest value a sample can hold, from chapter 0."""
        return 20 * math.log10(max(self.rms, 1.0) / 32768)


@dataclass
class ReplayMetrics:
    processed_frames: int = 0
    reference_frames_fed: int = 0
    speech_starts_s: list[float] = field(default_factory=list)
    mic: Level = field(default_factory=Level)
    cleaned: Level = field(default_factory=Level)
    per_second: list[tuple[Level, Level]] = field(default_factory=list)

    async def measure_frame(self, mic_chunk, cleaned, ref_fed: bool, vad) -> dict[str, object]:
        if self.processed_frames % (1000 // FRAME_MS) == 0:
            self.per_second.append((Level(), Level()))
        self.processed_frames += 1
        self.reference_frames_fed += int(ref_fed)
        second_mic, second_cleaned = self.per_second[-1]
        for level in (self.mic, second_mic):
            level.add(mic_chunk.data)
        for level in (self.cleaned, second_cleaned):
            level.add(cleaned.data)

        starts = 0
        async for event in vad.process(cleaned):
            if isinstance(event, VADStartSpeaking):
                starts += 1
                self.speech_starts_s.append(self.processed_frames * FRAME_MS / 1000)
        return {
            "stage": "audio",
            "frame_index": self.processed_frames,
            "input_rms": round(Level().add(mic_chunk.data).rms, 3),
            "cleaned_rms": round(Level().add(cleaned.data).rms, 3),
            "reference_fed": ref_fed,
            "vad_starts": starts,
        }

    def summary(self) -> dict[str, object]:
        return {
            "stage": "audio",
            "vad_starts": len(self.speech_starts_s),
            "speech_starts_s": self.speech_starts_s,
            "mic_frames": self.processed_frames,
            "reference_frames_fed": self.reference_frames_fed,
            "input_rms": round(self.mic.rms, 3),
            "cleaned_rms": round(self.cleaned.rms, 3),
            "rms_change_db": round(self.cleaned.dbfs - self.mic.dbfs, 3),
        }

    def print_table(self) -> None:
        print("\nsecond   microphone      cleaned    change")
        for number, (mic, cleaned) in enumerate(self.per_second, start=1):
            before, after = mic.dbfs, cleaned.dbfs
            print(f"{number:>6} {before:>7.0f} dBFS {after:>7.0f} dBFS {after - before:>6.0f} dB")
        starts = ", ".join(f"{start:.2f} s" for start in self.speech_starts_s) or "never"
        print(f"\nVAD heard speech start at: {starts}")


# ── The run ───────────────────────────────────────────────────────


async def run(
    mic_path: Path,
    ref_path: Path | None,
    nr_flag: str,
    aec_flag: str,
    ref_early_ms: int = 0,
) -> dict[str, object]:
    mic, audio_format = _read_wav(mic_path)
    reference, ref_format = _read_wav(ref_path) if ref_path else (b"", audio_format)
    if ref_format != audio_format:
        raise SystemExit(f"mic and ref formats differ: {audio_format} vs {ref_format}")
    _check_reference(mic, reference, audio_format, ref_path, aec_flag)
    reference = _make_early(reference, audio_format, ref_early_ms)

    # Room for every frame of the recording, however long, plus the two extra records.
    journal = InMemoryRingBuffer(
        capacity=_frame_count(mic, audio_format) + REPLAY_METADATA_RECORDS
    )
    session_id = f"ch10-replay-{mic_path.stem}-aec{aec_flag}-nr{nr_flag}-{int(time.time())}"
    metrics = ReplayMetrics()

    def record(name: str, data: dict[str, object]) -> None:
        journal.append(kind=JournalRecordKind.EVENT, name=name, session_id=session_id, data=data)

    async with AsyncExitStack() as resources:
        nr, aec = Off(), Off()
        if nr_flag == "on":
            nr = create_noise_reducer(NoiseReducerConfig(fallback_policy="error"))
        resources.push_async_callback(close_if_supported, nr)
        if aec_flag == "on":
            aec = create_echo_canceller(
                EchoCancellationConfig(enabled=True, fallback_policy="error")
            )
        resources.push_async_callback(close_if_supported, aec)
        vad = create_vad(VADConfig(min_silence_duration_ms=END_SILENCE_MS))
        resources.push_async_callback(close_if_supported, vad)

        backends = {"aec": aec.version_info()["provider"], "nr": nr.version_info()["provider"]}
        print(f"Echo cancellation: {backends['aec']}   Noise reduction: {backends['nr']}")
        files = {"mic": str(mic_path), "ref": str(ref_path) if ref_path else None}
        record(
            "audio.config", {"stage": "audio", **backends, **files, "ref_early_ms": ref_early_ms}
        )

        ref_chunks = _chunks(reference, audio_format)
        for mic_chunk in _chunks(mic, audio_format):
            ref_chunk = next(ref_chunks, None)
            ref_fed = aec_flag == "on" and ref_chunk is not None
            if ref_fed:
                aec.feed_reference(ref_chunk)
            chunk = mic_chunk
            chunk = await aec.process(chunk)
            chunk = await nr.process(chunk)
            record("replay.frame", await metrics.measure_frame(mic_chunk, chunk, ref_fed, vad))

    summary = metrics.summary()
    record("replay.summary", summary)
    metrics.print_table()

    RUNS_DIR.mkdir(exist_ok=True)
    bundle_path = RUNS_DIR / f"{session_id}.bundle"
    export_debug_bundle(types.SimpleNamespace(journal=journal), bundle_path, overwrite=True)
    print(f"Wrote bundle → {bundle_path}")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Clean a recording with the real AEC and NR.")
    parser.add_argument("--mic", type=Path, required=True, help="what the microphone picked up")
    parser.add_argument("--ref", type=Path, help="what the speaker played (needed for --aec on)")
    parser.add_argument("--aec", choices=("on", "off"), default="off")
    parser.add_argument("--nr", choices=("on", "off"), default="off")
    parser.add_argument("--ref-early-ms", type=int, default=0, help="hand over --ref this early")
    args = parser.parse_args()
    for path in (args.mic, args.ref):
        if path is not None and not path.exists():
            raise SystemExit(f"{path} does not exist.")
    if args.ref_early_ms < 0:
        raise SystemExit("--ref-early-ms must be zero or more")
    asyncio.run(run(args.mic, args.ref, args.nr, args.aec, args.ref_early_ms))


if __name__ == "__main__":
    main()
