"""Keep chapter 9's account of written, sent and heard text honest."""

from __future__ import annotations

import asyncio
import json
import sys
import types
from pathlib import Path

import pytest

from easycat.transports.local import LocalTransport, LocalTransportConfig
from tests.teaching import _script_runner as script_runner
from tests.teaching._lessons import load_script

ROOT = Path(__file__).resolve().parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "09-interruption"


class FakeJournal:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    def append(self, **row) -> None:
        self.rows.append(row)


class FakeTTS:
    """Yields the given pieces of audio for every sentence."""

    def __init__(self, chapter, *pieces: bytes) -> None:
        self.chapter = chapter
        self.pieces = pieces
        self.cancelled = False

    async def synthesize(self, _payload):
        for data in self.pieces:
            yield types.SimpleNamespace(
                type=self.chapter.TTSEventType.AUDIO,
                audio=self.chapter.AudioChunk(data=data, format=self.chapter.PCM16_MONO_24K),
            )

    async def cancel(self) -> None:
        self.cancelled = True


async def drain(chapter, tts, transport, token, *sentences: str):
    queue: asyncio.Queue = asyncio.Queue()
    for sentence in (*sentences, None):
        await queue.put(sentence)
    ledger, journal = chapter.TurnLedger(), FakeJournal()
    await chapter.drain_to_speaker(tts, transport, queue, token, ledger, journal)
    return ledger, journal


async def test_rejected_audio_does_not_enter_heard_text_estimate() -> None:
    chapter = load_script(CHAPTER / "estimate.py")

    class Transport:
        results = iter((False, True))

        def pending_playout_ms(self) -> float:
            return 0.0

        async def send_audio(self, _chunk) -> bool:
            return next(self.results)

    ledger, journal = await drain(
        chapter,
        FakeTTS(chapter, b"rejected", b"accepted"),
        Transport(),
        chapter.CancelToken(),
        "hello world",
    )

    assert ledger.bytes_accepted == len(b"accepted")
    (row,) = journal.rows
    assert row["name"] == "stage.tts.execute"
    assert row["data"]["bytes_accepted_so_far"] == len(b"accepted")


async def test_cancellation_stops_the_sentence_and_the_voice() -> None:
    chapter = load_script(CHAPTER / "estimate.py")
    token = chapter.CancelToken()

    class Transport:
        calls = 0

        def pending_playout_ms(self) -> float:
            return 0.0

        async def send_audio(self, _chunk) -> bool:
            self.calls += 1
            token.cancel()
            return True

    transport = Transport()
    tts = FakeTTS(chapter, bytes(960), bytes(960), bytes(960))
    ledger, _ = await drain(chapter, tts, transport, token, "hello world", "never spoken")

    assert transport.calls == 1
    assert tts.cancelled
    assert [sentence.text for sentence in ledger.sentences] == ["hello world"]
    assert ledger.bytes_accepted == 960
    assert not ledger.sentences[0].finished


