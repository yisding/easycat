"""Cuts a streamed reply into pieces that are safe to speak.

Text arrives from the model a few characters at a time, and speech sounds right
only when each piece is a whole sentence. These functions say where a sentence
has certainly ended, and where the first piece of a reply may be cut earlier so
that the bot starts to speak sooner.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING

import sentencesplit

if TYPE_CHECKING:
    from sentencesplit.utils import TextSpan

__all__ = [
    "is_word_char",
    "split_at_sentence_boundaries",
    "split_first_clause",
]


# ``segment_with_lookahead`` also says whether the last sentence may go on: "GPT 3." and "5".
_SENTENCE_SEGMENTER = sentencesplit.Segmenter(language="en", clean=False)


def split_at_sentence_boundaries(text: str) -> tuple[str, str]:
    """Return ``(ready, rest)``: the complete sentences, and what may still go on.

    At the end of the reply, speak the rest as well.
    """
    if not text:
        return "", ""
    if not text.strip():
        return "", text

    result = _SENTENCE_SEGMENTER.segment_with_lookahead(text)
    if not result.segments:
        return "", text
    if (
        not result.should_wait_for_more
        and not _ends_with_held_initial_period(text)
        and not _ends_with_held_address_separator(text)
    ):
        return text, ""
    if len(result.segments) == 1:
        return "", text
    last_index = len(result.segments) - 1
    last_start = _segment_start(text, result.segments, last_index)
    # The segmenter also stops at the "?" of ``https://example.com/search?q=cats``.
    while _is_url_cut(text, last_start):
        last_index -= 1
        if last_index == 0:
            return "", text
        last_start = _segment_start(text, result.segments, last_index)
    if last_start > 0 and text[last_start - 1] in _SENTENCE_END_OR_CLOSING_CHARS:
        # A closing quote or ``[1]`` belongs to the sentence before it.
        last_start = _skip_whitespace(text, _sentence_end_extent(text, last_start - 1))
    return text[:last_start], text[last_start:]


def _segment_start(text: str, segments: list[str] | list[TextSpan], index: int) -> int:
    """Return the offset in *text* where ``segments[index]`` starts."""
    segment = segments[index]
    if isinstance(segment, str):
        # The pieces are the whole text, so their lengths say where each one starts.
        return len(text) - sum(len(later) for later in segments[index:] if isinstance(later, str))
    # ``char_span=True`` yields TextSpan objects with offsets.
    return segment.start


def _is_url_cut(text: str, offset: int) -> bool:
    """Whether a segment boundary at *offset* falls inside a URL token."""
    return (
        0 < offset < len(text)
        and not text[offset - 1].isspace()
        and not text[offset].isspace()
        and _is_url_separator(text, offset - 1)
    )


# "Sure," is too short to speak alone.
_FIRST_CLAUSE_MIN_CHARS = 12

# When a reply starts without any punctuation, its first piece ends at a space near here.
_FIRST_PHRASE_TARGET_CHARS = 48
_FIRST_PHRASE_MIN_CHARS = 24

# Where the first piece of a reply may end. Later pieces are whole sentences.
_FIRST_CLAUSE_BOUNDARY_CHARS = ".!?。！？．,;:"
# Those of them that can also be part of a word ("Dr.", "U.S."), so the segmenter must agree.
_FIRST_CLAUSE_SENTENCE_TERMINATORS = ".!?。！？．"
# What belongs to a sentence although it comes after its last mark: ``"Hello."``
_SENTENCE_CLOSING_CHARS = ")]}\"'`”’»」』）】"
# So does the number of a source: ``[1]``, ``[^1]``.
_ATTACHED_CITATION_RE = re.compile(r"\[\^?\d+\]")
_SENTENCE_END_OR_CLOSING_CHARS = _FIRST_CLAUSE_SENTENCE_TERMINATORS + _SENTENCE_CLOSING_CHARS
_URL_SCHEMES_HELD_FOR_LOOKAHEAD = frozenset({"ftp", "ftps", "http", "https", "ws", "wss"})
_URL_LEADING_WRAPPERS = "([{<\"'`"
_URL_TRAILING_PUNCTUATION = ".,;:!?)]}\"'`"

# A name such as ``www.example.com`` or ``user@example.com``. The last part has two letters or
# more, so ``U.S.`` is none.
_HOSTNAME_PATTERN = r"(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}"
_DOMAIN_TOKEN_RE = re.compile(rf"^{_HOSTNAME_PATTERN}$", re.IGNORECASE)
# An address without ``https://``, such as ``example.com/watch?v=abc123``.
_HOST_PATH_TOKEN_RE = re.compile(rf"^{_HOSTNAME_PATTERN}(?::\d+)?/\S*$", re.IGNORECASE)
_EMAIL_TOKEN_RE = re.compile(
    r"^[a-z0-9._%+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}$", re.IGNORECASE
)
# What comes before a ``.`` that may go on: ``support@example`` or ``www.example``. A single word
# is not enough, or each sentence would wait.
_EMAIL_PREFIX_RE = re.compile(r"^[a-z0-9._%+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)*$", re.IGNORECASE)
_DOTTED_HOST_PREFIX_RE = re.compile(r"^[a-z0-9-]+(?:\.[a-z0-9-]+)+$", re.IGNORECASE)


def split_first_clause(text: str) -> tuple[str, str]:
    """Return ``(ready, rest)``, with a first piece that is as short as it can be.

    Only for the start of a reply, so that the bot speaks sooner: a comma is enough. When there is
    nothing to cut yet, ``ready`` is empty.
    """
    if not text:
        return "", ""
    if not text.strip():
        return "", text

    # Run the segmenter at most once, and only if a terminator needs it.
    sentence_ends = functools.cache(functools.partial(_stable_sentence_ends, text))
    for i, ch in enumerate(text):
        if ch not in _FIRST_CLAUSE_BOUNDARY_CHARS:
            continue
        if _is_url_separator(text, i):
            continue
        if _is_numeric_separator(text, i):
            continue
        if _is_in_token_clause_separator(text, i) or _is_held_address_separator(text, i):
            continue
        # With the closing quotes and the spaces, so that the rest starts with a word.
        end = _skip_whitespace(text, _sentence_end_extent(text, i))
        ready = text[:end]
        if len(ready.strip()) < _FIRST_CLAUSE_MIN_CHARS:
            continue
        if ch in _FIRST_CLAUSE_SENTENCE_TERMINATORS and not _is_sentence_terminal_boundary(
            text, i, sentence_ends
        ):
            continue
        return ready, text[end:]

    return "", text


def _is_sentence_terminal_boundary(
    text: str, index: int, sentence_ends: Callable[[], frozenset[int]]
) -> bool:
    """Whether the mark at *index* ends a sentence, and not only "Dr." or "a.m.".

    *sentence_ends* returns the :func:`_stable_sentence_ends` of the text.
    """
    if _is_held_initial_period(text, index):
        return False
    return _ends_sentence(text, index, sentence_ends())


def _is_held_initial_period(text: str, index: int) -> bool:
    """Whether the text ends with a dot after a single letter.

    It can be the start of ``e.g.`` or ``a.m.``, so it waits for the next characters. The price is
    that "I chose option a." waits too.
    """
    return (
        text[index] == "."
        and not text[index + 1 :].strip()
        and index >= 1
        and text[index - 1].isalpha()
        and (index == 1 or not is_word_char(text[index - 2]))
    )


def _ends_with_held_initial_period(text: str) -> bool:
    """Whether *text* ends (ignoring whitespace) in a held initial period."""
    stripped = text.rstrip()
    return bool(stripped) and _is_held_initial_period(stripped, len(stripped) - 1)


def _ends_with_held_address_separator(text: str) -> bool:
    """Whether *text* ends in a separator held because it may continue an address."""
    return bool(text) and _is_held_address_separator(text, len(text) - 1)


def _stable_sentence_ends(text: str) -> frozenset[int]:
    """Return where the sentences in *text* end for sure, without the last one if it can go on."""
    result = _SENTENCE_SEGMENTER.segment_with_lookahead(text)
    segments = result.segments
    if result.should_wait_for_more:
        segments = segments[:-1]
    ends: set[int] = set()
    pos = 0
    for segment in segments:
        if isinstance(segment, str):
            start = text.find(segment, pos)
            seg_end = (start if start >= 0 else pos) + len(segment)
        else:
            seg_end = segment.end
        pos = seg_end
        ends.add(len(text[:seg_end].rstrip()))
    return frozenset(ends)


def _ends_sentence(text: str, index: int, sentence_ends: frozenset[int]) -> bool:
    """Whether the terminator at *index* ends a stable segmenter sentence."""
    return any(end in sentence_ends for end in _sentence_end_offsets(text, index))


def _sentence_end_offsets(text: str, index: int) -> Iterator[int]:
    """Yield where a sentence with its last mark at *index* can end.

    First right after the mark, then after each closing quote and ``[1]`` that follows it.
    """
    end = index + 1
    yield end
    while end < len(text):
        if text[end] in _SENTENCE_CLOSING_CHARS:
            end += 1
        elif match := _ATTACHED_CITATION_RE.match(text, end):
            end = match.end()
        else:
            return
        yield end


def _sentence_end_extent(text: str, index: int) -> int:
    """Return the offset past *index* and any closers/citations attached to it."""
    # Offsets only grow, so the largest is the last one yielded.
    return max(_sentence_end_offsets(text, index))


def _skip_whitespace(text: str, index: int) -> int:
    while index < len(text) and text[index].isspace():
        index += 1
    return index


def _split_first_phrase(text: str) -> tuple[str, str]:
    """Cut the first piece at a space when there is no punctuation at all.

    The space stays with the first part, so both together are the whole text.
    """
    if len(text) < _FIRST_PHRASE_TARGET_CHARS:
        return "", text

    upper = min(len(text), _FIRST_PHRASE_TARGET_CHARS + 1)
    split_at = -1
    for index in range(upper - 1, _FIRST_PHRASE_MIN_CHARS - 1, -1):
        if text[index].isspace():
            split_at = index + 1
            break
    if split_at < 0:
        return "", text

    while split_at < len(text) and text[split_at].isspace():
        split_at += 1
    return text[:split_at], text[split_at:]


def _token_start(text: str, index: int) -> int:
    """Return the offset where the whitespace-delimited token holding *index* starts."""
    start = index - 1
    while start >= 0 and not text[start].isspace():
        start -= 1
    return start + 1


def _token_prefix(text: str, index: int) -> str:
    """Return the token text before *index*, without leading wrappers."""
    return text[_token_start(text, index) : index].lstrip(_URL_LEADING_WRAPPERS)


def _is_in_token_clause_separator(text: str, index: int) -> bool:
    """Whether the ``,``, ``;`` or ``:`` at *index* is inside a word, as in ``localhost:8080``.

    A character that is not ASCII ends the word, because Chinese and Japanese have no spaces.
    """
    if text[index] not in ",;:" or index + 1 == len(text):
        return False
    next_char = text[index + 1]
    return (
        next_char.isascii()
        and not next_char.isspace()
        and next_char not in _SENTENCE_CLOSING_CHARS
    )


def _is_held_address_separator(text: str, index: int) -> bool:
    """Whether the text ends inside something that may still become an address.

    That is the ``:`` of ``localhost:8080``, a ``.`` of ``support@example.com``, or a mark in a
    URL. The next character settles it. A sentence that ends with an address waits for that long.
    """
    if index + 1 != len(text):
        return False
    prefix = _token_prefix(text, index)
    if text[index] in ".?!:" and _is_url_prefix(prefix):
        return True
    if text[index] == ":":
        return _is_host_token(prefix)
    if text[index] == ".":
        return bool(_EMAIL_PREFIX_RE.match(prefix) or _DOTTED_HOST_PREFIX_RE.match(prefix))
    return False


def _is_host_token(token: str) -> bool:
    return token.lower() == "localhost" or bool(_DOMAIN_TOKEN_RE.match(token))


def _is_url_prefix(token: str) -> bool:
    """Whether *token* is the start of a URL with something after its scheme or host."""
    scheme, sep, rest = token.partition("://")
    if sep:
        return bool(rest) and _is_url_scheme(scheme)
    return bool(_HOST_PATH_TOKEN_RE.match(token))


def _is_url_separator(text: str, index: int) -> bool:
    start = _token_start(text, index) - 1
    token_prefix = text[start + 1 : index].lstrip(_URL_LEADING_WRAPPERS)
    if text[index] == ":" and text[index + 1 : index + 3] == "//":
        scheme = token_prefix
        return _is_url_scheme(scheme)
    if text[index] == ":" and index + 1 == len(text):
        scheme = token_prefix.lower()
        return scheme in _URL_SCHEMES_HELD_FOR_LOOKAHEAD

    scheme, sep, _ = token_prefix.partition("://")
    if sep and _is_url_scheme(scheme):
        return index + 1 < len(text) and not text[index + 1].isspace()

    if text[index] in ".?!" and index + 1 < len(text) and not text[index + 1].isspace():
        end = index + 1
        while end < len(text) and not text[end].isspace():
            end += 1
        token = text[start + 1 : end].lstrip(_URL_LEADING_WRAPPERS)
        # Inside the address only: the last mark in ``(example.com.)`` ends the sentence.
        token_start = end - len(token)
        cleaned_length = len(token.rstrip(_URL_TRAILING_PUNCTUATION))
        if index < token_start + cleaned_length and _looks_like_domain_or_email(token):
            return True

    return False


def _is_url_scheme(scheme: str) -> bool:
    return (
        bool(scheme) and scheme[0].isalpha() and all(ch.isalnum() or ch in "+-." for ch in scheme)
    )


def _looks_like_domain_or_email(token: str) -> bool:
    cleaned = token.rstrip(_URL_TRAILING_PUNCTUATION)
    return bool(
        _DOMAIN_TOKEN_RE.match(cleaned)
        or _HOST_PATH_TOKEN_RE.match(cleaned)
        or _EMAIL_TOKEN_RE.match(cleaned)
    )


def _is_numeric_separator(text: str, index: int) -> bool:
    if text[index] not in ".,．，:":
        return False
    if text[index] == ":" and index > 0 and text[index - 1].isdigit():
        return index + 1 == len(text) or text[index + 1].isdigit()
    if text[index] in ".．,，" and index > 0 and text[index - 1].isdigit():  # noqa: SIM102 nested branches preserve decision context
        # "3." can become "3.5", and "1," can become "1,234".
        if index + 1 == len(text):
            return True
    return (
        index > 0
        and index + 1 < len(text)
        and text[index - 1].isdigit()
        and text[index + 1].isdigit()
    )


def is_word_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"
