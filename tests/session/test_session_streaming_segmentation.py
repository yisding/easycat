"""Streaming segmentation and interruption-estimation helper tests."""

from __future__ import annotations

import pytest

from easycat.cancel import CancelToken
from easycat.session._turn_context import TURN_AUDIO_LOG_MAXLEN, TurnContext
from easycat.session.interruption import (
    TtsChunk,
    _all_tts_audio_delivered,
    _audio_bytes_acknowledged,
    _audio_bytes_likely_heard,
    _audio_bytes_likely_heard_hybrid,
    _cleanup_estimation_text,
    _estimate_text_spoken,
    _text_for_estimation_timeline,
    estimate_and_notify_interruption,
)
from easycat.text.sentences import (
    _split_first_phrase,
    split_at_sentence_boundaries,
    split_first_clause,
)
from easycat.tts.input import TTSInput


def test_streaming_trigger_chars_superset_of_segmenter_terminators():
    """Every sentence-segmenter terminal punctuation char must be a trigger.

    If the segmenter would close a sentence on a character the streaming
    throttle does not treat as a trigger, that sentence stalls until the
    final flush.  Keep ``_STREAMING_SENTENCE_TRIGGER_CHARS`` a strict
    superset of the segmenter's terminal punctuation (it additionally
    carries ``\\n``/``\\r``)."""
    from easycat.session._streaming import _STREAMING_SENTENCE_TRIGGER_CHARS
    from easycat.text.sentences import _SENTENCE_SEGMENTER

    # The attribute name below is defined by the sentencesplit library.
    terminators = set(_SENTENCE_SEGMENTER.language_module.Punctuations)  # codespell:ignore
    assert terminators  # guard against an empty/renamed segmenter attribute
    missing = terminators - _STREAMING_SENTENCE_TRIGGER_CHARS
    assert not missing, f"trigger set missing segmenter terminators: {sorted(missing)}"
    # The fullwidth full stop U+FF0E is one of those terminators specifically.
    assert "．" in _STREAMING_SENTENCE_TRIGGER_CHARS


def test_split_no_boundary():
    ready, remaining = split_at_sentence_boundaries("hello world")
    assert ready == ""
    assert remaining == "hello world"


def test_split_single_sentence():
    # Lookahead sees the trailing period as a stable boundary, so the single
    # complete sentence is emitted rather than buffered until the LLM
    # finishes.
    ready, remaining = split_at_sentence_boundaries("Hello world. ")
    assert ready == "Hello world. "
    assert remaining == ""


def test_split_multiple_sentences():
    text = "Hello. How are you? Fine"
    ready, remaining = split_at_sentence_boundaries(text)
    # Should split at last boundary (after "you? ")
    assert "Hello" in ready
    assert "How are you" in ready
    assert remaining == "Fine"


def test_split_incomplete_sentence():
    ready, remaining = split_at_sentence_boundaries("Hello world. How are")
    assert "Hello world" in ready
    assert remaining == "How are"


def test_split_abbreviation_sentence():
    text = "Dr. Smith went home. Next"
    ready, remaining = split_at_sentence_boundaries(text)
    assert ready.strip() == "Dr. Smith went home."
    assert remaining == "Next"


def test_split_trailing_abbreviation():
    ready, remaining = split_at_sentence_boundaries("Nice to meet you Mr. ")
    assert ready == ""
    assert remaining == "Nice to meet you Mr. "


def test_split_newline_sentence():
    text = "Hello world!\nHow are you"
    ready, remaining = split_at_sentence_boundaries(text)
    assert ready.strip() == "Hello world!"
    assert remaining == "How are you"


def test_split_spanish_sentence():
    text = "Hola mundo. ¿Cómo estás? Bien"
    ready, remaining = split_at_sentence_boundaries(text)
    assert "Hola mundo." in ready
    assert "¿Cómo estás?" in ready
    assert remaining == "Bien"


def test_split_chinese_sentence():
    text = "你好。今天天气不错。继续"
    ready, remaining = split_at_sentence_boundaries(text)
    assert ready == "你好。今天天气不错。"
    assert remaining == "继续"


def test_split_no_punctuation():
    ready, remaining = split_at_sentence_boundaries("Hello world")
    assert ready == ""
    assert remaining == "Hello world"


def test_split_only_whitespace():
    ready, remaining = split_at_sentence_boundaries("   ")
    assert ready == ""
    assert remaining == "   "


def test_split_first_clause_empty_inputs():
    assert split_first_clause("") == ("", "")
    assert split_first_clause("   ") == ("", "   ")


def test_split_first_clause_emits_clause_at_comma():
    # A comma after a sufficiently long clause ships that clause early —
    # before the full sentence terminator arrives.
    ready, remaining = split_first_clause(
        "Let me look into that for you, and I will report back soon."
    )
    assert ready == "Let me look into that for you, "
    assert remaining == "and I will report back soon."


def test_split_first_clause_skips_decimal_point() -> None:
    ready, remaining = split_first_clause("The estimate is 3.5 seconds, then continue.")
    assert ready == "The estimate is 3.5 seconds, "
    assert remaining == "then continue."


def test_split_first_clause_skips_url_scheme_colon() -> None:
    ready, remaining = split_first_clause("Visit https://example.com now, then continue.")
    assert ready == "Visit https://example.com now, "
    assert remaining == "then continue."


def test_split_first_clause_holds_url_scheme_colon_for_lookahead() -> None:
    ready, remaining = split_first_clause("Visit https:")
    assert ready == ""
    assert remaining == "Visit https:"


def test_split_first_clause_splits_after_complete_url_at_comma() -> None:
    ready, remaining = split_first_clause("Visit https://example.com, then continue.")
    assert ready == "Visit https://example.com, "
    assert remaining == "then continue."


