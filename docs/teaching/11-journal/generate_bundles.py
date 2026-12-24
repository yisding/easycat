"""Build the three planted-bug bundles for chapter 11.

The resulting ``.bundle`` files are checked into ``bundles/``. Use an ignored
output root when experimenting so you do not rewrite those tracked fixtures:

    uv run python docs/teaching/11-journal/generate_bundles.py \
        --output-root .easycat/teaching/11-journal

Maintainers intentionally refreshing the checked-in fixtures can omit
``--output-root``.

Nothing is recorded live. Each function writes down, millisecond by millisecond,
what EasyCat would have journaled if that bug had happened. Only record names that
EasyCat itself writes are accepted, so ``easycat bundles show``, ``easycat latency``
and ``easycat inspect`` read these files like any other. They are shortened: a real
session also writes warm-up, task, heartbeat, and agent-framework records.
"""

import argparse
import types
from pathlib import Path

from easycat.debug.export import export_debug_bundle
from easycat.runtime.journal_views import FrozenJournalSnapshot
from easycat.runtime.record_contracts import (
    BUILTIN_JOURNAL_RECORD_CONTRACTS,
    validate_builtin_record,
)
from easycat.runtime.records import JournalRecord, TimingInfo

HERE = Path(__file__).parent
RECORDED_AT_NS = 1_760_000_000_000_000_000  # one fixed moment, so rebuilding changes nothing
CHUNK_MS = 200  # length of the audio in one tts_audio record
PRE_ROLL_MS = 450  # EasyCat sends this much audio from before the VAD fired
CHARS_PER_S = 15  # how fast EasyCat assumes a voice speaks while a sentence is still being made


def heard_part(text: str, played_ms: float) -> str:
    """EasyCat's estimate of what was heard before an interruption, in whole words."""
    cut = text[: int(played_ms * CHARS_PER_S / 1000)]
    return cut[: cut.rfind(" ") + 1]


