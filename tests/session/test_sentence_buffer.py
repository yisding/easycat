"""When the text of an agent goes to the TTS, delta by delta."""

from __future__ import annotations

import asyncio

import pytest

from easycat.session import _sentence_buffer
from easycat.session._sentence_buffer import SentenceBuffer, _compaction_cuts
from easycat.text.markdown import strip_markdown
from easycat.text.sentences import _SENTENCE_SEGMENTER
from easycat.tts.input import TTSInput

_Queue = asyncio.Queue[TTSInput | None]
_BOTH_MODES = pytest.mark.parametrize("strip_md", [False, True], ids=["plain", "markdown"])


def _make_buffer(*, strip_md: bool, queue: _Queue | None = None) -> tuple[SentenceBuffer, _Queue]:
    queue = asyncio.Queue() if queue is None else queue
    buffer = SentenceBuffer(
        tts_queue=queue,
        prepare_tts_payload=lambda text, **_: TTSInput(text=text),
        strip_md=strip_md,
    )
    return buffer, queue


def _take(queue: _Queue) -> list[str]:
    texts = []
    while not queue.empty():
        payload = queue.get_nowait()
        assert payload is not None
        texts.append(payload.text)
    return texts


def _join(sent: list[list[str]]) -> str:
    return "".join(text for texts in sent for text in texts)


async def _stream(deltas: list[str], *, strip_md: bool) -> list[list[str]]:
    """Return what each delta sent to the TTS, and last what the flush sent."""
    buffer, queue = _make_buffer(strip_md=strip_md)
    sent = []
    for delta in deltas:
        await buffer.add_delta(delta)
        sent.append(_take(queue))
    await buffer.flush()
    return [*sent, _take(queue)]


# ── The first piece may be a clause, later ones are sentences ────


@_BOTH_MODES
@pytest.mark.parametrize(
    ("deltas", "sent"),
    [
        pytest.param(
            [
                "Let me look into that for you, and I will report back. ",
                "Then, once that finishes, we proceed. ",
            ],
            [
                ["Let me look into that for you, "],
                ["and I will report back. Then, once that finishes, we proceed. "],
                [],
            ],
            id="only-the-first-piece-ends-at-a-comma",
        ),
        pytest.param(
            ["Sure, let me check that for you. ", "All set. "],
            [["Sure, let me check that for you. "], ["All set. "], []],
            id="a-first-word-alone-is-too-short",
        ),
        pytest.param(
            [
                "This response keeps streaming words without ",
                "reaching punctuation for quite a while",
            ],
            [
                [],
                ["This response keeps streaming words without "],
                ["reaching punctuation for quite a while"],
            ],
            id="a-long-start-without-punctuation",
        ),
        pytest.param(
            ["Two options are available:", " the first and the second."],
            [["Two options are available:"], [" the first and the second."], []],
            id="a-colon-after-a-word",
        ),
    ],
)
async def test_the_first_piece_is_sent_early(
    strip_md: bool, deltas: list[str], sent: list[list[str]]
) -> None:
    assert await _stream(deltas, strip_md=strip_md) == sent


# ── A delta may end inside a number, an address or an abbreviation ─