def test_split_first_clause_skips_wrapped_url_scheme_colon() -> None:
    ready, remaining = split_first_clause("Visit (https://example.com) now, then continue.")
    assert ready == "Visit (https://example.com) now, "
    assert remaining == "then continue."


def test_split_first_clause_holds_wrapped_url_scheme_colon_for_lookahead() -> None:
    ready, remaining = split_first_clause("Visit [https:")
    assert ready == ""
    assert remaining == "Visit [https:"


def test_split_first_clause_skips_time_colon() -> None:
    ready, remaining = split_first_clause("The meeting starts at 10:30, then continue.")
    assert ready == "The meeting starts at 10:30, "
    assert remaining == "then continue."


def test_split_first_clause_holds_trailing_numeric_period_for_lookahead() -> None:
    ready, remaining = split_first_clause("The estimate is 3.")
    assert ready == ""
    assert remaining == "The estimate is 3."


def test_split_first_clause_holds_trailing_numeric_comma_for_lookahead() -> None:
    # A digit-preceded comma at the end of the buffer may still be a
    # thousands separator ("1," then "234"), so it is held like a decimal
    # point rather than treated as a clause boundary.
    ready, remaining = split_first_clause("The total is 1,")
    assert ready == ""
    assert remaining == "The total is 1,"


def test_split_first_clause_skips_short_opener_fragment():
    # "Sure," is too short to ship on its own; the split falls through to the
    # sentence terminator instead of emitting a clipped fragment.
    ready, remaining = split_first_clause("Sure, let me check that for you.")
    assert ready == "Sure, let me check that for you."
    assert remaining == ""


def test_split_first_clause_short_opener_alone_waits():
    # A short opener with no later boundary is not shipped at all; the caller
    # keeps buffering until a real boundary (or the final flush) arrives.
    ready, remaining = split_first_clause("Sure, ")
    assert ready == ""
    assert remaining == "Sure, "


def test_split_first_clause_handles_semicolon_and_colon():
    ready, remaining = split_first_clause("Here is the plan; we start now.")
    assert ready == "Here is the plan; "
    assert remaining == "we start now."

    ready, remaining = split_first_clause("Two options are available: A and B.")
    assert ready == "Two options are available: "
    assert remaining == "A and B."


def test_split_first_clause_does_not_split_bare_domain() -> None:
    # Regression test for a bug: _is_url_separator only recognizes a URL
    # when the token contains "://", so a scheme-less host like
    # "example.com" is not protected and its "." is treated as an
    # ordinary clause terminator, splitting the domain in half. This
    # cuts the first TTS payload mid-hostname ("Go to example." / "com
    # for more info, thanks"), producing an audible, mispronounced split
    # on the very first thing spoken in the turn.
    ready, remaining = split_first_clause("Go to example.com for more info, thanks")
    assert ready == "Go to example.com for more info, "
    assert remaining == "thanks"


def test_split_first_clause_does_not_split_email_address() -> None:
    # Regression test for a bug: an email address contains no "://" either,
    # so the same gap in _is_url_separator splits it mid-address instead of
    # holding it for the next clause boundary.
    ready, remaining = split_first_clause("My email is john@example.com, thanks")
    assert ready == "My email is john@example.com, "
    assert remaining == "thanks"


@pytest.mark.parametrize(
    ("text", "ready", "remaining"),
    [
        (
            "The server runs on localhost:8080, so open that page.",
            "The server runs on localhost:8080, ",
            "so open that page.",
        ),
        (
            "Please open example.com:8080 in your browser, then continue.",
            "Please open example.com:8080 in your browser, ",
            "then continue.",
        ),
        (
            "Connect to db.internal:5432 with the client, then log in.",
            "Connect to db.internal:5432 with the client, ",
            "then log in.",
        ),
    ],
)
def test_split_first_clause_does_not_split_host_port(
    text: str, ready: str, remaining: str
) -> None:
    # A ":" between a hostname and its port has no whitespace after it and is
    # not a clause boundary.  The dots of the hostname and a digit:digit time
    # colon are already protected; the letter-preceded port colon is not.
    assert split_first_clause(text) == (ready, remaining)


@pytest.mark.parametrize(
    ("text", "ready", "remaining"),
    [
        (
            "Pull the image nginx:latest, then run it.",
            "Pull the image nginx:latest, ",
            "then run it.",
        ),
        ("The type is std::vector here, ok.", "The type is std::vector here, ", "ok."),
        ("The pattern foo,bar is used, yes.", "The pattern foo,bar is used, ", "yes."),
        ("The answer is simple: yes, of course.", "The answer is simple: ", "yes, of course."),
        ("Two options are available:", "Two options are available:", ""),
    ],
)
def test_split_first_clause_ignores_in_token_clause_punctuation(
    text: str, ready: str, remaining: str
) -> None:
    # ",", ";" and ":" end a clause only before whitespace, a closer or the
    # end of the buffer; directly before another ASCII character they are
    # part of a token.
    assert split_first_clause(text) == (ready, remaining)


def test_split_first_clause_holds_trailing_host_colon_for_lookahead() -> None:
    # A delta can stop at the port colon; the port is still to come.
    assert split_first_clause("The server runs on localhost:") == (
        "",
        "The server runs on localhost:",
    )
    assert split_first_clause("Please open example.com:") == ("", "Please open example.com:")


