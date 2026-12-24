"""See what a voice activity detector sees, without a microphone or an API key.

The script builds short clips in code (a buzzing "voice", key clicks, a fan) and runs
this chapter's loudness rule and EasyCat's default neural VAD, Silero, over the same
samples. The voice is synthetic: it has the pitch, harmonics and resonances of speech
but says nothing. Trust the pattern in the results, not the exact milliseconds.

Run everything, or one part at a time::

    uv run python docs/teaching/04-vad-preroll/vad_trace.py
    uv run python docs/teaching/04-vad-preroll/vad_trace.py sounds
    uv run python docs/teaching/04-vad-preroll/vad_trace.py trace
    uv run python docs/teaching/04-vad-preroll/vad_trace.py pause
    uv run python docs/teaching/04-vad-preroll/vad_trace.py preroll

Two knobs to turn, here and in the exercises::

    uv run python docs/teaching/04-vad-preroll/vad_trace.py pause --end-silence-ms 300
    uv run python docs/teaching/04-vad-preroll/vad_trace.py preroll --start-gate-ms 400

Dependencies:
    uv sync --extra quickstart --group dev
"""

from __future__ import annotations

import argparse
import asyncio
import math

import numpy as np
from main import END_SILENCE_MS, PREROLL_FRAMES, MiniTurnDetector
from naive_threshold import rms_energy

from easycat.audio.format import PCM16_MONO_24K, AudioChunk
from easycat.events import VADStartSpeaking
from easycat.vad.silero import SileroVAD

RATE = PCM16_MONO_24K.sample_rate
FRAME_MS = 20
START_GATE_MS = 250
NAIVE_THRESHOLD = 0.05
BLOCKS = " ▁▂▃▄▅▆▇█"
noise = np.random.default_rng(4)  # a fixed seed, so every run prints the same numbers


# ── Sounds, as arrays of numbers between -1 and 1 ─────────────────


def samples(ms: float) -> int:
    return round(ms * RATE / 1000)


def quiet(ms: float) -> np.ndarray:
    """A silent room: tiny random noise, about -80 dBFS."""
    return noise.normal(0, 1e-4, samples(ms))


def click() -> np.ndarray:
    """A key press: 20 ms of loud noise that dies away at once."""
    n = samples(20)
    return 0.6 * noise.normal(size=n) * np.exp(-np.arange(n) / samples(4))


def fan(ms: float, level: float = 0.15) -> np.ndarray:
    """Steady low-pitched noise at a constant loudness."""
    rumble = np.convolve(noise.normal(size=samples(ms)), np.hanning(200), mode="same")
    return level * rumble / np.std(rumble)


def hiss(ms: float, level: float) -> np.ndarray:
    """The noisy part of speech, as in "s" or a breathy "h"."""
    x = np.diff(noise.normal(size=samples(ms) + 1))
    return level * x / np.max(np.abs(x))


def vowel(ms: float, resonances: tuple[int, int, int], pitch: float, level: float) -> np.ndarray:
    """The buzz of the vocal folds, shaped by three resonances of the mouth.

    The folds open and close ``pitch`` times a second. That gives energy at every
    multiple of the pitch (the harmonics), and the mouth makes the harmonics near its
    resonances louder. Which resonances they are is what makes "ah" differ from "ee".
    """
    t = np.arange(samples(ms)) / RATE
    wobble = pitch * (1 + 0.04 * np.sin(2 * np.pi * 3 * t))  # no voice holds one pitch
    phase = 2 * np.pi * np.cumsum(wobble) / RATE
    wave = np.zeros_like(t)
    for harmonic in range(1, int(5000 / pitch)):
        frequency = harmonic * pitch
        gain = 0.01 + sum(1 / (1 + ((frequency - r) / 90) ** 2) for r in resonances)
        wave += gain / math.sqrt(harmonic) * np.sin(harmonic * phase)
    fade = np.minimum(1, np.minimum(t, t[::-1]) / 0.03)
    return level * fade * wave / np.max(np.abs(wave))


def phrase(level: float = 0.3) -> np.ndarray:
    """1.3 s of speech-like sound: hiss, vowels and one tiny gap, twice."""
    word = [
        hiss(80, 0.13 * level),
        vowel(180, (700, 1200, 2600), 130, level),
        vowel(120, (300, 2200, 3000), 120, level),
        quiet(50),  # lips closed, as before a "p"
        hiss(20, 0.3 * level),
        vowel(200, (500, 900, 2500), 115, level),
    ]
    return np.concatenate(word + word)