@_BOTH_MODES
@pytest.mark.parametrize(
    ("deltas", "sent"),
    [
        (
            ["The estimate is 3.", "5 seconds, then continue."],
            [[], ["The estimate is 3.5 seconds, "], ["then continue."]],
        ),
        (
            ["The total is 1,", "234 items are ready."],
            [[], ["The total is 1,234 items are ready."], []],
        ),
        (
            ["The server runs on localhost:8080, so open that page."],
            [["The server runs on localhost:8080, "], ["so open that page."]],
        ),
        (
            ["The server runs on localhost:", "8080", ", so open that page."],
            [[], [], ["The server runs on localhost:8080, "], ["so open that page."]],
        ),
        (
            ["The server is localhost:", " open the page"],
            [[], ["The server is localhost: "], ["open the page"]],
        ),
        (
            ["Sure thing. Please email support@example.", "com for help."],
            [["Sure thing. "], ["Please email support@example.com for help."], []],
        ),
        (
            ["Sure thing. Visit www.example.", "com for help."],
            [["Sure thing. "], ["Visit www.example.com for help."], []],
        ),
        (
            ["Fine. ", "Open ", "https://example.com/search?q=cats ", "now. ", "Log in."],
            [
                ["Fine. "],
                [],
                [],
                ["Open https://example.com/search?q=cats now. "],
                ["Log in."],
                [],
            ],
        ),
        (
            ["Fine. ", "Open ", "https://example.com/search", "?", "q=cats ", "now. ", "Done."],
            [
                ["Fine. "],
                [],
                [],
                [],
                [],
                ["Open https://example.com/search?q=cats now. "],
                ["Done."],
                [],
            ],
        ),
        (
            ["Fine. ", "Open ", "example.com/watch", "?", "v=abc123 ", "now. ", "Done."],
            [["Fine. "], [], [], [], [], ["Open example.com/watch?v=abc123 now. "], ["Done."], []],
        ),
        (
            ["Fine. ", "Open ", "https://example.com/wow", "!", "page ", "now. ", "Done."],
            [
                ["Fine. "],
                [],
                [],
                [],
                [],
                ["Open https://example.com/wow!page now. "],
                ["Done."],
                [],
            ],
        ),
        (
            ["We stock many tools", " e.g.", " hammers", " and saws."],
            [[], [], [], ["We stock many tools e.g. hammers and saws."], []],
        ),
        (
            ["We stock many tools", " e.g.", " hammers,", " and saws."],
            [[], [], ["We stock many tools e.g. hammers,"], [" and saws."], []],
        ),
        (
            ["We stock many tools e.", "g. hammers", " and saws."],
            [[], [], ["We stock many tools e.g. hammers and saws."], []],
        ),
        (["I chose option a.", " Then more"], [[], ["I chose option a. "], ["Then more"]]),
        (
            ["Next, step 1:", " continue drafting"],
            [[], ["Next, step 1: "], ["continue drafting"]],
        ),
        # "B. Then" reads like the initial of a name.
        (["I chose plan B.", " Then more."], [[], ["I chose plan B. Then more."], []]),
    ],
)
async def test_a_token_is_never_sent_in_two_pieces(
    strip_md: bool, deltas: list[str], sent: list[list[str]]
) -> None:
    assert await _stream(deltas, strip_md=strip_md) == sent


# ── Markdown ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("deltas", "sent"),
    [
        pytest.param(
            ["**Let me look into that for you, ", "please** and continue. "],
            [[], ["Let me look into that for you, "], ["please and continue."]],
            id="nothing-is-sent-from-an-open-span",
        ),
        pytest.param(
            [
                "**This response keeps streaming** words without ",
                "reaching punctuation for quite a while",
            ],
            [
                [],
                ["This response keeps streaming words without "],
                ["reaching punctuation for quite a while"],
            ],
            id="a-long-start-without-punctuation",
        ),
        pytest.param(
            ["The server is **localhost:**", " open the page"],
            [[], ["The server is localhost: "], ["open the page"]],
            id="a-host-in-bold",
        ),
        # A closing run at the end of a delta may still grow. Any next delta settles it.
        pytest.param(
            ["Hello there, use `x`", " now and then go on. ", "Next sentence here. "],
            [[], ["Hello there, "], ["use x now and then go on. Next sentence here. "], []],
            id="a-code-span-at-the-end-of-a-delta",
        ),
        pytest.param(
            ["Hi. Two cubed is 2 **", " 3. ", "It has two tests. "],
            [[], ["Hi. Two cubed is 2 ** 3. "], ["It has two tests. "], []],
            id="two-stars-that-are-text",
        ),
        pytest.param(
            ["Hi. See test__", "one.py now. ", "More text here. "],
            [[], ["Hi. See test__one.py now. "], ["More text here. "], []],
            id="two-underscores-that-are-text",
        ),
        pytest.param(
            ["First sentence. See [note]", " in the docs and more plain prose"],
            [[], ["First sentence. "], ["See [note] in the docs and more plain prose"]],
            id="a-label-without-a-link",
        ),
        pytest.param(
            ["The file test__one.py is ready. ", "It has two tests. ", "Run them with pytest. "],
            [
                ["The file test__one.py is ready. "],
                ["It has two tests. "],
                ["Run them with pytest. "],
                [],
            ],
            id="underscores-inside-a-word",
        ),
        pytest.param(
            ["Two cubed is 2 ** 3. ", "It has two tests. ", "Run them with pytest. "],
            [["Two cubed is 2 ** 3. "], ["It has two tests. "], ["Run them with pytest. "], []],
            id="stars-between-blanks",
        ),
    ],
)
async def test_markdown_is_sent_as_soon_as_it_is_settled(
    deltas: list[str], sent: list[list[str]]
) -> None:
    assert await _stream(deltas, strip_md=True) == sent


async def test_text_goes_on_after_a_fence_that_ends_a_delta() -> None:
    buffer, _queue = _make_buffer(strip_md=True)

    assert not await buffer.add_delta("Here is the code we need:\n~~~python\nprint(1)\n~~~")
    assert await buffer.add_delta("\nThat is all of it. Next sentence here. ")