@pytest.mark.parametrize(
    ("text", "ready", "remaining"),
    [
        (
            "Please visit example.com. Then continue here.",
            "Please visit example.com. ",
            "Then continue here.",
        ),
        (
            "Please visit www.example.com, it is helpful",
            "Please visit www.example.com, ",
            "it is helpful",
        ),
        (
            "Mail me at john.doe@example.com. Thanks a lot!",
            "Mail me at john.doe@example.com. ",
            "Thanks a lot!",
        ),
    ],
)
def test_split_first_clause_keeps_sentence_final_domains_and_emails_whole(
    text: str, ready: str, remaining: str
) -> None:
    # The sentence-ending "." after a hostname or email must not stop the
    # token from being recognized, or the split lands inside the token.
    assert split_first_clause(text) == (ready, remaining)


def test_split_first_clause_splits_after_wrapped_sentence_final_domain() -> None:
    # The sentence-ending "." inside "(example.com.)" is trailing punctuation,
    # not part of the domain, so it is still a clause boundary, and the
    # closing ")" stays with the clause it closes.
    ready, remaining = split_first_clause("Please visit (example.com.) Then continue, thanks")
    assert ready == "Please visit (example.com.) "
    assert remaining == "Then continue, thanks"


@pytest.mark.parametrize(
    ("text", "ready", "remaining"),
    [
        (
            '"Hello there my friend." More text here.',
            '"Hello there my friend." ',
            "More text here.",
        ),
        (
            "Please (see the docs here.) Next thing.",
            "Please (see the docs here.) ",
            "Next thing.",
        ),
        (
            "\u201cThat sounds great to me,\u201d she said.",
            "\u201cThat sounds great to me,\u201d ",
            "she said.",
        ),
    ],
)
def test_split_first_clause_keeps_closing_punctuation_with_clause(
    text: str, ready: str, remaining: str
) -> None:
    """Closing quotes/brackets after a boundary ship with the first clause.

    Regression: the first payload ended at the terminator and the next one
    started with the detached closer (``'"Hello."'`` / ``'" More'``).
    """
    assert split_first_clause(text) == (ready, remaining)


def test_split_at_sentence_boundaries_keeps_detached_closer_with_sentence() -> None:
    # The segmenter can hold a closing quote with the uncertain tail; it
    # belongs to the sentence before it, as in ``split_first_clause``.
    assert split_at_sentence_boundaries('Hi." Then') == ('Hi." ', "Then")
    assert split_at_sentence_boundaries('First one. "Second one." More') == (
        'First one. "Second one." ',
        "More",
    )


@pytest.mark.parametrize(
    ("text", "ready", "remaining"),
    [
        (
            "This is a known fact.[1] Next sentence.",
            "This is a known fact.[1] ",
            "Next sentence.",
        ),
        (
            "This is a known fact.[12] Next sentence.",
            "This is a known fact.[12] ",
            "Next sentence.",
        ),
        (
            "This is a known fact.[^1] Next sentence.",
            "This is a known fact.[^1] ",
            "Next sentence.",
        ),
        ("This is a known fact.[1]", "This is a known fact.[1]", ""),
    ],
)
def test_split_first_clause_keeps_attached_citation_with_sentence(
    text: str, ready: str, remaining: str
) -> None:
    """A citation glued to a sentence end does not delay or detach.

    Regression: the segmenter keeps ``[1]`` in the sentence, so the
    terminator was rejected and the first payload waited for the next
    sentence end; ``[^1]`` was instead split off into the next payload.
    """
    assert split_first_clause(text) == (ready, remaining)


def test_split_at_sentence_boundaries_keeps_attached_citation_with_sentence() -> None:
    assert split_at_sentence_boundaries("First one. Second fact.[^1] Next") == (
        "First one. Second fact.[^1] ",
        "Next",
    )


@pytest.mark.parametrize(
    "text",
    [
        "I spoke with Dr. Smith about your results today.",
        "We stock many tools e.g. hammers and saws.",
        "The economy of the U.S. is growing quickly now.",
        "Meet me tomorrow at 10 a.m. in the main lobby.",
        "Please call Mrs. Johnson back tomorrow morning.",
    ],
)
def test_split_first_clause_does_not_split_inside_abbreviation(text: str) -> None:
    """Abbreviation periods are not first-clause boundaries.

    Regression: every ``.`` past the minimum length was treated as a clause
    terminator, so the first TTS payload was cut mid-abbreviation
    ("I spoke with Dr. " / "We stock many tools e."), unlike
    ``split_at_sentence_boundaries`` which keeps these sentences whole.
    """
    assert split_first_clause(text) == (text, "")


def test_split_first_clause_still_splits_at_real_sentence_end() -> None:
    ready, remaining = split_first_clause("Your appointment is confirmed. See you then.")
    assert ready == "Your appointment is confirmed. "
    assert remaining == "See you then."

    ready, remaining = split_first_clause("Call me at 5 p.m. Then we talk.")
    assert ready == "Call me at 5 p.m. "
    assert remaining == "Then we talk."


def test_split_first_clause_ships_complete_sentence_without_lookahead() -> None:
    # A genuine sentence end at the end of the buffer still ships at once,
    # so time-to-first-audio does not wait for the next delta.
    text = "I spoke with you about it today."
    assert split_first_clause(text) == (text, "")


@pytest.mark.parametrize(
    "text",
    ["I spoke with Dr.", "I spoke with Dr. ", "We stock many tools e.g."],
)
def test_split_first_clause_holds_trailing_abbreviation_for_lookahead(text: str) -> None:
    """A buffer ending in an abbreviation waits for the next delta."""
    assert split_first_clause(text) == ("", text)


@pytest.mark.parametrize(
    "text",
    ["We stock many tools e.", "We stock many tools e. ", "Meet me tomorrow at 10 a."],
)
def test_split_first_clause_holds_trailing_single_letter_period(text: str) -> None:
    """A buffer ending in "<letter>." may be mid-abbreviation ("e." + "g.").

    The segmenter reports a finished sentence there, so the hold is ours: wait
    for the next delta (or the end-of-stream flush) before shipping it.
    """
    assert split_first_clause(text) == ("", text)


