"""Tells whether a streamed reply stops in the middle of a Markdown span.

``**bold`` may still become bold and ``[label](htt`` may still become a link, so
text like that is held back until the span closes: once a sentence is spoken it
cannot be rewritten.
"""

from __future__ import annotations

import re

from easycat.strip_markdown import _scan_code
from easycat.text.sentences import is_word_char

__all__ = ["has_unclosed_markdown_delimiters", "markdown_open_state"]


def _has_unclosed_single_emphasis(text: str, delimiter: str) -> bool:
    """Detect unclosed single-char emphasis delimiters (* / _) in text."""
    open_count = 0
    i = 0
    length = len(text)
    while i < length:
        ch = text[i]
        if ch == "\\":
            i += 2  # Skip escaped character (if any).
            continue
        if ch != delimiter:
            i += 1
            continue

        prev_char = text[i - 1] if i > 0 else ""
        next_char = text[i + 1] if i + 1 < length else ""

        # Ignore repeated runs (** / __ / *** / ___); those are handled
        # elsewhere.
        if prev_char == delimiter or next_char == delimiter:
            i += 1
            continue

        is_open = (not is_word_char(prev_char)) and bool(next_char) and not next_char.isspace()
        is_close = bool(prev_char) and not prev_char.isspace() and (not is_word_char(next_char))

        if is_close and open_count > 0:
            open_count -= 1
        elif is_open:
            open_count += 1
        i += 1

    return open_count > 0


def _is_inert_double_delimiter(text: str, index: int, delimiter: str) -> bool:
    """Whether the ``**`` / ``__`` at *index* can never take part in emphasis.

    Only an exact two-character run qualifies, and only when the flanking
    rules ``strip_markdown`` applies to both the bold and the italic
    patterns rule it out for good, whatever text arrives later:

    - ``**`` with whitespace on both sides (the spaced operator in
      ``2 ** 3``): bold needs a non-space after an opener and before a
      closer, and italic ``*`` never uses a ``*`` next to another.
    - ``__`` with a word character on both sides (``test__one.py``): bold
      and italic underscores both need a non-word character before an
      opener and after a closer.

    A run at the end of the text is never inert: its next character is
    still unknown.
    """
    char = delimiter[0]
    end = index + len(delimiter)
    if end >= len(text) or text[end] == char or (index > 0 and text[index - 1] == char):
        return False
    prev_char = text[index - 1] if index > 0 else " "
    next_char = text[end]
    if char == "*":
        return prev_char.isspace() and next_char.isspace()
    return is_word_char(prev_char) and is_word_char(next_char)


def _count_pairable_double_delimiters(text: str, delimiter: str) -> int:
    """Count ``**`` / ``__`` runs as ``str.count`` does, minus inert ones."""
    count = 0
    index = text.find(delimiter)
    while index >= 0:
        if not _is_inert_double_delimiter(text, index, delimiter):
            count += 1
        index = text.find(delimiter, index + len(delimiter))
    return count


def _scan_markdown_link_or_image(text: str) -> tuple[bool, bool]:
    """Scan ``text`` for incomplete markdown link/image spans.

    Returns ``(is_open, awaiting_destination)``:

    - ``is_open`` is ``True`` when a link/image span is still incomplete
      (an unbalanced label ``[``, a closed label ``[label]`` whose
      destination has not yet been observed, or an unbalanced destination
      ``(``).
    - ``awaiting_destination`` is ``True`` only for the specific case of a
      trailing closed label ``[label]`` whose next non-space character has
      not yet arrived — i.e. the span is open *solely* because we cannot
      yet tell whether a ``(destination)`` follows.  This is the one open
      case that a non-``(`` continuation can disambiguate, so the streaming
      path treats it differently from genuinely-open emphasis/code spans.

    Intentionally conservative for streaming safety: any trailing
    ``[label]`` without a resolved destination is treated as still-open
    until a non-link continuation is observed.
    """
    label_depth = 0
    awaiting_destination = False
    destination_depth = 0
    i = 0
    length = len(text)

    while i < length:
        ch = text[i]

        if ch == "\\":
            i += 2
            continue

        if destination_depth > 0:
            if ch == "(":
                destination_depth += 1
            elif ch == ")":
                destination_depth -= 1
            i += 1
            continue

        if label_depth > 0:
            if ch == "[":
                label_depth += 1
            elif ch == "]":
                label_depth -= 1
                if label_depth == 0:
                    awaiting_destination = True
            i += 1
            continue

        if awaiting_destination:
            if ch.isspace():
                i += 1
                continue
            if ch == "(":
                awaiting_destination = False
                destination_depth = 1
                i += 1
                continue
            # Closed bracket not followed by destination: not a markdown
            # link.
            awaiting_destination = False
            continue

        if ch == "[":
            label_depth = 1
        i += 1

    is_open = label_depth > 0 or awaiting_destination or destination_depth > 0
    return is_open, awaiting_destination


def _has_unclosed_markdown_link_or_image(text: str) -> bool:
    """Detect incomplete markdown link/image spans in ``text``."""
    return _scan_markdown_link_or_image(text)[0]


# A blank line ends the paragraph, and an inline code span cannot cross it.
_BLANK_LINE_RE = re.compile(r"\n[ \t]*\r?\n")


def _has_open_inline_code_run(text: str) -> bool:
    """Return True when an unpaired backtick run could still open a code span.

    *text* has its closed code spans already removed, so every backtick left
    is part of a run with no closing run of the same length yet.  A later
    delta could still close such a run and turn the text after it into code,
    unless a blank line follows it: a span cannot cross a paragraph break, so
    that run is literal for good.  Only the last leftover run needs checking:
    if a blank line follows it, one follows every earlier run too.
    """
    last_tick = text.rfind("`")
    return last_tick >= 0 and _BLANK_LINE_RE.search(text, last_tick) is None


