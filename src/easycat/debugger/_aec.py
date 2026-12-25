"""How well the echo canceller worked in one turn.

It compares three recorded tracks in windows of 20 ms: what came from the microphone
(``raw_mic``), what the bot played (``reference``), and what the echo canceller left of the
microphone (``post_aec``).
"""

from __future__ import annotations

from typing import Any

import numpy as np
import numpy.typing as npt

from easycat.bundles.pcm import decode_pcm_mono, is_supported_width
from easycat.bundles.turn_timeline import record_mono_ns
from easycat.debugger._audio import TurnAudio, turn_audio
from easycat.debugger._sources import DebuggerSource

Levels = npt.NDArray[np.float64]

FRAME_MS = 20

# Loudness (RMS) of 16-bit samples.
_SILENCE = 1.0
_SPEECH = 200.0
_LOUD = 1500.0

# An interruption is logged a little before or after the caller gets loud.
_INTERRUPTION_MARGIN = 5


def loudness(audio: TurnAudio | None) -> Levels:
    """Return the loudness (RMS) of each window."""
    if audio is None:
        return np.zeros(0)
    fmt = audio.format
    samples = decode_pcm_mono(audio.pcm, sample_width=fmt.sample_width, channels=fmt.channels)
    starts = np.arange(0, len(samples), fmt.sample_rate * FRAME_MS // 1000)
    if not len(starts):
        return np.zeros(0)
    power = np.add.reduceat(np.square(samples, dtype=np.float64), starts)
    return np.sqrt(power / np.diff(starts, append=len(samples)))


def echo_reduction(raw_mic: Levels, post_aec: Levels) -> list[float | None]:
    """Return by how many dB the echo canceller made each window quieter (ERLE).

    A window in which the microphone was silent has None: there was no echo to remove.
    """
    n = min(len(raw_mic), len(post_aec))
    # Nothing at all can be left of a window, and that would be infinitely quieter.
    quieter = np.maximum(raw_mic[:n], _SILENCE) / np.maximum(post_aec[:n], 1e-6)
    decibels = 20 * np.log10(quieter)
    return [
        value if level > _SILENCE else None
        for value, level in zip(decibels.tolist(), raw_mic.tolist(), strict=False)
    ]


def double_talk(reference: Levels, raw_mic: Levels) -> list[dict[str, int]]:
    """Return the stretches in which the bot and the caller spoke at the same time.

    An echo canceller has a hard time there, so a low echo reduction says less.
    """
    n = min(len(reference), len(raw_mic))
    both = (reference[:n] > _SPEECH) & (raw_mic[:n] > _SPEECH)
    edges = np.flatnonzero(np.diff(both, prepend=False, append=False)).tolist()
    return [
        {"start": start, "end": end} for start, end in zip(edges[::2], edges[1::2], strict=True)
    ]


def self_echo(post_aec: Levels, interruptions: list[int]) -> list[dict[str, int]]:
    """Return the windows in which the bot probably heard itself.

    The echo canceller left them loud, although the caller did not interrupt there.
    """
    return [
        {"frame": frame, "rms": int(level)}
        for frame, level in enumerate(post_aec.tolist())
        if level > _LOUD and all(abs(frame - i) > _INTERRUPTION_MARGIN for i in interruptions)
    ]


def _interruptions(
    records: list[dict[str, Any]], turn_id: str, start_ns: int, frames: int
) -> list[int]:
    """Return the windows in which the caller interrupted the bot."""
    found = []
    for record in records:
        data = record.get("data")
        started_speaking = (
            record.get("name") == "turn_state_changed"
            and isinstance(data, dict)
            and data.get("to") == "user_speaking"
        )
        if record.get("turn_id") != turn_id or not (
            started_speaking or record.get("name") == "assistant_interruption_notified"
        ):
            continue
        at_ns = record_mono_ns(record)
        if at_ns is not None:
            frame = (at_ns - start_ns) // (FRAME_MS * 1_000_000)
            found.append(min(max(0, frame), frames - 1))
    return found


def aec_diagnostics(source: DebuggerSource, turn_id: str) -> dict[str, Any]:
    """Return the checks of one turn, for ``/api/aec``. Without a reference they are empty."""
    tracks = {
        track: turn_audio(source, turn_id, track) for track in ("raw_mic", "reference", "post_aec")
    }
    result: dict[str, Any] = {
        "turn_id": turn_id,
        "has_reference": tracks["reference"] is not None,
        "tracks": {
            track: {"frame_count": len(audio.frames) if audio else 0}
            for track, audio in tracks.items()
        },
    }
    widths = {audio.format.sample_width for audio in tracks.values() if audio}
    if not all(map(is_supported_width, widths)):
        reason = f"Echo checks need 16-bit audio, not samples of {min(widths)} byte"
        return {**result, "unsupported": True, "reason": reason}

    raw_mic, reference, post_aec = map(loudness, tracks.values())
    reduction = echo_reduction(raw_mic, post_aec)
    measured = [value for value in reduction if value is not None]
    interruptions: list[int] = []
    if (cleaned := tracks["post_aec"]) and cleaned.start_ns is not None and len(post_aec):
        interruptions = _interruptions(
            source.records(), turn_id, cleaned.start_ns, frames=len(post_aec)
        )
    return {
        **result,
        "frame_ms": FRAME_MS,
        "erle": {
            "frames": reduction,
            "mean_db": sum(measured) / len(measured) if measured else None,
        },
        "double_talk": double_talk(reference, raw_mic),
        "self_echo": self_echo(post_aec, interruptions),
        "interruption_frames": interruptions,
    }