def test_split_first_clause_releases_single_letter_period_once_text_follows() -> None:
    # Once a later character arrives the segmenter decides as usual, so a real
    # sentence ending in a one-letter word still ships at that boundary.
    assert split_first_clause("I chose option a. Then") == ("I chose option a. ", "Then")


def test_split_at_sentence_boundaries_holds_trailing_single_letter_period() -> None:
    text = "Hello there. We stock many tools e."
    assert split_at_sentence_boundaries(text) == ("Hello there. ", "We stock many tools e.")
    assert split_at_sentence_boundaries("We stock many tools e.") == ("", "We stock many tools e.")


def test_split_first_clause_still_splits_at_comma_before_abbreviation() -> None:
    ready, remaining = split_first_clause("Hello there, Mrs. Jones.")
    assert ready == "Hello there, "
    assert remaining == "Mrs. Jones."


def _stream_buffer(strip_md: bool):
    import asyncio

    from easycat.session._streaming import _SentenceStreamBuffer

    tts_queue: asyncio.Queue[TTSInput | None] = asyncio.Queue()
    buffer = _SentenceStreamBuffer(
        tts_queue=tts_queue,
        prepare_tts_payload=lambda text, **_: TTSInput(text=text),
        strip_md=strip_md,
    )
    return buffer, tts_queue


def _drain(tts_queue) -> list[str]:
    payloads = []
    while not tts_queue.empty():
        item = tts_queue.get_nowait()
        assert item is not None
        payloads.append(item.text)
    return payloads


async def test_plain_stream_skips_segmenter_without_possible_boundary(monkeypatch) -> None:
    """Terminator-free pending text must not be re-segmented on every delta."""
    from easycat.session import _streaming

    calls = 0
    real_split = _streaming.split_at_sentence_boundaries

    def counting_split(text: str) -> tuple[str, str]:
        nonlocal calls
        calls += 1
        return real_split(text)

    monkeypatch.setattr(_streaming, "split_at_sentence_boundaries", counting_split)
    buffer, tts_queue = _stream_buffer(strip_md=False)
    text = "word " * 400 + "."
    for i in range(0, len(text), 4):
        await buffer.add_delta(text[i : i + 4])
    await buffer.flush()

    assert calls <= 3
    assert "".join(_drain(tts_queue)) == text


@pytest.mark.parametrize("step", [1, 2, 3, 5])
@pytest.mark.parametrize(
    "text",
    [
        "Dr. Smith arrived. Then left.",
        "It costs 3.5 dollars. Ok.",
        "We stock tools e.g. hammers. Done.",
        "Well, here is the first clause and more. Next.",
        "hello … ok; http://a.b/c v1.2.3 ",
        "See foo@bar.com now. Bye.",
        "今日は良い天気です。明日も晴れます。",
        "this is a long unpunctuated opener that keeps going well past the bound and on",
    ],
)
async def test_plain_stream_prefilter_matches_unfiltered_split(
    monkeypatch, text: str, step: int
) -> None:
    from easycat.session._streaming import _SentenceStreamBuffer

    async def stream(buffer) -> None:
        for i in range(0, len(text), step):
            await buffer.add_delta(text[i : i + step])
        await buffer.flush()

    filtered, filtered_queue = _stream_buffer(strip_md=False)
    await stream(filtered)
    monkeypatch.setattr(_SentenceStreamBuffer, "_plain_split_possible", lambda self: True)
    reference, reference_queue = _stream_buffer(strip_md=False)
    await stream(reference)

    assert _drain(filtered_queue) == _drain(reference_queue)


@pytest.mark.parametrize("strip_md", [False, True])
@pytest.mark.parametrize(
    ("deltas", "queued_after_each"),
    [
        (
            # Whole sentence: it completes, and ships, on the last delta.
            ["We stock many tools", " e.g.", " hammers", " and saws."],
            [[], [], [], ["We stock many tools e.g. hammers and saws."]],
        ),
        (
            # The comma after the abbreviation is the first-clause boundary,
            # so the first payload ships while the sentence is incomplete.
            ["We stock many tools", " e.g.", " hammers,", " and saws."],
            [[], [], ["We stock many tools e.g. hammers,"], [" and saws."]],
        ),
    ],
)
async def test_streaming_first_payload_does_not_split_inside_abbreviation(
    strip_md: bool, deltas: list[str], queued_after_each: list[list[str]]
) -> None:
    """Streaming "e.g." must not ship "e." and "g. " as separate payloads.

    The queue is checked after every delta, not only after ``flush()``, so a
    buffer that held everything until the final flush would fail.
    """
    buffer, tts_queue = _stream_buffer(strip_md)
    for delta, expected in zip(deltas, queued_after_each, strict=True):
        await buffer.add_delta(delta)
        assert _drain(tts_queue) == expected, delta
    await buffer.flush()
    assert _drain(tts_queue) == []


@pytest.mark.parametrize("strip_md", [False, True])
async def test_streaming_holds_period_ending_at_abbreviation_start(strip_md: bool) -> None:
    """A delta ending at "e." must not ship "tools e." before "g." arrives."""
    buffer, tts_queue = _stream_buffer(strip_md)
    await buffer.add_delta("We stock many tools e.")
    assert _drain(tts_queue) == []
    await buffer.add_delta("g. hammers")
    assert _drain(tts_queue) == []
    await buffer.add_delta(" and saws.")
    assert _drain(tts_queue) == ["We stock many tools e.g. hammers and saws."]
    await buffer.flush()
    assert _drain(tts_queue) == []