class Recording:
    """A journal written by hand: ``add(milliseconds, record_name, turn_id, **data)``."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.records: list[JournalRecord] = []

    def add(self, ms: float, name: str, turn: str | None = None, /, **data: object) -> None:
        (kind,) = BUILTIN_JOURNAL_RECORD_CONTRACTS[name].kinds
        validate_builtin_record(name=name, kind=kind, data=data)
        elapsed_ns = int(ms * 1_000_000)
        self.records.append(
            JournalRecord(
                sequence=len(self.records) + 1,
                session_id=self.session_id,
                name=name,
                kind=kind,
                turn_id=turn,
                data=data,
                timing=TimingInfo(wall_ns=RECORDED_AT_NS + elapsed_ns, mono_ns=elapsed_ns),
            )
        )

    def save(self, path: Path) -> None:
        times = [record.timing.mono_ns for record in self.records]
        if times != sorted(times):
            raise ValueError(f"{path.name}: records are not in time order")
        path.parent.mkdir(parents=True, exist_ok=True)
        journal = FrozenJournalSnapshot(self.records)
        export_debug_bundle(types.SimpleNamespace(journal=journal), path, overwrite=True)
        print(f"  wrote {path}")

    # ── Groups of records that EasyCat always writes together ──────

    def providers(self, **names: str) -> None:
        unknown = {"model": "unknown", "api_version": "unknown", "sdk_version": "unknown"}
        roles = {role: {"provider": name, **unknown} for role, name in names.items()}
        self.add(0, "provider_versions", **roles)

    def state(self, ms: float, turn: str, before: str, after: str, reason: str) -> None:
        self.add(ms, "turn_state_changed", turn, **{"from": before, "to": after, "reason": reason})

    def user_speaks(
        self,
        turn: str,
        start_ms: float,
        stop_ms: float,
        *,
        bytes_at_stt: int | None = None,
        interrupts: str | None = None,
        heard: str = "",
    ) -> None:
        """From "VAD heard a voice" to "VAD heard silence, STT please transcribe".

        ``interrupts`` is the turn whose reply this speech stops, and ``heard`` the part of
        that reply which had been played.
        """
        self.add(start_ms, "vad_start_speaking", interrupts)
        if interrupts is None:
            self.state(start_ms, turn, "idle", "user_speaking", "vad_speech_start")
            self.add(start_ms + 1, "turn_started", turn)
        else:
            self.state(start_ms, turn, "bot_speaking", "user_speaking", "barge_in")
            self.add(start_ms + 1, "turn_started", turn)
            self.add(start_ms + 1, "interruption", interrupts)
            self.add(
                start_ms + 2,
                "assistant_interruption_notified",
                interrupts,
                source="streaming_turn_cancelled",
                mode="truncate",
                text_spoken=heard,
                notified=True,
            )
        if bytes_at_stt is None:  # 16 kHz, one channel, 16 bits: 32 bytes per millisecond
            bytes_at_stt = int(PRE_ROLL_MS + stop_ms - start_ms) * 32
        self.state(stop_ms, turn, "user_speaking", "user_paused", "vad_silence")
        self.add(stop_ms, "vad_stop_speaking", turn)
        segment = {"segment_index": 1, "transcript_text": ""}
        self.add(
            stop_ms,
            "stt_segment_commit_requested",
            turn,
            **segment,
            pending_commit_bytes=bytes_at_stt,
        )
        self.add(stop_ms, "stt_segment_commit_result", turn, **segment, committed=True)

    def transcript(self, turn: str, ms: float, text: str) -> None:
        self.add(
            ms,
            "stt_segment_final",
            turn,
            segment_index=1 if text else 0,
            text=text,
            track=None,
            transcript_text=text,
        )
        self.add(ms, "stt_final", turn, text=text)

    def turn_ends(self, turn: str, ms: float, reason: str) -> None:
        self.state(ms, turn, "user_paused", "processing", reason)
        self.add(ms, "turn_ended", turn)

    def agent_starts(self, turn: str, ms: float) -> None:
        self.add(ms, "agent_request_started", turn)
        self.add(ms, "stage_start", turn, stage="agent")

    def agent_writes(
        self,
        turn: str,
        ms: float,
        sentence: str,
        *,
        first: bool = False,
        first_word_ms: float | None = None,
    ) -> None:
        """The agent has finished a sentence and EasyCat hands it to TTS."""
        text = sentence + " "
        streamed = [(ms, text)]
        if first_word_ms is not None:
            word, rest = text.split(" ", 1)
            streamed = [(first_word_ms, word + " "), (ms, rest)]
        for when, piece in streamed:
            self.add(when, "agent_delta", turn, stage="agent", type="TEXT_DELTA", text=piece)
        self.add(
            ms + 1,
            "tts_payload_prepared",
            turn,
            is_streaming=True,
            is_final=False,
            changed=False,
            original_text=text,
            original_format="plain",
            prepared_text=text,
            prepared_format="plain",
            processors=[],
            ssml_downgraded=False,
        )
        if first:
            self.state(ms + 1, turn, "processing", "bot_speaking", "bot_started")
            self.add(ms + 1, "bot_started_speaking", turn)

    def agent_finishes(self, turn: str, ms: float, text: str) -> None:
        self.add(ms, "stage_complete", turn, stage="agent")
        self.add(ms, "agent_final", turn, text=text)

    def tts_makes(self, turn: str, ms: float, chunks: int, *, every_ms: float = 40) -> float:
        """Audio arrives from TTS. Returns when the last chunk arrived."""
        for index in range(chunks):
            self.add(
                ms + index * every_ms,
                "tts_audio",
                turn,
                audio_bytes=CHUNK_MS * 32,
                duration_ms=float(CHUNK_MS),
                sample_rate=16_000,
                channels=1,
                sample_width=2,
                encoding="pcm",
                bypass_gate=False,
            )
        return ms + (chunks - 1) * every_ms

    def reply_was_heard(self, turn: str, ms: float, *, latency_ms: float) -> None:
        """The last sound has been played. ``latency_ms``: from the turn's end to the first."""
        self.state(ms, turn, "bot_speaking", "idle", "bot_done")
        self.add(ms, "bot_stopped_speaking", turn)
        span = {"from": "turn_ended", "to": "first_tts_audio"}
        self.add(ms, "turn_total_latency_ms", turn, value=float(latency_ms), **span)


def build_bug_01_empty_final(output_root: Path = HERE) -> None:
    """The bot ignores the caller's first question and answers the second.

    Root cause (in solutions.md): the STT adapter was still connecting during turn 1
    and dropped every frame it was given. ``pending_commit_bytes`` is 0 in turn 1.
    """
    r = Recording("ch11-bug01")
    first, second = "ch11-bug01-turn-1", "ch11-bug01-turn-2"
    r.providers(
        stt="acme-stt",
        tts="openai",
        vad="silero",
        noise_reducer="rnnoise",
        echo_canceller="livekit",
        transport="websocket",
    )
    r.user_speaks(first, 2_000, 3_100, bytes_at_stt=0)
    r.transcript(first, 3_280, "")
    r.turn_ends(first, 3_600, "silence_timeout")
    # Nothing more for turn 1: with no text there is no agent request and no audio.

    r.user_speaks(second, 6_500, 7_600)
    r.transcript(second, 7_780, "What time is it?")
    r.turn_ends(second, 7_800, "punctuated_silence_timeout")
    r.agent_starts(second, 7_801)
    r.agent_writes(second, 8_200, "It is ten past three.", first=True)
    r.agent_finishes(second, 8_205, "It is ten past three. ")
    r.tts_makes(second, 8_360, chunks=7)
    r.reply_was_heard(second, 8_360 + 7 * CHUNK_MS, latency_ms=560)
    r.save(output_root / "bundles" / "bug_01_empty_final.bundle")


