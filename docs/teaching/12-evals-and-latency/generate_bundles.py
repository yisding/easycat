"""Build eight one-turn bundles and three transcription bundles for chapter 12.

The checked-in bundles and ``ground_truth.csv`` are what the chapter uses. Use an
ignored output root when experimenting so you do not rewrite those tracked fixtures:

    uv run python docs/teaching/12-evals-and-latency/generate_bundles.py \
        --output-root .easycat/teaching/12-evals-and-latency

Maintainers intentionally refreshing the checked-in fixtures can omit
``--output-root``.

Nothing is recorded live. ``record_turn`` writes down what EasyCat would have journaled
for a turn with the given delays, using ``Recording`` from chapter 11, which accepts only
record names that EasyCat itself writes. That is why ``easycat bundles show``,
``easycat latency`` and ``easycat journal promote`` can read these files.
"""

from __future__ import annotations

import argparse
import csv
import importlib.util
import sys
from dataclasses import dataclass, field
from math import ceil
from pathlib import Path
from types import ModuleType
from typing import Any

HERE = Path(__file__).parent
USER_STARTS_MS = 1_000
WORD_MS = 350  # about 170 words a minute
STT_FINAL_MS = 180  # from the user's silence to the final transcript
FIRST_SENTENCE_MS = 100  # from the agent's first word to the end of its first sentence
SAMPLE_COLUMNS = (
    "bundle",
    "reference_transcript",
    "had_real_barge_in",
    "user_had_finished",
    "had_tool_call",
)


