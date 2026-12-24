"""Chapter 2 — one sentence, three moments to act on it.

The caller says "Set a timer for fifty minutes ... and call it pasta", with a
breath in the middle. The transcript below is written by hand, so no
microphone or key is needed.

    uv run python docs/teaching/02-transcribe/partial_policy_probe.py
"""

from __future__ import annotations

import json
from collections.abc import Iterable

from easycat.events import STTEvent, STTEventType

PARTIAL, FINAL = STTEventType.PARTIAL, STTEventType.FINAL
END_OF_TURN = "end of turn"  # not from the STT: something else has to decide this

# (milliseconds since the caller started talking, what happened)
SCRIPT: tuple[tuple[int, STTEvent | str], ...] = (
    (1000, STTEvent(type=PARTIAL, text="set a timer for fifteen")),
    (2000, STTEvent(type=PARTIAL, text="set a timer for fifty minutes")),
    (2500, STTEvent(type=FINAL, text="Set a timer for fifty minutes")),
    (3600, STTEvent(type=PARTIAL, text="and call it past her")),
    (4200, STTEvent(type=FINAL, text="and call it pasta.")),
    (4800, END_OF_TURN),
)


def captions(script: Iterable[tuple[int, STTEvent | str]]) -> list[str]:
    """Text on a screen: settled segments, plus the current guess in brackets."""
    settled: list[str] = []
    frames = []
    for at_ms, event in script:
        if not isinstance(event, STTEvent):
            continue
        if event.type is PARTIAL:
            # A new partial replaces the previous one. It never adds to it.
            frames.append((at_ms, [*settled, f"[{event.text}]"]))
        else:
            settled.append(event.text)
            frames.append((at_ms, settled.copy()))
    return [f"{at_ms} ms: {' '.join(words)}" for at_ms, words in frames]


def requests_sent(script: Iterable[tuple[int, STTEvent | str]], act_on: object) -> list[str]:
    """What the agent is asked to do if you act on this kind of event."""
    settled: list[str] = []
    requests = []
    for at_ms, event in script:
        if event == END_OF_TURN:
            if act_on == END_OF_TURN:
                requests.append(f"{at_ms} ms: {' '.join(settled)}")
            settled.clear()  # the next turn starts with an empty transcript
        elif isinstance(event, STTEvent):
            if event.type is FINAL:
                settled.append(event.text)
            if event.type is act_on:
                requests.append(f"{at_ms} ms: {event.text}")
    return requests


def probe() -> dict[str, list[str]]:
    return {
        "caption_on_screen": captions(SCRIPT),
        "agent_requests_if_you_act_on_every_partial": requests_sent(SCRIPT, PARTIAL),
        "agent_requests_if_you_act_on_every_final": requests_sent(SCRIPT, FINAL),
        "agent_requests_if_you_act_at_end_of_turn": requests_sent(SCRIPT, END_OF_TURN),
    }


if __name__ == "__main__":
    print(json.dumps(probe(), indent=2))