@pytest.mark.parametrize(
    ("deltas", "spoken"),
    [
        # A code span over two deltas is held until it closes.
        (["Use ``obj.", "`method()`` now."], ["Use obj dot `method open paren close paren now."]),
        (
            ["First one. Use ``obj.", "method()`` now. ", "Done."],
            ["First one. Use obj dot method open paren close paren now. ", "Done."],
        ),
        # The backticks that end the first delta grow, and no longer close the span.
        (
            ["Sure thing. It`s simple. First call ```f()`", "`` and wait. Then check. Done."],
            [
                (
                    "Sure thing. It`s simple. First call f open paren close paren and wait. "
                    "Then check. Done."
                )
            ],
        ),
        (
            ["Start here. Wrap ``a. b Call ```f()``", "` here. Done now."],
            ["Start here. Wrap ``a. b Call f open paren close paren here. Done now."],
        ),
        # An escaped backtick is text. The two after it open a span.
        (["\\```x```.", " Next ``", " done."], ["`x``` dot Next done."]),
        # A URL keeps its underscores, also when it is spoken later than it was stripped.
        (
            ["Assets live at [docs](https://example.com/_next_/", "static). And *more* here."],
            ["Assets live at docs https://example.com/_next_/static. ", "And more here."],
        ),
        (["Hello, [docs](https://x/_a_)", "."], ["Hello, docs https://x/_a_."]),
        (
            ["Hi. See [docs](https://x/_a_) and", " more text. Done."],
            ["Hi. ", "See docs https://x/_a_ and more text. ", "Done."],
        ),
        (["Hello. A [d](https://x/_a_) b", " c"], ["Hello. ", "A d https://x/_a_ b c"]),
        # So does text with escaped emphasis.
        (["Hello, a \\_b\\_ x", "."], ["Hello, a _b_ x."]),
        # The closing "#" of a heading is not text, even if it comes late.
        (["# Hello, world", " #\n"], ["Hello, world"]),
        (["# Hi. #", "\nMore."], ["Hi. ", "More."]),
        # Later text can change the meaning of what was spoken. It is not spoken again.
        (
            ["That works really well!", "[chart](https://x/_c_) shows it."],
            ["That works really well!", "chart https://x/_c_ shows it."],
        ),
        (
            ["Rate it ****c. More text [d](https://x/_a_) and", " d** end."],
            ["Rate it ****c. ", "More text d https://x/_a_ and d** end."],
        ),
    ],
)
async def test_markdown_never_reaches_the_tts(deltas: list[str], spoken: list[str]) -> None:
    sent = await _stream(deltas, strip_md=True)
    assert [text for texts in sent for text in texts] == spoken


async def test_an_escaped_run_of_backticks_does_not_open_a_fence() -> None:
    deltas = ["Hello there. See \\```x", "`` now. More", " text."]

    sent = await _stream(deltas, strip_md=True)

    assert sent[1] == ["Hello there. "]
    assert _join(sent) == strip_markdown("".join(deltas), normalize_code_spans=True)


@pytest.mark.parametrize(
    "text",
    [
        "Hi there. See [docs](https://x/_next_/a.b) now. Done.",
        "Hello there, a \\_b\\_ x. And \\*c\\* too. Done.",
        "# Hello, world #\nThen more text. Done.",
        "First line here. Use `snake_case` and `a*b` please. Done.",
        (
            "Intro sentence here.\n\n## Part two ##\nRead [https://x/_a_](https://x/_a_) now. "
            "**Bold** end.\n\nLast _para_ here."
        ),
        "Use ``a ```b``` c`` here. Then `x` ```py\nprint(1)\n``` ran. Done.",
        "Say `x ```y` z``` now. Then ``k`` ok. Done.",
        "Not \\`code\\` here. Use ``a ```b``` c`` now. Done.",
        "Sure thing, it`s simple. First call ```f()``` and wait. Then check. Done.",
        (
            '"Stop now." \U0001f600 Smile here. (Aside one.) "Quote" - not a list. '
            "1. Not a list. [Docs.] (x) and **bold** text. “Curly end.” > Not quoted. Done."
        ),
    ],
)
async def test_the_spoken_text_does_not_depend_on_where_the_deltas_end(text: str) -> None:
    expected = strip_markdown(text, normalize_code_spans=True)
    for split in range(len(text) + 1):
        sent = await _stream([text[:split], text[split:]], strip_md=True)
        assert _join(sent) == expected, split