@pytest.mark.parametrize("strip_md", [False, True])
async def test_streaming_releases_single_letter_sentence_end_on_next_delta(
    strip_md: bool,
) -> None:
    """The lone-letter hold lasts only until the next delta arrives.

    The follow-up delta carries no punctuation, so markdown mode must recheck
    because the previous buffer ended in a held period.
    """
    buffer, tts_queue = _stream_buffer(strip_md)
    await buffer.add_delta("I chose option a.")
    assert _drain(tts_queue) == []
    await buffer.add_delta(" Then more")
    assert _drain(tts_queue) == ["I chose option a. "]
    await buffer.flush()
    assert _drain(tts_queue) == ["Then more"]


@pytest.mark.parametrize("strip_md", [False, True])
async def test_streaming_plan_b_sentence_ships_once_next_delta_arrives(strip_md: bool) -> None:
    """A sentence ending in an uppercase initial ("Plan B.") is not lost.

    It waits for the next delta like any trailing initial; the segmenter then
    reads "B. Then" as an initial inside one sentence, so both ship together.
    """
    buffer, tts_queue = _stream_buffer(strip_md)
    await buffer.add_delta("I chose plan B.")
    assert _drain(tts_queue) == []
    await buffer.add_delta(" Then more.")
    assert _drain(tts_queue) == ["I chose plan B. Then more."]
    await buffer.flush()
    assert _drain(tts_queue) == []


def test_split_at_sentence_boundaries_still_splits_after_url_ending_question() -> None:
    """Control: a ``?`` that follows a URL and precedes a space is a real sentence end."""
    ready, remaining = split_at_sentence_boundaries(
        "Is it at https://example.com/search? Yes it is"
    )
    assert ready == "Is it at https://example.com/search? "
    assert remaining == "Yes it is"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "Open https://example.com/search?q=cats in your browser",
            ("", "Open https://example.com/search?q=cats in your browser"),
        ),
        (
            "It is done. Open https://example.com/search?q=cats in your browser",
            ("It is done. ", "Open https://example.com/search?q=cats in your browser"),
        ),
        (
            "The link is example.com/watch?v=abc123 and it works",
            ("", "The link is example.com/watch?v=abc123 and it works"),
        ),
    ],
)
def test_split_at_sentence_boundaries_does_not_split_url_query_string(
    text: str, expected: tuple[str, str]
) -> None:
    """The ``?`` that starts a URL query string is not a sentence end.

    ``split_first_clause`` already protects URL separators; the full-sentence
    splitter used for every later payload must keep the URL whole as well.
    """
    assert split_at_sentence_boundaries(text) == expected


@pytest.mark.parametrize("strip_md", [False, True])
async def test_streaming_does_not_split_url_query_string_across_payloads(
    strip_md: bool,
) -> None:
    """A streamed URL with a query string reaches TTS in a single payload."""
    buffer, tts_queue = _stream_buffer(strip_md)
    deltas = [
        "I found the page for you. ",
        "Open ",
        "https://example.com/search?q=cats ",
        "in your browser. ",
        "Then log in.",
    ]
    for delta in deltas:
        await buffer.add_delta(delta)
    await buffer.flush()

    assert _drain(tts_queue) == [
        "I found the page for you. ",
        "Open https://example.com/search?q=cats in your browser. ",
        "Then log in.",
    ]


@pytest.mark.parametrize("strip_md", [False, True])
@pytest.mark.parametrize(
    "url_deltas",
    [
        pytest.param(["https://example.com/search", "?", "q=cats "], id="delta-ends-at-question"),
        pytest.param(["example.com/watch", "?", "v=abc123 "], id="scheme-less"),
        pytest.param(["https://example.com/wow", "!", "page "], id="bang"),
    ],
)
async def test_streaming_holds_url_separator_at_delta_end(
    strip_md: bool, url_deltas: list[str]
) -> None:
    """A delta ending at a URL's ``?`` / ``!`` waits for the rest of the URL."""
    buffer, tts_queue = _stream_buffer(strip_md)
    deltas = ["I found the page for you. ", "Open ", *url_deltas, "in your browser. ", "Done."]
    for delta in deltas:
        await buffer.add_delta(delta)
    await buffer.flush()

    url = "".join(url_deltas)
    assert _drain(tts_queue) == [
        "I found the page for you. ",
        f"Open {url}in your browser. ",
        "Done.",
    ]


def test_split_first_clause_does_not_split_scheme_less_url_query_string() -> None:
    text = "The video is at example.com/watch?v=abc123 for you, enjoy"
    assert split_first_clause(text) == (
        "The video is at example.com/watch?v=abc123 for you, ",
        "enjoy",
    )


def test_split_first_phrase_bounds_punctuation_free_opener() -> None:
    text = "This response keeps streaming words without reaching punctuation for quite a while"

    ready, remaining = _split_first_phrase(text)

    assert ready == "This response keeps streaming words without "
    assert remaining == "reaching punctuation for quite a while"
    assert ready + remaining == text


def test_split_first_phrase_waits_for_target_length() -> None:
    text = "This short phrase is still below the target"
    assert _split_first_phrase(text) == ("", text)


def test_split_first_phrase_does_not_clip_long_unbroken_token() -> None:
    text = "prefix " + "x" * 80
    assert _split_first_phrase(text) == ("", text)


def test_text_for_estimation_timeline_encodes_ssml_breaks() -> None:
    payload = TTSInput(
        text='<speak>Hello<break time="500ms"/>world</speak>',
        format="ssml",
    )
    timeline = _text_for_estimation_timeline(payload)
    assert "Hello" in timeline and "world" in timeline
    assert timeline != "Hello world"


