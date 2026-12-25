"""Chapter 1 — what a small wait before playback buys, on a simulated clock.

No microphone or speaker, and no real waiting: time is just a number here.
The queue sizes come from EasyCat's ``LocalTransportConfig``.

    uv run python docs/teaching/01-echo/buffer_probe.py

In the ``speaker`` strips one character is 20 ms: ``.`` is the wait before
the first sound, ``#`` is sound, and ``_`` is a gap in the middle of it.
"""

from __future__ import annotations

import json
import queue

from easycat.transports import LocalTransportConfig

CONFIG = LocalTransportConfig()
CHUNK_MS = CONFIG.frame_duration_ms

# How late each 20 ms chunk reaches the speaker's queue. Invented numbers with
# a typical shape: nearly always on time, now and then a bunch arrives late.
LATE_BY_MS = (0, 2, 0, 1, 14, 3, 0, 2, 0, 35, 20, 4, 0, 1, 0, 3, 0, 48, 33, 12, 2, 0, 1, 0)


def arrival_times(late_by_ms: tuple[int, ...] = LATE_BY_MS) -> list[int]:
    """When each chunk joins the queue. A late chunk holds up the ones behind it."""
    times: list[int] = []
    for index, late in enumerate(late_by_ms):
        due = index * CHUNK_MS + late
        times.append(max(due, times[-1]) if times else due)
    return times


def play(wait_for: int) -> dict[str, object]:
    """Play the stream, holding the first sound until ``wait_for`` chunks are queued."""
    arrivals = arrival_times()
    waiting = 0
    strip = ""
    delays: list[int] = []  # for each chunk: played at, minus captured at
    now = CHUNK_MS // 2  # the speaker's ticks fall halfway between the microphone's
    while len(delays) < len(LATE_BY_MS):
        while arrivals and arrivals[0] <= now:
            arrivals.pop(0)
            waiting += 1
        started = bool(delays)
        if waiting and (started or waiting >= wait_for):
            waiting -= 1
            delays.append(now - len(delays) * CHUNK_MS)
            strip += "#"
        else:
            strip += "_" if started else "."
        now += CHUNK_MS
    return {
        "speaker": strip,
        "gaps": strip.count("_"),
        "delay_at_start_ms": delays[0],
        "delay_at_end_ms": delays[-1],
    }


def send_all_at_once(seconds: int) -> dict[str, float]:
    """Hand over a long reply faster than it can play. The speaker takes 1 s per second."""
    line: queue.Queue[None] = queue.Queue(maxsize=CONFIG.max_pending_out_chunks)
    dropped = 0
    for _ in range(seconds * 1000 // CHUNK_MS):
        try:
            line.put_nowait(None)
        except queue.Full:
            dropped += 1
    return {
        "sent_s": seconds,
        "in_line_s": line.qsize() * CHUNK_MS / 1000,
        "dropped_s": dropped * CHUNK_MS / 1000,
    }


def block_the_loop(seconds: int) -> dict[str, float]:
    """Do nothing for a while. The microphone does not wait: its chunks pile up."""
    line: queue.Queue[None] = queue.Queue(maxsize=CONFIG.max_pending_in_chunks)
    lost = 0
    for _ in range(seconds * 1000 // CHUNK_MS):
        try:
            line.put_nowait(None)
        except queue.Full:
            lost += 1
    # Afterwards the loop forwards everything in line at once, and the speaker
    # works through it at normal speed. It never catches up.
    return {
        "microphone_audio_lost_s": lost * CHUNK_MS / 1000,
        "echo_late_from_then_on_s": line.qsize() * CHUNK_MS / 1000,
    }


def probe() -> dict[str, object]:
    return {
        "wait_before_first_sound": {
            f"{wait_for}_chunks": play(wait_for) for wait_for in (1, 2, 3, 6)
        },
        "send_a_12_s_reply_at_once": send_all_at_once(12),
        "block_the_event_loop": {
            f"for_{seconds}_s": block_the_loop(seconds) for seconds in (1, 5)
        },
    }


if __name__ == "__main__":
    print(json.dumps(probe(), indent=2))