def short_no() -> np.ndarray:
    """A clipped "no": 200 ms from start to finish."""
    return np.concatenate(
        [
            vowel(90, (300, 1000, 2200), 135, 0.2),
            vowel(110, (550, 900, 2500), 120, 0.3),
        ]
    )


def hello() -> np.ndarray:
    """A 540 ms "hello" whose breathy "h" is very quiet."""
    return np.concatenate(
        [
            hiss(90, 0.015),
            vowel(120, (550, 1800, 2500), 125, 0.3),
            vowel(80, (400, 1000, 2600), 122, 0.2),
            vowel(250, (500, 900, 2500), 115, 0.3),
        ]
    )


def chunks(sound: np.ndarray) -> list[AudioChunk]:
    """Cut a clip into 20 ms microphone chunks, each stamped with its position."""
    pcm = (np.clip(sound, -1, 1) * 32767).astype("<i2").tobytes()
    size = samples(FRAME_MS) * 2
    return [
        AudioChunk(pcm[i : i + size], PCM16_MONO_24K, timestamp=i / size * FRAME_MS / 1000)
        for i in range(0, len(pcm) - size + 1, size)
    ]


# ── The two detectors ─────────────────────────────────────────────


class TracingVAD(SileroVAD):
    """EasyCat's Silero VAD, unchanged, that also remembers every score."""

    def __init__(self, *, start_gate_ms: int = START_GATE_MS, end_silence_ms: int) -> None:
        super().__init__()
        self.configure(
            min_speech_duration_ms=start_gate_ms, min_silence_duration_ms=end_silence_ms
        )
        self.scores: list[float] = []
        self.marks: list[tuple[int, str]] = []  # (window number, "start" or "stop")

    def _evaluate_speech(self, speech_prob, audio_time):
        self.scores.append(speech_prob)
        for event in super()._evaluate_speech(speech_prob, audio_time):
            kind = "start" if isinstance(event, VADStartSpeaking) else "stop"
            self.marks.append((len(self.scores), kind))
            yield event


async def run_silero(sound: np.ndarray, **settings) -> TracingVAD:
    vad = TracingVAD(**settings)
    for chunk in chunks(sound):
        async for _ in vad.process(chunk):
            pass
    return vad


async def turns_from(
    sound: np.ndarray, *, preroll_frames: int = PREROLL_FRAMES, **settings
) -> list[tuple[float, float]]:
    """Run the chapter's detector. Return (first, last) second STT would receive, per turn."""
    detector = MiniTurnDetector(TracingVAD(**settings), preroll_frames=preroll_frames)

    async def microphone():
        for chunk in chunks(sound):
            yield chunk

    turns: list[tuple[float, float]] = []
    first = last = None
    async for tag, chunk in detector.frames(microphone()):
        if tag == "frame":
            first = chunk.timestamp if first is None else first
            last = chunk.timestamp + FRAME_MS / 1000
        elif tag == "speech_ended":
            turns.append((first, last))
            first = last = None
    return turns


def loudness_rule(sound: np.ndarray) -> str:
    """What ``naive_threshold.py`` would say about the same clip."""
    loud = [rms_energy(chunk.data) > NAIVE_THRESHOLD for chunk in chunks(sound)]
    starts = sum(now and not before for before, now in zip([False, *loud], loud, strict=False))
    if not starts:
        return "never starts"
    ending = ", never stops" if loud[-1] else ""
    return f"{starts} start{'s' if starts > 1 else ''}{ending}"


# ── The four reports ──────────────────────────────────────────────


async def show_sounds(args: argparse.Namespace) -> None:
    typing = np.concatenate([np.concatenate([click(), quiet(130)]) for _ in range(12)])
    talking = np.concatenate([quiet(400), phrase(), quiet(700)])
    scenes = {
        "12 key clicks": typing,
        "loud fan, nobody talking": fan(2400),
        "talking beside that fan": talking + fan(2400),
        "ordinary talking": talking,
        "quiet talking": np.concatenate([quiet(400), phrase(0.03), quiet(700)]),
        'a clipped "no" (200 ms)': np.concatenate([quiet(400), short_no(), quiet(700)]),
    }
    print("Which sounds count as speech?\n")
    print(f"  {'sound':<27}{'loudness rule':<24}{'Silero: top score':<20}events")
    for name, sound in scenes.items():
        vad = await run_silero(
            sound, start_gate_ms=args.start_gate_ms, end_silence_ms=args.end_silence_ms
        )
        events = ", ".join(kind for _, kind in vad.marks) or "none"
        print(f"  {name:<27}{loudness_rule(sound):<24}{max(vad.scores):<20.2f}{events}")


