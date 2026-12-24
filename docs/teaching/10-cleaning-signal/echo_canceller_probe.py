"""A small echo canceller that learns a room. No microphone, no keys, only numpy.

    uv run python docs/teaching/10-cleaning-signal/echo_canceller_probe.py

``cancel_echo`` gets the microphone signal and a copy of what the speaker played
(the reference). Nobody tells it how long the sound takes to come back or how much
quieter it gets; it works that out while it runs. The probe measures how much
of the echo it removes, then hands it the reference too early, and then lets a user
talk at the same time as the bot.
"""

import json

import numpy as np
from generate_fixtures import read_wav, room

RATE = 8_000  # half the rate of the recordings: enough for speech, and quicker
FILTER_MS = 64  # how far back into the reference the canceller looks
STEP = 0.2  # how much of each mistake to correct
TOO_QUIET = 0.1  # keeps the steps small while the reference is nearly silent
USER_STARTS_S = 4.5


def cancel_echo(mic, reference, stop_learning_at=None):
    """Return the cleaned microphone signal and what was learned about the room."""
    taps = RATE * FILTER_MS // 1000
    weights = np.zeros(taps)  # weights[k]: how loudly a sound comes back k samples later
    padded = np.concatenate([np.zeros(taps - 1), reference])
    cleaned = np.zeros(len(mic))
    for n in range(len(mic)):
        recent = padded[n : n + taps][::-1]  # the last 64 ms played, newest first
        echo_guess = weights @ recent
        mistake = mic[n] - echo_guess
        cleaned[n] = mistake  # what the reference cannot explain is passed on
        if stop_learning_at is None or n < stop_learning_at:
            weights += STEP * mistake * recent / (recent @ recent + TOO_QUIET)
    return cleaned, weights


def halve_rate(samples):
    return samples[: len(samples) // 2 * 2].reshape(-1, 2).mean(axis=1)


def removed_db(echo, left):
    """How much quieter the echo got. 20 dB is a tenth of the size, 0 dB is no change."""
    return 10 * np.log10(np.mean(echo**2) / max(np.mean(left**2), 1e-12))


def learn_room(echo, reference) -> dict[str, object]:
    left, weights = cancel_echo(echo, reference)
    seconds = [slice(start, start + RATE) for start in range(0, len(echo), RATE)]
    return {
        "echo_removed_db_each_second": " ".join(
            f"{removed_db(echo[second], left[second]):.0f}" for second in seconds
        ),
        "delay_it_learned_ms": round(float(np.argmax(np.abs(weights))) * 1000 / RATE),
    }


def main() -> None:
    bot = read_wav("speakerphone_loop.ref.wav")
    echo = halve_rate(np.convolve(bot, room(np.random.default_rng(5)))[: len(bot)])
    bot = halve_rate(bot)

    def early(milliseconds: int):
        skip = RATE * milliseconds // 1000
        return np.concatenate([bot[skip:], np.zeros(skip)])

    # Now a user joins in. The canceller hears both and is told only about the bot.
    start = int(USER_STARTS_S * RATE)
    voice = halve_rate(read_wav("user_alone.wav"))
    user = np.zeros(len(bot))
    user[start : start + len(voice)] = voice
    both = slice(start, start + len(voice))
    keeps_learning, _ = cancel_echo(echo + user, bot)
    stops_learning, _ = cancel_echo(echo + user, bot, stop_learning_at=start)

    result = {
        "reference_on_time": learn_room(echo, bot),
        "reference_20_ms_early": learn_room(echo, early(20)),
        "reference_500_ms_early": learn_room(echo, early(500)),
        "echo_removed_db_while_the_user_talks_too": {
            "keeps_learning": round(removed_db(echo[both], (keeps_learning - user)[both])),
            "stops_learning": round(removed_db(echo[both], (stops_learning - user)[both])),
        },
    }
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
