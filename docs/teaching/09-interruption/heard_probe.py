"""Written, sent, heard: one reply, interrupted, counted three ways.

    uv run python docs/teaching/09-interruption/heard_probe.py
    uv run python docs/teaching/09-interruption/heard_probe.py --at 9

No microphone and no keys. A pretend model has written six sentences. A pretend
voice speaks them five times faster than real time, and a pretend speaker plays
them at normal speed. After ``--at`` seconds of sound the user interrupts. The
bookkeeping is the real ``TurnLedger`` from ``estimate.py``. The probe knows which
word the speaker had reached, so you can check the estimate against the truth.
"""

import argparse
import json
import sys
import types

sys.modules.setdefault("openai", types.SimpleNamespace(AsyncOpenAI=object))

from estimate import BYTES_PER_SECOND, MAX_QUEUED_MS, TurnLedger, cut_at_word  # noqa: E402

REPLY = [
    "Start by frying one chopped onion gently in butter until it turns soft.",
    "Add two cloves of garlic and stir for about a minute.",
    "Then pour in two cans of tomatoes and a cup of stock.",
    "Let it simmer for twenty minutes with the lid half on.",
    "Blend it until it is smooth and taste it for salt.",
    "A spoon of cream at the end makes it milder.",
]
TICK_MS = 20
TICK_BYTES = BYTES_PER_SECOND * TICK_MS // 1000
VOICE_SPEED = 5  # seconds of sound made per second: illustrative, services differ
VOICE_CHARS_PER_SECOND = 13  # a little slower than the 15 that estimate.py guesses


def length_ms(text: str) -> int:
    """How long the pretend voice takes to say ``text``, in whole ticks."""
    return round(len(text) / VOICE_CHARS_PER_SECOND * 1000 / TICK_MS) * TICK_MS


def interrupt_at(limit_ms: int) -> dict:
    ledger = TurnLedger()
    to_make = iter(REPLY)
    sentence = None
    left_ms = queued_ms = played_ms = 0

    while played_ms < limit_ms:
        # The voice works ahead until estimate.py would tell it to wait.
        for _ in range(VOICE_SPEED):
            if queued_ms > MAX_QUEUED_MS:
                break
            if left_ms == 0:
                text = next(to_make, None)
                if text is None:
                    break
                sentence, left_ms = ledger.start_sentence(text), length_ms(text)
            sentence.audio_bytes += TICK_BYTES
            left_ms -= TICK_MS
            queued_ms += TICK_MS
            sentence.finished = left_ms == 0
        if queued_ms == 0:
            break  # the reply was over before the interruption
        # The speaker plays one tick.
        queued_ms -= TICK_MS
        played_ms += TICK_MS

    return {
        "sound_played_s": played_ms / 1000,
        "sound_waiting_s": queued_ms / 1000,
        "text_written": " ".join(REPLY),
        "text_sent": ledger.heard_text(unplayed_bytes=0),
        "text_heard": really_heard(played_ms),
        "estimate": ledger.heard_text(queued_ms * BYTES_PER_SECOND // 1000),
    }


def really_heard(played_ms: int) -> str:
    parts = []
    for text in REPLY:
        share = min(1.0, max(0, played_ms) / length_ms(text))
        parts.append(cut_at_word(text, share))
        played_ms -= length_ms(text)
    return " ".join(part for part in parts if part)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Interrupt a reply and see what was heard.")
    parser.add_argument("--at", type=float, default=4.0, help="seconds of sound before you speak")
    args = parser.parse_args()
    print(json.dumps(interrupt_at(round(args.at * 1000)), indent=2))