# ── Work that is skipped ─────────────────────────────────────────


def test_every_end_of_a_sentence_causes_a_look_at_the_text() -> None:
    # The attribute name below is defined by the sentencesplit library.
    terminators = set(_SENTENCE_SEGMENTER.language_module.Punctuations)  # codespell:ignore
    assert terminators
    assert terminators <= _sentence_buffer._STREAMING_SENTENCE_TRIGGER_CHARS


async def test_markdown_is_only_stripped_when_it_can_hold_a_sentence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stripped: list[str] = []
    checked: list[str] = []

    def strip(text: str, **_: bool) -> str:
        stripped.append(text)
        return text

    def open_state(text: str) -> tuple[bool, bool]:
        checked.append(text)
        return False, False

    monkeypatch.setattr(_sentence_buffer, "strip_markdown", strip)
    monkeypatch.setattr(_sentence_buffer, "markdown_open_state", open_state)

    sent = await _stream(["a"] * 128, strip_md=True)

    assert sent[-1] == ["a" * 128]
    assert stripped == ["a" * 128]
    assert checked == []


async def test_plain_text_is_only_split_when_it_can_hold_a_sentence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    real_split = _sentence_buffer.split_at_sentence_boundaries

    def counting_split(text: str) -> tuple[str, str]:
        nonlocal calls
        calls += 1
        return real_split(text)

    monkeypatch.setattr(_sentence_buffer, "split_at_sentence_boundaries", counting_split)
    text = "word " * 400 + "."
    sent = await _stream([text[i : i + 4] for i in range(0, len(text), 4)], strip_md=False)

    assert calls <= 3
    assert _join(sent) == text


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
async def test_skipping_splits_does_not_change_what_is_sent(
    monkeypatch: pytest.MonkeyPatch, text: str, step: int
) -> None:
    deltas = [text[i : i + step] for i in range(0, len(text), step)]
    sent = await _stream(deltas, strip_md=False)
    monkeypatch.setattr(SentenceBuffer, "_plain_split_possible", lambda self: True)

    assert sent == await _stream(deltas, strip_md=False)


# ── Cancellation ─────────────────────────────────────────────────


async def test_a_cancelled_delta_does_not_send_its_text_twice() -> None:
    buffer, queue = _make_buffer(strip_md=True)
    task = asyncio.create_task(
        buffer.add_delta("**Let me look into that for you, please** and continue.")
    )
    first = await queue.get()
    assert first is not None
    assert first.text == "Let me look into that for you, "

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await buffer.flush()
    assert _take(queue) == ["please and continue."]


async def test_a_cancelled_flush_does_not_send_its_text_twice() -> None:
    class SelfCancellingQueue(_Queue):
        cancel_next_put = True

        async def put(self, item: TTSInput | None) -> None:
            await super().put(item)
            if item is not None and self.cancel_next_put:
                self.cancel_next_put = False
                task = asyncio.current_task()
                assert task is not None
                task.cancel()

    buffer, queue = _make_buffer(strip_md=False, queue=SelfCancellingQueue())
    buffer.replace("A short final reply.")

    with pytest.raises(asyncio.CancelledError):
        await buffer.flush()

    assert _take(queue) == ["A short final reply."]
    assert await buffer.flush() is False
    assert queue.empty()


# ── Text that was spoken is dropped, or a long turn gets slow ────


async def test_a_spoken_paragraph_is_dropped() -> None:
    buffer, queue = _make_buffer(strip_md=True)

    await buffer.add_delta("First **paragraph** is here, and done.\n\n")
    await buffer.add_delta("Second [link](https://x/_a_) here. ")
    await buffer.add_delta("Third _part_ ends")
    assert "First" not in buffer._text
    await buffer.flush()

    assert _take(queue) == [
        "First paragraph is here, ",
        "and done.\n\nSecond link https://x/_a_ here. ",
        "Third part ends",
    ]