def _load_chapter_11() -> ModuleType:
    path = HERE.parent / "11-journal" / "generate_bundles.py"
    spec = importlib.util.spec_from_file_location("teaching_ch11_generate_bundles", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


CH11 = _load_chapter_11()


@dataclass
class Turn:
    """One turn: what each side said, how long each part took, and the human labels."""

    bundle: str
    heard: str  # what the STT wrote down
    reply: list[str]  # one entry per sentence
    first_word_ms: int = 400  # from asking the agent to its first word
    first_sound_ms: int = 250  # from that word to the first audio
    speech_detected_ms: int | None = None  # after the first audio: the VAD hears someone
    tools: list[dict[str, Any]] = field(default_factory=list)
    said: str = ""  # what a person who listened to the call typed in
    real_barge_in: bool = False
    user_had_finished: bool = True

    def labels(self) -> dict[str, str]:
        return {
            "bundle": f"{self.bundle}.bundle",
            "reference_transcript": self.said or self.heard,
            "had_real_barge_in": str(int(self.real_barge_in)),
            "user_had_finished": str(int(self.user_had_finished)),
            "had_tool_call": str(int(bool(self.tools))),
        }


def record_turn(spec: Turn) -> Any:
    """Write down the turn as EasyCat would have journaled it."""
    r = CH11.Recording(spec.bundle)
    turn = f"{spec.bundle}-turn"
    r.providers(
        stt="openai-realtime",
        tts="openai",
        vad="silero",
        noise_reducer="rnnoise",
        echo_canceller="livekit",
        transport="websocket",
    )
    quiet = USER_STARTS_MS + WORD_MS * len(spec.heard.split())
    r.user_speaks(turn, USER_STARTS_MS, quiet)
    r.transcript(turn, quiet + STT_FINAL_MS, spec.heard)
    # EasyCat waits 500 ms of silence, or 200 ms when the transcript ends a sentence.
    punctuated = spec.heard.endswith((".", "!", "?"))
    ended = quiet + (200 if punctuated else 500)
    r.turn_ends(turn, ended, "punctuated_silence_timeout" if punctuated else "silence_timeout")
    asked = ended + 1
    r.agent_starts(turn, asked)

    first_word = asked + spec.first_word_ms
    first_audio = first_word + spec.first_sound_ms
    written = first_word + FIRST_SENTENCE_MS
    r.agent_writes(turn, written, spec.reply[0], first=True, first_word_ms=first_word)
    if spec.tools:
        _speak_then_use_tools(r, turn, spec, written, first_audio)
        return r
    if len(spec.reply) > 1:
        r.agent_writes(turn, written + 20, " ".join(spec.reply[1:]))
    r.agent_finishes(turn, written + 25, " ".join(spec.reply))
    _speak(r, turn, " ".join(spec.reply), first_audio, spec.speech_detected_ms, ended)
    return r


def _chunks(text: str) -> int:
    return ceil(len(text.split()) * WORD_MS / CH11.CHUNK_MS)


def _speak(
    r: Any, turn: str, text: str, first_audio: int, speech_detected_ms: int | None, ended: int
) -> None:
    every_ms = 60
    chunks = _chunks(text)
    if speech_detected_ms is None:
        r.tts_makes(turn, first_audio, chunks, every_ms=every_ms)
        played = first_audio + chunks * CH11.CHUNK_MS
        r.reply_was_heard(turn, played, latency_ms=first_audio - ended)
        return
    # Someone is heard while the voice is still making sound: EasyCat stops the bot.
    # The recording ends here, so what this person says next is not part of the turn.
    before = speech_detected_ms // every_ms + 1
    if before >= chunks:
        raise ValueError(f"{turn}: the voice was finished before anyone was heard")
    r.tts_makes(turn, first_audio, before, every_ms=every_ms)
    heard_at = first_audio + speech_detected_ms
    r.add(heard_at, "vad_start_speaking", turn)
    r.add(heard_at + 1, "interruption", turn)
    r.add(
        heard_at + 2,
        "assistant_interruption_notified",
        turn,
        source="streaming_turn_cancelled",
        mode="truncate",
        text_spoken=CH11.heard_part(text, speech_detected_ms),
        notified=True,
    )


def _speak_then_use_tools(r: Any, turn: str, spec: Turn, written: int, first_audio: int) -> None:
    """The first sentence is heard while the tools are still working."""
    chunks = _chunks(spec.reply[0])
    r.tts_makes(turn, first_audio, chunks, every_ms=5)
    played = first_audio + chunks * CH11.CHUNK_MS
    now = first_audio + 5 * chunks
    for index, tool in enumerate(spec.tools, start=1):
        call_id = f"call-{index}"
        r.add(now, "tool_call_started", turn, tool_name=tool["name"], call_id=call_id)
        now += tool["elapsed_ms"]
        r.add(now, "tool_call_result", turn, call_id=call_id, result=tool["result"])
    now += 400
    rest = " ".join(spec.reply[1:])
    r.agent_writes(turn, now, rest)
    r.agent_finishes(turn, now + 5, " ".join(spec.reply))
    r.tts_makes(turn, now + 150, _chunks(rest), every_ms=60)
    # The answer waits until the first sentence has been played.
    played = max(played, now + 150) + _chunks(rest) * CH11.CHUNK_MS
    r.reply_was_heard(turn, played, latency_ms=1 + spec.first_word_ms + spec.first_sound_ms)


TURNS = (
    Turn(
        "turn_01_fast",
        heard="What time is it?",
        said="what time is it",
        reply=["It's ten past three."],
        first_word_ms=350,
        first_sound_ms=230,
    ),
    # The agent takes 2.1 seconds to produce its first word.
    Turn(
        "turn_02_slow_agent",
        heard="Tell me a joke.",
        said="tell me a joke",
        reply=[
            "Why did the scarecrow win an award?",
            "Because he was outstanding in his field.",
        ],
        first_word_ms=2_100,
        first_sound_ms=250,
    ),
    # A door slams, the VAD takes it for a voice, and the bot stops.
    Turn(
        "turn_03_ghost_interrupt",
        heard="What's the weather?",
        said="what's the weather",
        reply=["It's eighteen degrees with light rain, and it should clear up later."],
        first_sound_ms=240,
        speech_detected_ms=560,
    ),
    # The user has heard enough and says so.
    Turn(
        "turn_04_real_interrupt",
        heard="what is on my calendar today",
        reply=["You have a call with Sam at ten, lunch at noon, and a review at three."],
        first_word_ms=450,
        speech_detected_ms=900,
        real_barge_in=True,
    ),
    # One word is misheard, and the bot acts on it.
    Turn(
        "turn_05_medium",
        heard="remind me to buy silk",
        said="remind me to buy milk",
        reply=["Sure, I'll remind you to buy silk.", "When would you like the reminder?"],
        first_word_ms=600,
        first_sound_ms=310,
    ),
    # The user says "wait", softly. The VAD does not react, so nothing is written down.
    Turn(
        "turn_06_missed_interrupt",
        heard="Read me the news.",
        said="read me the news",
        reply=[
            "The city council approved the new tram line last night.",
            "Building starts in spring and should take three years.",
        ],
        first_word_ms=520,
        first_sound_ms=280,
        real_barge_in=True,
    ),
    # The user stops to look up the rest of the number. The bot takes that for the end,
    # and the user has to talk over it.
    Turn(
        "turn_07_cut_off",
        heard="my number is five five five",
        reply=["That number looks too short, could you read the whole number to me again?"],
        first_word_ms=420,
        first_sound_ms=230,
        speech_detected_ms=700,
        real_barge_in=True,
        user_had_finished=False,
    ),
    Turn(
        "tools_01_weather",
        heard="what's the weather in paris and set a timer for 5 minutes",
        said="what's the weather in paris and set a timer for five minutes",
        reply=[
            "Let me check the weather in Paris.",
            "It's eighteen degrees with light rain in Paris.",
            "Your five-minute timer is set.",
        ],
        first_word_ms=820,
        first_sound_ms=340,
        tools=[
            {"name": "get_weather", "result": "18C, light rain", "elapsed_ms": 1_480},
            {"name": "set_timer", "result": "ok", "elapsed_ms": 42},
        ],
    ),
)

# Transcripts whose word error rate you can count by hand, to check the counting itself.
GOLDEN = (
    (
        Turn(
            "golden_01_wer_5pct",
            said="today seems like a really good day to go for a walk "
            "in the park with my dog and friends",
            heard="today seems like a really great day to go for a walk "
            "in the park with my dog and friends",
            reply=["That sounds like a lovely walk."],
        ),
        "5.0",
        "1 substitution, 20-word reference",
    ),
    (
        Turn(
            "golden_02_wer_10pct",
            said="please set a quick timer for ten minutes starting now",
            heard="please set a quick timer for eleven minutes starting now",
            reply=["Timer set for eleven minutes."],
        ),
        "10.0",
        "1 substitution, 10-word reference",
    ),
    (
        Turn(
            "golden_03_wer_25pct",
            said="the meeting starts at three in the afternoon",
            heard="meeting starts at four in the afternoon",
            reply=["Got it, four in the afternoon."],
        ),
        "25.0",
        "1 substitution + 1 deletion, 8-word reference",
    ),
)


def _write_csv(path: Path, columns: tuple[str, ...], rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)
    print(f"  wrote {path}")


def build_all(output_root: Path = HERE) -> None:
    for spec in TURNS:
        record_turn(spec).save(output_root / "bundles" / f"{spec.bundle}.bundle")
    _write_csv(output_root / "ground_truth.csv", SAMPLE_COLUMNS, [spec.labels() for spec in TURNS])


def build_golden(output_root: Path = HERE) -> None:
    golden = output_root / "bundles" / "golden"
    rows = []
    for spec, expected_wer_pct, note in GOLDEN:
        record_turn(spec).save(golden / f"{spec.bundle}.bundle")
        rows.append({**spec.labels(), "expected_wer_pct": expected_wer_pct, "note": note})
    _write_csv(golden / "ground_truth.csv", (*SAMPLE_COLUMNS, "expected_wer_pct", "note"), rows)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-root",
        type=Path,
        default=HERE,
        help="Chapter-shaped output root containing bundles/ and ground_truth.csv.",
    )
    args = parser.parse_args(argv)
    golden = args.output_root / "bundles" / "golden"

    print("Building evaluation bundles...")
    build_all(args.output_root)
    print("\nBuilding golden WER bundles...")
    build_golden(args.output_root)
    print(
        "\nRun evals against the golden set with:\n"
        f"  uv run python {HERE / 'evals.py'} {golden} {golden / 'ground_truth.csv'}\n"
        "Expected WERs: 5.0%, 10.0%, 25.0%, aggregate 10.5%."
    )


if __name__ == "__main__":
    main()