def test_text_for_estimation_timeline_supports_single_quoted_breaks() -> None:
    payload = TTSInput(
        text="<speak>Hello<break time='500ms'/>world</speak>",
        format="ssml",
    )

    timeline = _text_for_estimation_timeline(payload)
    assert "Hello" in timeline and "world" in timeline
    assert timeline != "Hello world"
    assert timeline.count("\ue000") == 7


def test_text_for_estimation_timeline_supports_second_breaks() -> None:
    payload = TTSInput(
        text='<speak>Hello<break time="0.5s"/>world</speak>',
        format="ssml",
    )

    timeline = _text_for_estimation_timeline(payload)
    assert "Hello" in timeline and "world" in timeline
    assert timeline != "Hello world"
    assert timeline.count("\ue000") == 7


@pytest.mark.parametrize("duration", ["3600s", "99999999s", "99999999ms"])
def test_text_for_estimation_timeline_caps_break_duration(duration: str) -> None:
    payload = TTSInput(
        text=f'<speak>a<break time="{duration}"/>b</speak>',
        format="ssml",
    )

    timeline = _text_for_estimation_timeline(payload)
    assert timeline.count("") == 140
    assert len(timeline) == 142


def test_cleanup_estimation_text_removes_pause_markers() -> None:
    payload = TTSInput(
        text='<speak>A<break time="500ms"/>B</speak>',
        format="ssml",
    )
    cleaned = _cleanup_estimation_text(_text_for_estimation_timeline(payload))
    assert cleaned == "AB"


def test_estimate_text_spoken_with_pause_markers_advances_less_text() -> None:
    # First chunk contains synthetic pause markers, so half-byte progress should
    # include less visible text than the same bytes on plain text.
    with_pause = _estimate_text_spoken([("AB" + "\ue000" * 10 + "CD", 1000, True)], 500)
    plain = _estimate_text_spoken([("ABCD", 1000, True)], 500)
    assert len(with_pause.replace("\ue000", "")) <= len(plain)


def test_estimate_text_spoken_empty():
    assert _estimate_text_spoken([], 0) == ""
    assert _estimate_text_spoken([], 100) == ""
    assert _estimate_text_spoken([("Hello.", 320, True)], 0) == ""


def test_estimate_text_spoken_full_chunks():
    """When all audio was sent, the full text is returned."""
    chunks = [("Hello. ", 320, True), ("How are you?", 640, True)]
    assert _estimate_text_spoken(chunks, 960) == "Hello. How are you?"
    # More bytes sent than produced — still returns full text
    assert _estimate_text_spoken(chunks, 9999) == "Hello. How are you?"


def test_estimate_text_spoken_partial_first_chunk():
    """When only part of the first chunk's audio was sent, estimate proportionally."""
    chunks = [("Hello world.", 1000, True)]
    # Half the audio sent → approximately half the text
    assert _estimate_text_spoken(chunks, 500) == "Hello "


def test_estimate_text_spoken_one_and_a_half_chunks():
    """First chunk fully sent, second chunk partially sent."""
    chunks = [("First sentence. ", 400, True), ("Second sentence.", 400, True)]
    # All of first chunk (400) + half of second (200) = 600
    spoken = _estimate_text_spoken(chunks, 600)
    assert spoken.startswith("First sentence. ")
    # Second chunk has 16 chars, half → 8 chars
    assert spoken == "First sentence. Second "


def test_estimate_text_spoken_partial_chunk_trims_mid_word_boundary():
    chunks = [("Alpha bravo charlie", 1000, True)]
    # 12 chars would land in the middle of "charlie"; should trim to word boundary.
    assert _estimate_text_spoken(chunks, 700) == "Alpha bravo "


def test_estimate_text_spoken_partial_single_token_keeps_prefix():
    chunks = [("supercalifragilistic", 1000, True)]
    # No internal boundary exists; keep proportional prefix instead of dropping content.
    assert _estimate_text_spoken(chunks, 300) == "superc"


def test_estimate_text_spoken_skips_zero_audio_chunks():
    """Chunks with 0 audio bytes (cancelled before any output) are skipped."""
    chunks = [("First. ", 320, True), ("Never spoken.", 0, True), ("Third.", 320, True)]
    # 320 covers first chunk, 0-byte chunk is skipped, then 320 for third
    assert _estimate_text_spoken(chunks, 640) == "First. Third."


def test_estimate_text_spoken_negative_bytes_sent():
    assert _estimate_text_spoken([("hello", 100, True)], -10) == ""


def test_estimate_text_spoken_all_zero_audio_chunks():
    chunks = [("a", 0, True), ("b", 0, True)]
    assert _estimate_text_spoken(chunks, 100) == ""


def test_all_tts_audio_delivered():
    chunks = [("Hello. ", 320, True), ("How are you?", 640, True)]

    assert not _all_tts_audio_delivered([], 960)
    assert not _all_tts_audio_delivered(chunks, 959)
    assert _all_tts_audio_delivered(chunks, 960)
    assert _all_tts_audio_delivered(chunks, 9999)


def test_all_tts_audio_delivered_ignores_non_positive_chunks():
    chunks = [("First.", 320, True), ("Silent", 0, True), ("Oops", -20, True)]
    assert not _all_tts_audio_delivered(chunks, 319)
    assert _all_tts_audio_delivered(chunks, 320)


def test_all_tts_audio_delivered_requires_completed_synthesis():
    chunks = [("Hello", 320, False)]
    assert not _all_tts_audio_delivered(chunks, 320)


def test_all_tts_audio_delivered_zero_audio_is_still_fully_delivered():
    chunks = [("", 0, True)]
    assert _all_tts_audio_delivered(chunks, 0)