# Stands in for a closed inline code span in ``_drop_closed_code``: a private
# use character, so it is neither a word character nor a markdown delimiter.
_CLOSED_CODE_STANDIN = "\ue002"


def _drop_closed_code(text: str) -> tuple[str, bool]:
    """Remove closed code and escaped backticks; report whether code may be open.

    Scans with ``strip_markdown``'s own ``_scan_code``, which finds fenced
    blocks, inline spans and backslash escapes in one left-to-right pass, so a
    fence that opens inside an already-open inline span is span content and an
    escaped backtick can neither open nor close either.  Closed blocks and
    spans are dropped, and so is an escaped backtick (``\\` ``): it is literal
    text, so it neither pairs with a run nor counts as an open one.  Other
    escapes and unpaired backtick runs are kept for the open-run check.

    The scan stops early, reporting code as open (and returning no text, as
    the caller needs none), where a later delta could still change how the
    buffered backticks pair:

    - An unpaired run of three or more backticks, or a tilde fence opener with
      no closing line: no closer follows it yet, and a later one would close
      it as a fence.  Stopping there keeps a
      long fenced block cheap to recheck while it streams.
    - An inline span whose closing run ends the text: the run may still grow,
      and a longer run no longer closes the span.  A span holding a
      ```` ``` ```` then loses to a fence that the grown run closes, and its
      opener becomes a literal backtick, so text already split off inside
      the span would be rewritten.
    """
    kept: list[str] = []
    pos = 0
    for match, tilde_closer in _scan_code(text):
        kept.append(text[pos : match.start()])
        pos = match.end()
        if tilde_closer is not None:
            # A closed tilde fence is dropped whole.  While its closing line
            # ends the text, a later delta may still extend that line into
            # block content, so the fence counts as open.
            pos = tilde_closer[1]
            if pos == len(text):
                return "", True
            continue
        if match.group("code") is not None:
            if pos == len(text):
                return "", True
            # Keep a non-word stand-in where the span was, as ``strip_markdown``
            # protects code with a placeholder: the flanks of a ``**`` / ``__``
            # next to a span must not see the words on its far side as
            # neighbours (``a`x`__bold``).
            kept.append(_CLOSED_CODE_STANDIN)
            continue
        if match.group("fence") is not None:
            continue
        if match.group("escape") == "\\`":
            # An escaped backtick is a literal, non-word character once
            # stripped; keep a stand-in so ``**`` / ``__`` flanks see it.
            kept.append(_CLOSED_CODE_STANDIN)
            continue
        token = match.group(0)
        if match.group("escape") is None and len(token) >= 3:
            return "", True
        kept.append(token)
    kept.append(text[pos:])
    return "".join(kept), False


def markdown_open_state(text: str) -> tuple[bool, bool]:
    """Best-effort markdown openness check for a rolling streaming buffer.

    Returns ``(is_open, awaiting_link_destination)``:

    - ``is_open`` is ``True`` when any markdown span (fenced/inline code,
      ``**``/``__``/``~~`` runs, single ``*``/``_`` emphasis, or a
      link/image) is still unfinished, so later deltas could rewrite
      already-buffered text and emission must be deferred.
    - ``awaiting_link_destination`` is ``True`` only when the *sole* reason
      the buffer is open is a trailing closed label ``[label]`` whose
      ``(destination)`` (or lack thereof) has not yet arrived.  In that
      case any non-space, non-``(`` continuation disambiguates the span,
      so the streaming path can recheck eagerly rather than waiting for a
      markdown-closer character.

    The streaming path defers sentence emission while markdown delimiters
    are still open so later deltas cannot rewrite already-emitted text.
    """
    # Remove closed fenced blocks and inline-code spans so markdown chars
    # inside code do not affect emphasis/link-state tracking.  Spans pair the
    # CommonMark way, with the same scan ``strip_markdown`` uses: a run of N
    # backticks closes at the next run of exactly N, so ``co`de`` is one
    # closed span and the lone backtick inside it is content.
    normalized, code_open = _drop_closed_code(text)
    if code_open or _has_open_inline_code_run(normalized):
        return True, False

    # A literal run that can never open or close emphasis (``test__one.py``,
    # ``2 ** 3``) must not hold the window open for the rest of the turn.
    # ``strip_markdown`` pairs any two ``~~`` (no flanking rules), so every
    # ``~~`` still counts.
    for delimiter in ("**", "__"):
        if _count_pairable_double_delimiters(normalized, delimiter) % 2 == 1:
            return True, False
    if normalized.count("~~") % 2 == 1:
        return True, False

    link_open, awaiting_destination = _scan_markdown_link_or_image(normalized)

    emphasis_open = _has_unclosed_single_emphasis(
        normalized, "*"
    ) or _has_unclosed_single_emphasis(normalized, "_")

    is_open = link_open or emphasis_open
    # The awaiting-destination shortcut only applies when nothing else
    # holds the window open; an unclosed emphasis span still needs a
    # genuine closer.
    return is_open, awaiting_destination and not emphasis_open


def has_unclosed_markdown_delimiters(text: str) -> bool:
    """Best-effort check for unfinished markdown spans in a rolling buffer.

    The streaming path defers sentence emission while markdown delimiters
    are still open so later deltas cannot rewrite already-emitted text.
    """
    return markdown_open_state(text)[0]