@pytest.mark.parametrize(
    ("start", "sentence", "limit"),
    [
        *(
            pytest.param(
                "",
                f"Sentence {{i}} has a [link](https://x/_a_/{{i}}) and **bold {{i}}** text.{end}",
                400,
                id=f"ends-with-{end!r}",
            )
            for end in (" ", "\n", "\r\n", "\r\n\r\n", "\n\n")
        ),
        pytest.param("", '"Quoted sentence {i} ends." ', 400, id="quoted"),
        pytest.param("", "“Curly sentence {i} ends.” ", 400, id="curly"),
        pytest.param("", "Sentence {i} ends (see the note.) ", 400, id="paren-closer"),
        pytest.param("", "\U0001f600 Emoji sentence {i} ends here. ", 400, id="emoji-start"),
        # The splitter keeps two of these together, so they are spoken in larger pieces.
        pytest.param(
            "", "\U0001f600 Emoji sentence {i} ends (see the note.) ", 1000, id="emoji-and-paren"
        ),
        pytest.param(
            "", "Brace sentence {i} ends {{see the note.}}  ", 400, id="brace-double-space"
        ),
        pytest.param("", "第{i}句话结束了。 ", 400, id="cjk-space"),
        # Without a blank after the "#" the line is no heading.
        pytest.param("#123 ", "Issue {i} is fixed. ", 400, id="hash-start"),
    ],
)
async def test_the_raw_text_of_a_long_turn_stays_short(
    start: str, sentence: str, limit: int
) -> None:
    text, count = start, 0
    while len(text) <= 8000:
        text += sentence.format(i=count)
        count += 1
    buffer, queue = _make_buffer(strip_md=True)

    longest = 0
    for i in range(0, len(text), 5):
        await buffer.add_delta(text[i : i + 5])
        longest = max(longest, len(buffer._text))
    await buffer.flush()

    assert longest < limit
    spoken = "".join(_take(queue))
    assert spoken.split() == strip_markdown(text, normalize_code_spans=True).split()


@pytest.mark.parametrize(
    ("raw", "rest"),
    [
        ('He said "stop." "Next one" tail', '"Next'),
        ("He said “stop.” “Next one” tail", "“Next"),
        ("One (aside.) Two", "Two"),
        ('One ("aside.") (Two', "(Two"),
        ("One. [link](https://x) two", "[link"),
        ("One. \U0001f600 two", "\U0001f600"),
        ("你好。“引号”", "“"),
        ("One {aside.} Two", "Two"),
        ("He said 「ok.」 Two", "Two"),
        ("他说「好。」再见", "再"),
        ("One.  Two", "Two"),
        ("One.\tTwo", "Two"),
        ("你好。 再见", "再"),
        ("One (aside.)  Two", "Two"),
        ("#123 is fixed. Next", "Next"),
        ("####### seven. Next", "Next"),
        ("#hashtag day. Next", "Next"),
    ],
)
def test_text_may_be_cut_after_a_sentence(raw: str, rest: str) -> None:
    assert _compaction_cuts(raw, len(raw)) == [raw.index(rest)]


@pytest.mark.parametrize("end", [". ", '." ', ".) "])
@pytest.mark.parametrize(
    "tail",
    [
        "- item",
        "* item",
        "+ item",
        "1. item",
        "1) item",
        "> quote",
        "# head",
        "```code",
        "~~~code",
        "___",
        "=== x",
        "| cell",
        "<b>x",
        "![alt](u)",
        "\\*x",
        " - indented",
        "\u00a0- nbsp",
        "\uff11. fullwidth digit",
        "\ue002# sentinel",
    ],
)
def test_text_is_not_cut_where_the_rest_could_start_a_block(end: str, tail: str) -> None:
    head = f"First one{end}"
    assert _compaction_cuts(head + tail, len(head)) == []


@pytest.mark.parametrize("blanks", [" ", "  ", "\t "])
def test_text_is_not_cut_between_a_label_and_its_link(blanks: str) -> None:
    raw = f"See [label.]{blanks}(https://x) now"
    assert _compaction_cuts(raw, raw.index("(")) == []
    raw = f"See (label.){blanks}(more) now"
    assert _compaction_cuts(raw, raw.index("(more")) == [raw.index("(more")]


def test_text_is_not_cut_in_a_heading() -> None:
    for raw in (
        '# Title. "Quoted." (Aside.) more',
        "# Title. More",
        "###### H6. More",
        "##\tTabbed. More",
    ):
        assert _compaction_cuts(raw, len(raw)) == [], raw
    raw = 'Intro. "Lead." Next\n# Title. "Quoted." more'
    assert _compaction_cuts(raw, len(raw)) == [raw.index("\n") + 1, raw.index("Next")]


@pytest.mark.parametrize("paragraph", ["\n\n", "\r\n\r\n"])
def test_text_is_cut_after_a_paragraph_only_if_it_was_spoken(paragraph: str) -> None:
    raw = f"First one. Second two. tail{paragraph}next"
    assert _compaction_cuts(raw, raw.index("tail")) == [len("First one. Second two. ")]

    raw = f"Head para.{paragraph}First one. Second two. tail"
    assert _compaction_cuts(raw, raw.index("tail"))[0] == raw.index("First")
