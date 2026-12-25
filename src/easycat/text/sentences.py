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


# sentencesplit's ``segment_with_lookahead`` probes tiny suffixes to
# detect whether the final boundary could still shift once more streaming
# text arrives (e.g. "GPT 3." might become "GPT 3.5").
_SENTENCE_SEGMENTER = sentencesplit.Segmenter(language="en", clean=False)


def split_at_sentence_boundaries(text: str) -> tuple[str, str]:
    """Split text at the last stable sentence boundary.

    Returns ``(ready_text, remaining_buffer)``.  ``ready_text`` contains
    complete sentences safe to send to TTS; ``remaining_buffer`` holds
    trailing text whose sentence boundary could still shift as more
    streaming text arrives.  Callers must flush the buffer when the
    stream ends.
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
    # The segmenter ends a sentence at any "?" / "!", even inside a URL
    # (``https://example.com/search?q=cats``).  A cut with no whitespace on
    # either side inside a URL is not a sentence end: keep the URL whole.
    while _is_url_cut(text, last_start):
        last_index -= 1
        if last_index == 0:
            return "", text
        last_start = _segment_start(text, result.segments, last_index)
    if last_start > 0 and text[last_start - 1] in _SENTENCE_END_OR_CLOSING_CHARS:
        # The segmenter can leave a closing quote or citation that it has
        # not yet attached at the start of the held tail (``'Hi." Then'``);
        # keep it with the sentence it closes.
        last_start = _skip_whitespace(text, _sentence_end_extent(text, last_start - 1))
    return text[:last_start], text[last_start:]


def _segment_start(text: str, segments: list[str] | list[TextSpan], index: int) -> int:
    """Return the offset in *text* where ``segments[index]`` starts."""
    segment = segments[index]
    if isinstance(segment, str):
        # Plain string segments (``clean=False``) tile *text*, so a segment
        # starts where the suffix made of it and the later ones begins.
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


# Minimum length (in stripped characters) the first clause must reach before
# it is shipped on its own; below this we wait for the full sentence so a
# clipped opener like "Sure," is never sent to TTS by itself.
_FIRST_CLAUSE_MIN_CHARS = 12

# If a model streams a long opener without punctuation, cap how much text the
# first TTS payload waits for.  The split still happens only at a word boundary
# and only after a useful phrase has accumulated; later payloads continue to
# use full-sentence granularity.
_FIRST_PHRASE_TARGET_CHARS = 48
_FIRST_PHRASE_MIN_CHARS = 24

# Clause boundaries used only for the first payload of a turn: the sentence
# terminators ``split_at_sentence_boundaries`` honours plus mid-sentence
# punctuation (comma/semicolon/colon) that marks a natural early pause.
_FIRST_CLAUSE_BOUNDARY_CHARS = ".!?。！？．,;:"
# The sentence-terminator subset of the boundaries above.  Unlike the cheap
# ``,``/``;``/``:`` test, these only count when the sentence segmenter agrees
# the sentence ends there, so abbreviation periods ("Dr.", "e.g.", "U.S.",
# "a.m.") are not mistaken for clause boundaries.
_FIRST_CLAUSE_SENTENCE_TERMINATORS = ".!?。！？．"
# Closing quotes/brackets the segmenter keeps attached to a sentence end
# (``"Hello."`` / ``(example.com.)``); a terminator followed only by these is
# still at that sentence's end.
_SENTENCE_CLOSING_CHARS = ")]}\"'`”’»」』）】"
# A bracketed numeric citation or footnote marker (``[1]``, ``[12]``,
# ``[^1]``) written directly after a sentence end belongs to that sentence,
# like a closing quote does.
_ATTACHED_CITATION_RE = re.compile(r"\[\^?\d+\]")
_SENTENCE_END_OR_CLOSING_CHARS = _FIRST_CLAUSE_SENTENCE_TERMINATORS + _SENTENCE_CLOSING_CHARS
_URL_SCHEMES_HELD_FOR_LOOKAHEAD = frozenset({"ftp", "ftps", "http", "https", "ws", "wss"})
_URL_LEADING_WRAPPERS = "([{<\"'`"
_URL_TRAILING_PUNCTUATION = ".,;:!?)]}\"'`"

# Recognizes a scheme-less hostname (``example.com``, ``www.example.com``) or
# an email address (``user@example.com``) as a whole token, so the internal
# ``.`` separators are not mistaken for clause terminators.  The final label
# must be at least two letters (a plausible TLD) so short abbreviation-style
# tokens like ``U.S.`` or ``e.g.`` are not swept up.
_HOSTNAME_PATTERN = r"(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}"
_DOMAIN_TOKEN_RE = re.compile(rf"^{_HOSTNAME_PATTERN}$", re.IGNORECASE)
# A scheme-less URL with a path (``example.com/watch?v=abc123``): its ``.`` /
# ``?`` / ``!`` separators are not sentence or clause ends either.
_HOST_PATH_TOKEN_RE = re.compile(rf"^{_HOSTNAME_PATTERN}(?::\d+)?/\S*$", re.IGNORECASE)
_EMAIL_TOKEN_RE = re.compile(
    r"^[a-z0-9._%+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}$", re.IGNORECASE
)
# What precedes a ``.`` that ends the buffer inside an email address or a
# dotted hostname (``support@example`` / ``www.example``), see
# ``_is_held_address_separator``.  A lone word (``for example``) or a handle
# (``@example``) does not match, so an ordinary sentence end is not held.
_EMAIL_PREFIX_RE = re.compile(r"^[a-z0-9._%+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)*$", re.IGNORECASE)
_DOTTED_HOST_PREFIX_RE = re.compile(r"^[a-z0-9-]+(?:\.[a-z0-9-]+)+$", re.IGNORECASE)


def split_first_clause(text: str) -> tuple[str, str]:
    """Split text at the first natural clause boundary.

    Returns ``(ready_text, remaining_buffer)``.  Used only for the *first*
    TTS payload of a turn to cut time-to-first-audio: emit at the first
    clause boundary (``,``/``;``/``:`` plus the sentence terminators
    :func:`split_at_sentence_boundaries` honours) instead of waiting for a
    full sentence.

    ``ready_text`` is non-empty only when the clause has at least
    ``_FIRST_CLAUSE_MIN_CHARS`` stripped characters, so a clipped opener
    like ``"Sure,"`` is never shipped on its own; in that case ``("",
    text)`` is returned and the caller falls back to full-sentence
    splitting.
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
        # Keep closing quotes/brackets and attached citations with the clause
        # they close, and include any trailing whitespace so the remaining
        # buffer starts at the next clause's first non-space character.
        end = _skip_whitespace(text, _sentence_end_extent(text, i))
        ready = text[:end]
        if len(ready.strip()) < _FIRST_CLAUSE_MIN_CHARS:
            # Too short to ship on its own; keep scanning for a later boundary.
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
    """Whether the sentence terminator at *index* may end the first clause.

    A terminator only counts when the segmenter also ends a stable sentence
    there, so an abbreviation period (``"Dr."``, ``"e.g."``, ``"a.m."``) or a
    trailing terminator that could still shift once more text arrives is not
    a boundary.  *sentence_ends* lazily returns the
    :func:`_stable_sentence_ends` offsets for *text*.
    """
    if _is_held_initial_period(text, index):
        return False
    return _ends_sentence(text, index, sentence_ends())