async def show_trace(args: argparse.Namespace) -> None:
    sound = np.concatenate([quiet(200), click(), quiet(230), phrase(), quiet(800)])
    vad = await run_silero(
        sound, start_gate_ms=args.start_gate_ms, end_silence_ms=args.end_silence_ms
    )
    window = samples(32)
    levels = []
    for i in range(len(vad.scores)):
        rms = float(np.sqrt(np.mean(sound[i * window : (i + 1) * window] ** 2)))
        levels.append(max(0.0, 1 + 20 * math.log10(max(rms, 1e-6)) / 60))  # -60..0 dBFS

    def bar(values: list[float]) -> str:
        return "".join(BLOCKS[min(8, round(v * 8))] for v in values)

    ruler = [" "] * (len(vad.scores) + 6)
    for tenth in range(0, int(len(vad.scores) * 0.32) + 1, 5):
        at = round(tenth * 100 / 32)
        ruler[at : at + 3] = f"{tenth / 10:.1f}"
    events = [" "] * (len(vad.scores) + 6)
    for number, kind in vad.marks:
        events[number - 1 : number + len(kind)] = f"^{kind}"

    print("One column is one 32 ms window: a key click, then a phrase, then quiet.\n")
    print(f"  seconds   {''.join(ruler).rstrip()}")
    print(f"  loudness  {bar(levels)}")
    print(f"  score     {bar(vad.scores)}")
    print(f"  events    {''.join(events).rstrip()}")
    speech = (0.45, 0.45 + 1.3)
    for number, kind in vad.marks:
        edge = speech[0] if kind == "start" else speech[1]
        print(f"\n  {kind}: {round((number * 0.032 - edge) * 1000)} ms after the phrase", end="")
        print(" began" if kind == "start" else " ended", end="")
    print()


async def show_pause(args: argparse.Namespace) -> None:
    done = np.concatenate([quiet(400), phrase(), quiet(1400)])
    thinking = np.concatenate([quiet(400), phrase(), quiet(450), phrase(), quiet(1400)])
    waits = sorted({50, 200, 500, 800, args.end_silence_ms})
    print("How long must it be quiet before the turn is over?\n")
    print("  end silence   'stopped' arrives after     turns from one sentence")
    print("  setting       the last sound              with a 450 ms pause")
    for wait in waits:
        vad = await run_silero(done, start_gate_ms=args.start_gate_ms, end_silence_ms=wait)
        lag = vad.marks[-1][0] * 32 - (400 + 1300)
        turns = await turns_from(thinking, start_gate_ms=args.start_gate_ms, end_silence_ms=wait)
        print(f"  {wait:>4} ms       {lag:>4} ms                     {len(turns)}")


async def show_preroll(args: argparse.Namespace) -> None:
    lead = 800
    sound = np.concatenate([quiet(lead), hello(), quiet(900)])
    print(f'"Hello" begins at {lead / 1000:.2f} s. Start gate: {args.start_gate_ms} ms.\n')
    print("  pre-roll   STT hears it from   lost from the front")
    for frames in sorted({0, 5, 10, 15, 20, PREROLL_FRAMES, 30}):
        turns = await turns_from(
            sound,
            preroll_frames=frames,
            start_gate_ms=args.start_gate_ms,
            end_silence_ms=args.end_silence_ms,
        )
        if not turns:
            print(f"  {frames * FRAME_MS:>4} ms    no turn: the word is too short for the gate")
            continue
        first = turns[0][0]
        lost = max(0, round(first * 1000 - lead))
        print(f"  {frames * FRAME_MS:>4} ms    {first:.2f} s              {lost} ms")


REPORTS = {
    "sounds": show_sounds,
    "trace": show_trace,
    "pause": show_pause,
    "preroll": show_preroll,
}


async def main() -> None:
    parser = argparse.ArgumentParser(description="See what a VAD sees, without a microphone.")
    parser.add_argument("part", nargs="?", choices=(*REPORTS, "all"), default="all")
    parser.add_argument("--start-gate-ms", type=int, default=START_GATE_MS)
    parser.add_argument("--end-silence-ms", type=int, default=END_SILENCE_MS)
    args = parser.parse_args()

    for name, report in REPORTS.items():
        if args.part in (name, "all"):
            await report(args)
            print()


if __name__ == "__main__":
    asyncio.run(main())