def test_tts_chunk_named_fields_flow_through_consumers():
    # The producer (TurnRunner._process_tts) builds TtsChunk instances, so the
    # consumers must accept them by named field as well as positionally.
    chunks = [
        TtsChunk(text="Hello. ", audio_bytes=320, completed=True),
        TtsChunk(text="How are you?", audio_bytes=640, completed=True),
    ]
    assert chunks[0].text == "Hello. "
    assert chunks[0].audio_bytes == 320
    assert chunks[0].completed is True

    assert _estimate_text_spoken(chunks, 960) == "Hello. How are you?"
    assert _all_tts_audio_delivered(chunks, 960)
    assert not _all_tts_audio_delivered(chunks, 959)


def test_audio_send_log_eviction_preserves_cumulative_heard_bytes(monkeypatch):
    now = 100.0

    def monotonic() -> float:
        nonlocal now
        current = now
        now += 0.001
        return current

    monkeypatch.setattr("easycat.session._turn_context.time.monotonic", monotonic)
    turn = TurnContext("long-turn", CancelToken())
    for _ in range(TURN_AUDIO_LOG_MAXLEN + 1):
        turn.record_audio_sent(1, 1.0)

    assert len(turn.audio_send_log) == TURN_AUDIO_LOG_MAXLEN
    assert turn.audio_send_log_base_bytes == 1
    assert turn.audio_send_log_base_playout_start is not None
    assert turn.audio_bytes_sent == TURN_AUDIO_LOG_MAXLEN + 1

    heard = _audio_bytes_likely_heard_hybrid(
        list(turn.audio_send_log),
        [],
        None,
        ack_stale_ms=500,
        ack_tail_cap_ms=500,
        send_log_base_bytes=turn.audio_send_log_base_bytes,
        send_log_base_playout_start=turn.audio_send_log_base_playout_start,
        send_log_base_playout_cursor=turn.audio_send_log_base_playout_cursor,
    )

    assert heard == TURN_AUDIO_LOG_MAXLEN + 1


def test_audio_send_log_base_accounts_partial_evicted_playout_window():
    heard = _audio_bytes_likely_heard(
        [],
        1.5,
        send_log_base_bytes=100,
        send_log_base_playout_start=1.0,
        send_log_base_playout_cursor=2.0,
    )

    assert heard == 50


def test_audio_send_log_base_cutoff_inside_window_does_not_count_retained_chunks():
    heard = _audio_bytes_likely_heard(
        [(1.1, 100, 1000.0)],
        1.5,
        send_log_base_bytes=100,
        send_log_base_playout_start=1.0,
        send_log_base_playout_cursor=2.0,
    )

    assert heard == 50


def test_long_turn_evicted_send_log_does_not_notify_when_fully_delivered(monkeypatch):
    now = 200.0

    def monotonic() -> float:
        nonlocal now
        current = now
        now += 0.001
        return current

    class Agent:
        def __init__(self) -> None:
            self.interruptions: list[str] = []

        def apply_interruption(self, delivered_text: str, **kwargs):
            self.interruptions.append(delivered_text)

    monkeypatch.setattr("easycat.session._turn_context.time.monotonic", monotonic)
    turn = TurnContext("long-turn", CancelToken())
    for _ in range(TURN_AUDIO_LOG_MAXLEN + 1):
        turn.record_audio_sent(1, 1.0)

    agent = Agent()
    result = estimate_and_notify_interruption(
        agent,
        None,
        turn,
        [TtsChunk("complete response", TURN_AUDIO_LOG_MAXLEN + 1, True)],
        tts_playback_started=True,
        interrupted=True,
        interruption_mode="truncate",
        latency_compensation_ms=0,
        ack_stale_ms=500,
        ack_tail_cap_ms=500,
    )

    assert result is None
    assert agent.interruptions == []


def test_audio_bytes_likely_heard_without_cutoff_uses_all_bytes():
    send_log = [(1.0, 100, 10.0), (1.2, 150, 10.0), (1.4, 50, 10.0)]
    assert _audio_bytes_likely_heard(send_log, None) == 300


def test_audio_bytes_likely_heard_with_cutoff_filters_future_bytes():
    send_log = [(1.0, 100, 10.0), (1.2, 150, 10.0), (1.4, 50, 10.0)]
    assert _audio_bytes_likely_heard(send_log, 1.2) == 100


def test_audio_bytes_likely_heard_ignores_negative_sizes():
    send_log = [(1.0, 100, 10.0), (1.2, -10, 10.0), (1.3, 20, 10.0)]
    assert _audio_bytes_likely_heard(send_log, 2.0) == 120


def test_audio_bytes_likely_heard_partial_chunk_by_duration():
    send_log = [(1.0, 100, 20.0)]
    assert _audio_bytes_likely_heard(send_log, 1.005) == 24


def test_audio_bytes_likely_heard_uses_cumulative_playout_clock():
    send_log = [
        (1.0, 100, 1000.0),  # plays from 1.0 to 2.0
        (1.01, 100, 1000.0),  # queued immediately but should start at 2.0
    ]
    assert _audio_bytes_likely_heard(send_log, 1.5) == 50


def test_audio_bytes_acknowledged_filters_by_cutoff():
    playback_ack_log = [(1.0, 120), (1.2, 220), (1.4, 320)]
    assert _audio_bytes_acknowledged(playback_ack_log, 1.2) == 220
    assert _audio_bytes_acknowledged(playback_ack_log, None) == 320


def test_audio_bytes_likely_heard_hybrid_fresh_ack_caps_heuristic():
    send_log = [(1.0, 100, 1000.0)]  # 100 B/s
    playback_ack_log = [(1.7, 70)]  # fresh and close to heuristic at cutoff=1.8
    heard = _audio_bytes_likely_heard_hybrid(
        send_log,
        playback_ack_log,
        1.8,
        ack_stale_ms=500,
        ack_tail_cap_ms=500,
    )
    assert heard == 70