def build_bug_02_tts_stutter(output_root: Path = HERE) -> None:
    """The bot says two words, goes silent for 2.7 seconds, and carries on.

    Root cause: the TTS socket dropped after sentence 1 and needed three attempts to
    come back. The ``ws_reconnect_*`` records have no turn id.
    """
    r = Recording("ch11-bug02")
    turn = "ch11-bug02-turn-1"
    r.providers(
        stt="openai-realtime",
        tts="cartesia",
        vad="silero",
        noise_reducer="rnnoise",
        echo_canceller="livekit",
        transport="websocket",
    )
    sentences = [
        "Good question.",
        "Rome grew from a small town on the Tiber into an empire.",
        "It lasted for centuries.",
    ]
    r.user_speaks(turn, 2_000, 3_300)
    r.transcript(turn, 3_480, "Tell me about Rome.")
    r.turn_ends(turn, 3_500, "punctuated_silence_timeout")
    r.agent_starts(turn, 3_501)
    r.agent_writes(turn, 3_950, sentences[0], first=True)
    r.tts_makes(turn, 4_100, chunks=2)
    r.agent_writes(turn, 4_150, sentences[1])
    r.tts_makes(turn, 4_180, chunks=3)  # sentence 1 is 1.0 s long and ends here
    r.add(4_310, "ws_reconnect_attempt", provider="cartesia_tts", attempt=1)
    r.agent_writes(turn, 4_330, sentences[2])
    r.agent_finishes(turn, 4_335, " ".join(sentences) + " ")
    r.add(5_420, "ws_reconnect_attempt", provider="cartesia_tts", attempt=2)
    r.add(7_480, "ws_reconnect_attempt", provider="cartesia_tts", attempt=3)
    r.add(7_640, "ws_reconnect_success", provider="cartesia_tts")
    last = r.tts_makes(turn, 7_800, chunks=17)
    r.tts_makes(turn, last + 130, chunks=7)
    r.reply_was_heard(turn, 7_800 + 24 * CHUNK_MS, latency_ms=600)
    r.save(output_root / "bundles" / "bug_02_tts_stutter.bundle")


def build_bug_03_ghost_interruption(output_root: Path = HERE) -> None:
    """The bot stops after a few words, again and again. The caller said nothing.

    Root cause: the bot plays through a loudspeaker and hears itself. Echo
    cancellation is a passthrough, so its own voice counts as a barge-in, and its own
    words come back as the caller's next transcript.
    """
    r = Recording("ch11-bug03")
    turns = [f"ch11-bug03-turn-{n}" for n in (1, 2, 3)]
    r.providers(
        stt="openai-realtime",
        tts="openai",
        vad="silero",
        noise_reducer="rnnoise",
        echo_canceller="passthrough",
        transport="local",
    )
    r.user_speaks(turns[0], 2_000, 3_000)
    r.transcript(turns[0], 3_180, "What time is it?")
    r.turn_ends(turns[0], 3_200, "punctuated_silence_timeout")
    r.agent_starts(turns[0], 3_201)
    reply = "It is ten past three in the afternoon."
    r.agent_writes(turns[0], 3_600, reply, first=True)
    r.tts_makes(turns[0], 3_750, chunks=10, every_ms=60)

    heard = heard_part(reply, 4_310 - 3_750)
    r.user_speaks(turns[1], 4_310, 4_490, interrupts=turns[0], heard=heard)
    r.transcript(turns[1], 4_670, "it is ten")
    r.turn_ends(turns[1], 4_990, "silence_timeout")
    r.agent_starts(turns[1], 4_991)
    reply = "Yes, ten past three, almost time for tea."
    r.agent_writes(turns[1], 5_400, reply, first=True)
    r.tts_makes(turns[1], 5_550, chunks=11, every_ms=60)

    heard = heard_part(reply, 6_170 - 5_550)
    r.user_speaks(turns[2], 6_170, 6_350, interrupts=turns[1], heard=heard)
    r.transcript(turns[2], 6_530, "yes ten past")
    r.turn_ends(turns[2], 6_850, "silence_timeout")
    r.agent_starts(turns[2], 6_851)  # and here the caller hung up
    r.save(output_root / "bundles" / "bug_03_ghost_interruption.bundle")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-root",
        type=Path,
        default=HERE,
        help="Chapter-shaped output root containing bundles/ (default: this chapter).",
    )
    args = parser.parse_args(argv)

    print("Building planted-bug bundles...")
    build_bug_01_empty_final(args.output_root)
    build_bug_02_tts_stutter(args.output_root)
    build_bug_03_ghost_interruption(args.output_root)


if __name__ == "__main__":
    main()
