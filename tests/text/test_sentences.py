"""Where a reply that is still being written may be cut into pieces to speak."""

from __future__ import annotations

import pytest

from easycat.text.sentences import (
    _split_first_phrase,
    split_at_sentence_boundaries,
    split_first_clause,
)


@pytest.mark.parametrize(
    ("ready", "remaining"),
    [
        ("", "Hello world"),
        ("", "   "),
        ("Hello world. ", ""),
        ("Hello world. ", "How are"),
        ("Hello. How are you? ", "Fine"),
        ("Hello world!\n", "How are you"),
        ("Hola mundo. ¿Cómo estás? ", "Bien"),
        ("你好。今天天气不错。", "继续"),
        # An abbreviation does not end a sentence, and one at the end of the text may go on.
        ("Dr. Smith went home. ", "Next"),
        ("", "Nice to meet you Mr. "),
        ("", "We stock many tools e."),
        ("Hello there. ", "We stock many tools e."),
        # Closing quotes and citations belong to the sentence before them.
        ('Hi." ', "Then"),
        ('First one. "Second one." ', "More"),
        ("First one. Second fact.[^1] ", "Next"),
        # The "?" in a URL is no end, but a "?" and a blank after a URL is.
        ("", "Open https://example.com/search?q=cats in your browser"),
        ("It is done. ", "Open https://example.com/search?q=cats in your browser"),
        ("", "The link is example.com/watch?v=abc123 and it works"),
        ("Is it at https://example.com/search? ", "Yes it is"),
        # A dot at the end of the text, inside an address: the address may go on.
        ("", "Email support@example."),
        ("", "Visit www.example."),
        ("", "Read the docs at docs.python."),
        ("It is done. ", "Email support@example."),
        # A word or a handle is not an address, and a blank after the dot settles it.
        ("I like tools, for example.", ""),
        ("Say hello to @example.", ""),
        ("Email support@example. ", ""),
    ],
)
def test_split_at_sentence_boundaries(ready: str, remaining: str) -> None:
    assert split_at_sentence_boundaries(ready + remaining) == (ready, remaining)


@pytest.mark.parametrize(
    ("ready", "remaining"),
    [
        ("", ""),
        ("", "   "),
        ("Let me look into that for you, ", "and I will report back soon."),
        ("Here is the plan; ", "we start now."),
        ("Two options are available: ", "A and B."),
        ("The answer is simple: ", "yes, of course."),
        ("Two options are available:", ""),
        ("Your appointment is confirmed. ", "See you then."),
        # A whole sentence is spoken at once, without waiting for what follows it.
        ("I spoke with you about it today.", ""),
        # "Sure," alone is too short to speak.
        ("Sure, let me check that for you.", ""),
        ("", "Sure, "),
    ],
)
def test_split_first_clause(ready: str, remaining: str) -> None:
    assert split_first_clause(ready + remaining) == (ready, remaining)


@pytest.mark.parametrize(
    ("ready", "remaining"),
    [
        # Numbers and times.
        ("The estimate is 3.5 seconds, ", "then continue."),
        ("The meeting starts at 10:30, ", "then continue."),
        # URLs, host names, ports and email addresses.
        ("Visit https://example.com now, ", "then continue."),
        ("Visit https://example.com, ", "then continue."),
        ("Visit (https://example.com) now, ", "then continue."),
        ("Go to example.com for more info, ", "thanks"),
        ("My email is john@example.com, ", "thanks"),
        ("The server runs on localhost:8080, ", "so open that page."),
        ("Please open example.com:8080 in your browser, ", "then continue."),
        ("Connect to db.internal:5432 with the client, ", "then log in."),
        ("The video is at example.com/watch?v=abc123 for you, ", "enjoy"),
        # The dot that ends the sentence does not hide the address before it.
        ("Please visit example.com. ", "Then continue here."),
        ("Please visit www.example.com, ", "it is helpful"),
        ("Mail me at john.doe@example.com. ", "Thanks a lot!"),
        ("Please visit (example.com.) ", "Then continue, thanks"),
        # Other tokens with punctuation in them.
        ("Pull the image nginx:latest, ", "then run it."),
        ("The type is std::vector here, ", "ok."),
        ("The pattern foo,bar is used, ", "yes."),
        # Abbreviations.
        ("I spoke with Dr. Smith about your results today.", ""),
        ("We stock many tools e.g. hammers and saws.", ""),
        ("The economy of the U.S. is growing quickly now.", ""),
        ("Meet me tomorrow at 10 a.m. in the main lobby.", ""),
        ("Please call Mrs. Johnson back tomorrow morning.", ""),
        ("Hello there, ", "Mrs. Jones."),
        ("Call me at 5 p.m. ", "Then we talk."),
        ("I chose option a. ", "Then"),
        # Closing quotes, brackets and citations stay with the clause that they close.
        ('"Hello there my friend." ', "More text here."),
        ("Please (see the docs here.) ", "Next thing."),
        ("“That sounds great to me,” ", "she said."),
        ("This is a known fact.[1] ", "Next sentence."),
        ("This is a known fact.[12] ", "Next sentence."),
        ("This is a known fact.[^1] ", "Next sentence."),
        ("This is a known fact.[1]", ""),
    ],
)
def test_the_first_clause_never_ends_inside_a_token(ready: str, remaining: str) -> None:
    assert split_first_clause(ready + remaining) == (ready, remaining)


@pytest.mark.parametrize(
    "text",
    [
        "Visit https:",
        "Visit [https:",
        "The estimate is 3.",
        "The total is 1,",
        "The server runs on localhost:",
        "Please open example.com:",
        "I spoke with Dr.",
        "I spoke with Dr. ",
        "We stock many tools e.g.",
        "We stock many tools e.",
        "We stock many tools e. ",
        "Meet me tomorrow at 10 a.",
        "Please write to support@example.",
    ],
)
def test_the_first_clause_waits_when_its_last_token_may_go_on(text: str) -> None:
    assert split_first_clause(text) == ("", text)


@pytest.mark.parametrize(
    ("ready", "remaining"),
    [
        (
            "This response keeps streaming words without ",
            "reaching punctuation for quite a while",
        ),
        ("", "This short phrase is still below the target"),
        ("", "prefix " + "x" * 80),
    ],
)
def test_a_long_start_without_punctuation_is_cut_between_words(ready: str, remaining: str) -> None:
    assert _split_first_phrase(ready + remaining) == (ready, remaining)