async def test_a_long_reply_reaches_the_speaker_whole(monkeypatch) -> None:
    """Thirty seconds of audio into a transport that keeps ten."""
    chapter = load_script(CHAPTER / "estimate.py")
    monkeypatch.setattr(chapter, "PLAYOUT_POLL_S", 0)
    transport = LocalTransport(
        LocalTransportConfig(audio_format=chapter.PCM16_MONO_24K, output_preroll_frames=0)
    )
    transport._connected = True
    capacity_ms = transport._out_queue.maxsize * 20
    assert chapter.MAX_QUEUED_MS < capacity_ms < 30_000
    played = 0

    async def play() -> None:
        nonlocal played
        while True:
            while not transport._out_queue.empty():
                played += len(transport._out_queue.get_nowait().chunk.data)
                await asyncio.sleep(0)
            await asyncio.sleep(0)

    speaker = asyncio.create_task(play())
    hundred_ms = bytes(chapter.BYTES_PER_SECOND // 10)
    try:
        ledger, _ = await asyncio.wait_for(
            drain(
                chapter,
                FakeTTS(chapter, *[hundred_ms] * 100),
                transport,
                chapter.CancelToken(),
                "one",
                "two",
                "three",
            ),
            timeout=30,
        )
        while transport.pending_playout_ms() > 0:  # noqa: ASYNC110
            await asyncio.sleep(0)
    finally:
        speaker.cancel()

    assert ledger.bytes_accepted == played == 30 * chapter.BYTES_PER_SECOND
    assert ledger.heard_text() == "one two three"


def sentence(chapter, text: str, seconds: float, *, finished: bool):
    size = int(seconds * chapter.BYTES_PER_SECOND)
    return chapter.SpokenSentence(text, audio_bytes=size, finished=finished)


def test_heard_text_subtracts_the_queue_and_goes_sentence_by_sentence() -> None:
    chapter = load_script(CHAPTER / "estimate.py")
    second = chapter.BYTES_PER_SECOND
    # A slow voice: far fewer characters per second than the guess of 15.
    ledger = chapter.TurnLedger(
        [
            sentence(chapter, "One two three four.", 4.0, finished=True),
            sentence(chapter, "Five six seven eight.", 4.0, finished=True),
        ]
    )

    assert ledger.bytes_accepted == 8 * second
    assert ledger.heard_text() == "One two three four. Five six seven eight."
    assert ledger.heard_text(unplayed_bytes=2 * second) == "One two three four. Five six"
    assert ledger.heard_text(unplayed_bytes=4 * second) == "One two three four."
    assert ledger.heard_text(unplayed_bytes=8 * second) == ""


def test_heard_text_guesses_the_length_of_an_unfinished_sentence() -> None:
    chapter = load_script(CHAPTER / "estimate.py")
    text = "A sentence of forty five characters, exactly."
    assert len(text) == 45  # three seconds at the guessed rate
    ledger = chapter.TurnLedger([sentence(chapter, text, 2.0, finished=False)])

    # Two of three seconds were sent, one is still queued: a third was heard.
    assert ledger.heard_text(unplayed_bytes=chapter.BYTES_PER_SECOND) == "A sentence of"


def test_a_sentence_without_audio_was_not_heard() -> None:
    chapter = load_script(CHAPTER / "estimate.py")
    ledger = chapter.TurnLedger(
        [
            sentence(chapter, "The voice failed here.", 0.0, finished=True),
            sentence(chapter, "This one played.", 1.0, finished=True),
        ]
    )
    assert ledger.heard_text() == "This one played."


@pytest.mark.parametrize(
    ("share", "expected"),
    [(0.0, ""), (0.2, ""), (0.5, "Hello"), (0.95, "Hello wide"), (1.0, "Hello wide world")],
)
def test_the_cut_falls_between_words(share: float, expected: str) -> None:
    assert load_script(CHAPTER / "estimate.py").cut_at_word("Hello wide world", share) == expected


def test_heard_probe_prints_the_example_from_the_chapter() -> None:
    completed = script_runner.run(
        [sys.executable, str(CHAPTER / "heard_probe.py")],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    result = json.loads(completed.stdout)

    assert result["sound_played_s"] == 4.0
    assert result["sound_waiting_s"] == 2.0
    assert result["estimate"] == result["text_heard"]
    assert len(result["text_heard"]) < len(result["text_sent"]) < len(result["text_written"])
    assert result["text_written"].startswith(result["text_sent"])
    readme = (CHAPTER / "README.md").read_text(encoding="utf-8")
    assert result["text_heard"] in readme
    assert result["text_sent"] in readme


def test_estimate_stays_within_a_word_or_two_of_the_truth() -> None:
    probe = load_script(CHAPTER / "heard_probe.py")

    for tenths in range(1, 250, 7):
        result = probe.interrupt_at(tenths * 100)
        words_off = abs(len(result["estimate"].split()) - len(result["text_heard"].split()))
        assert words_off <= 2, result
        sent_too_much = len(result["text_sent"].split()) - len(result["text_heard"].split())
        assert sent_too_much >= words_off


async def test_next_request_carries_the_whole_reply_or_only_what_was_heard(
    monkeypatch, capsys
) -> None:
    probe = load_script(CHAPTER / "next_turn_probe.py")
    monkeypatch.setattr(probe, "INTERRUPT_AFTER_MS", 1_500)

    after_cancel, after_estimate = await asyncio.gather(
        probe.second_request(probe.cancel), probe.second_request(probe.estimate)
    )

    for messages in (after_cancel, after_estimate):
        assert [message["role"] for message in messages] == ["system", "user", "assistant", "user"]
        assert [messages[1]["content"], messages[3]["content"]] == probe.USER_SAYS
    written = " ".join(probe.REPLY)
    heard = after_estimate[2]["content"]
    assert after_cancel[2]["content"].strip() == written
    assert heard.endswith("...")
    assert written.startswith(heard.removesuffix("..."))
    assert len(heard) < len(probe.REPLY[0])