def test_audio_bytes_likely_heard_hybrid_stale_ack_allows_bounded_tail():
    send_log = [(1.0, 100, 1000.0)]  # 100 B/s
    playback_ack_log = [(1.0, 20)]  # stale at cutoff=1.8 (800ms old)
    heard = _audio_bytes_likely_heard_hybrid(
        send_log,
        playback_ack_log,
        1.8,
        ack_stale_ms=500,
        ack_tail_cap_ms=500,  # allow +50 bytes
    )
    assert heard == 70


def test_audio_bytes_likely_heard_hybrid_tail_cap_zero_keeps_ack_cap():
    send_log = [(1.0, 100, 1000.0)]  # 100 B/s
    playback_ack_log = [(1.0, 20)]
    heard = _audio_bytes_likely_heard_hybrid(
        send_log,
        playback_ack_log,
        1.8,
        ack_stale_ms=500,
        ack_tail_cap_ms=0,
    )
    assert heard == 20


@pytest.mark.parametrize("strip_md", [False, True])
@pytest.mark.parametrize(
    ("deltas", "address"),
    [
        (("Sure thing. Please email support@example.", "com for help."), "support@example.com"),
        (("Sure thing. Visit www.example.", "com for help."), "www.example.com"),
    ],
)
async def test_stream_holds_address_dot_at_delta_end_for_lookahead(
    strip_md: bool, deltas: tuple[str, str], address: str
) -> None:
    # The buffer already holds a trailing "3." / "1," (``_is_numeric_separator``),
    # a lone-letter "e." and a trailing "https:" because the next delta may
    # continue the token. An address is the same shape: "support@example." is
    # never a complete email (no TLD) and "www.example." is not a finished
    # host, yet the segmenter reports a sentence end there and the buffer
    # queues it. TTS then speaks "...support at example." and, after a
    # sentence pause, "com for help." The address must stay in one payload.
    buffer, tts_queue = _stream_buffer(strip_md=strip_md)
    for delta in deltas:
        await buffer.add_delta(delta)
    await buffer.flush()

    payloads = _drain(tts_queue)
    assert "".join(payloads) == "".join(deltas)
    assert any(address in payload for payload in payloads), payloads


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Email support@example.", ("", "Email support@example.")),
        ("Visit www.example.", ("", "Visit www.example.")),
        ("Read the docs at docs.python.", ("", "Read the docs at docs.python.")),
        ("It is done. Email support@example.", ("It is done. ", "Email support@example.")),
    ],
)
def test_split_at_sentence_boundaries_holds_trailing_address_dot(
    text: str, expected: tuple[str, str]
) -> None:
    # The dot ends the buffer inside an address, so the address may continue.
    assert split_at_sentence_boundaries(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "I like tools, for example.",
        "Say hello to @example.",
        "Email support@example. ",
    ],
)
def test_split_at_sentence_boundaries_does_not_hold_ordinary_sentence_end(text: str) -> None:
    # A lone word or a handle is not an address, and whitespace after the dot
    # settles it.
    assert split_at_sentence_boundaries(text) == (text, "")


def test_split_first_clause_holds_trailing_address_dot() -> None:
    text = "Please write to support@example."
    assert split_first_clause(text) == ("", text)


@pytest.mark.parametrize(
    ("strip_md", "deltas"),
    [
        (False, ["The server is localhost:", " open the page"]),
        (True, ["The server is localhost:", " open the page"]),
        # The held colon hides behind a markdown closer in the raw text.
        (True, ["The server is **localhost:**", " open the page"]),
    ],
)
async def test_held_host_colon_is_rechecked_on_the_next_delta(
    strip_md: bool, deltas: list[str]
) -> None:
    """A clause held at ``localhost:`` ships on the next delta in both modes."""
    buffer, tts_queue = _stream_buffer(strip_md)
    await buffer.add_delta(deltas[0])
    assert _drain(tts_queue) == []
    await buffer.add_delta(deltas[1])
    assert _drain(tts_queue) == ["The server is localhost: "]


@pytest.mark.parametrize(
    ("text", "is_open"),
    [
        # A closed code span is a non-word neighbour, as in ``strip_markdown``,
        # so the ``__`` after it can still open bold.
        ("a`x`__bold words here, ", True),
        ("a`x`__bold words here, more__ Done.", False),
        ("__bold a__`x`b", False),
        # An escaped backtick strips to a literal backtick, so it is also a
        # non-word neighbour of the ``__`` after it.
        ("a\\`__bold words here, ", True),
        ("a\\`__bold words here, more__ Done.", False),
    ],
)
def test_markdown_open_state_keeps_code_span_boundaries(text: str, is_open: bool) -> None:
    from easycat.text.open_markdown import markdown_open_state

    assert markdown_open_state(text)[0] is is_open


@pytest.mark.parametrize(
    ("deltas", "queued_after_each"),
    [
        (
            ["Hi. Two cubed is 2 **", " 3. ", "It has two tests. "],
            [[], ["Hi. Two cubed is 2 ** 3. "], ["It has two tests. "]],
        ),
        (
            ["Hi. See test__", "one.py now. ", "More text here. "],
            [[], ["Hi. See test__one.py now. "], ["More text here. "]],
        ),
    ],
)
async def test_trailing_literal_double_delimiter_is_rechecked_on_the_next_delta(
    deltas: list[str], queued_after_each: list[list[str]]
) -> None:
    """A trailing ``**`` / ``__`` that turns out inert must not stall the turn."""
    buffer, tts_queue = _stream_buffer(strip_md=True)
    for delta, expected in zip(deltas, queued_after_each, strict=True):
        await buffer.add_delta(delta)
        assert _drain(tts_queue) == expected, delta