def _is_held_initial_period(text: str, index: int) -> bool:
    """Whether the ``.`` at *index* ends the buffer right after a lone letter.

    A streamed delta can stop exactly at the first period of a dotted
    abbreviation or initial (``"tools e."`` before ``"g. hammers"`` arrives,
    ``"10 a."`` before ``"m."``), and the segmenter then reports a finished
    sentence.  Hold such a period until a later non-space character arrives;
    from then on the segmenter decides as usual.  The trade-off is that a
    genuine sentence ending in a one-letter word (``"I chose option a."``)
    also waits for the next delta, or for the end-of-stream flush.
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
    """Return offsets where the segmenter ends a sentence that cannot shift.

    Each offset is the segment's end with trailing whitespace ignored.  The
    final segment is excluded when the segmenter wants more lookahead (for
    example a buffer ending in ``"Dr."``), matching what
    :func:`split_at_sentence_boundaries` would hold back.
    """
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
    """Yield candidate sentence ends for the boundary character at *index*.

    The first offset is just past *index*; each further one extends past a
    directly following closing quote/bracket (``_SENTENCE_CLOSING_CHARS``) or
    bracketed numeric citation (``[1]``, ``[^1]``), since the segmenter keeps
    those with the sentence they close.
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
    """Bound the first TTS payload when streamed text has no punctuation.

    Once at least ``_FIRST_PHRASE_TARGET_CHARS`` are buffered, split at the
    latest whitespace at or before that target.  Requiring a boundary after
    ``_FIRST_PHRASE_MIN_CHARS`` avoids shipping a tiny prefix before a long
    URL, identifier, or unbroken word.  The whitespace stays with the ready
    prefix so concatenating the returned pair reproduces the input exactly.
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
    """Whether the ``,``/``;``/``:`` at *index* sits inside a token.

    A clause boundary is followed by whitespace, a closing quote/bracket, or
    the end of the buffer.  Any other ASCII character directly after it
    means the punctuation is part of a token (``localhost:8080``,
    ``nginx:latest``, ``std::vector``, ``foo,bar``), so it is not an early
    pause.  Non-ASCII followers still count as a boundary, so CJK text
    written with ASCII punctuation and no spaces keeps its early split.  At
    the end of the buffer see :func:`_is_held_address_separator`.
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
    """Whether the separator ending the buffer at *index* may continue an address.

    A streamed delta can stop right after a separator inside an address,
    where the segmenter or the clause scan would see a boundary:

    - the ``:`` of ``localhost:8080`` or ``example.com:8080``, before the
      port;
    - a ``.`` of ``support@example.com`` or ``www.example.com``, before the
      next label.  ``support@example.`` is never a whole address, and a
      dotted host may still grow (``example.com`` → ``example.com.au``);
    - a ``.`` / ``?`` / ``!`` / ``:`` inside a URL (``https://...`` or
      ``example.com/...``), such as the ``?`` that starts a query string.

    Hold such a separator for the next delta instead of ending the clause
    or sentence there; any following character, whitespace included,
    settles it.  The cost is one delta of latency for a clause or sentence
    that really ends with a hostname or an email address.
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
        # Only protect a separator inside the matched address; a
        # sentence-ending "." / "?" in the stripped trailing punctuation
        # ("(example.com.)") is a real boundary.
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
        # At the end of a streaming buffer, a digit-preceded separator may
        # still become part of a number once the next delta arrives: a
        # decimal separator (for example "3." followed by "5") or a
        # thousands separator (for example "1," followed by "234").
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
