"""Tells whether a streamed reply stops in the middle of a Markdown span.

``**bold`` may still become bold and ``[label](htt`` may still become a link, so
text like that is held back until the span closes: once a sentence is spoken it
cannot be rewritten.
"""

from __future__ import annotations

import re

from easycat.text.markdown import _scan_code
from easycat.text.sentences import is_word_char

__all__ = ["markdown_open_state"]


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

        # Two or more in a row are not for this function.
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
    """Whether the ``**`` or ``__`` at *index* can never make text bold, whatever comes later.

    That is so for ``2 ** 3`` with spaces on both sides, and for ``test__one.py`` with letters on
    both sides. At the end of the text we do not know yet.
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
    """Return ``(is_open, awaiting_destination)`` for the links and images in *text*.

    A link is open until its ``)``. ``awaiting_destination`` is True after ``[label]`` at the end
    of the text: only the next character says whether a ``(`` follows.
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
            awaiting_destination = False
            continue

        if ch == "[":
            label_depth = 1
        i += 1

    is_open = label_depth > 0 or awaiting_destination or destination_depth > 0
    return is_open, awaiting_destination


# A blank line ends the paragraph, and an inline code span cannot cross it.
_BLANK_LINE_RE = re.compile(r"\n[ \t]*\r?\n")


def _has_open_inline_code_run(text: str) -> bool:
    """Whether a backtick that is still alone in *text* can start code later.

    After a blank line it cannot, and then neither can the ones before it.
    """
    last_tick = text.rfind("`")
    return last_tick >= 0 and _BLANK_LINE_RE.search(text, last_tick) is None


# Takes the place of finished code. It is neither a letter nor a mark of Markdown.
_CLOSED_CODE_STANDIN = "\ue002"


def _drop_closed_code(text: str) -> tuple[str, bool]:
    """Return *text* without its finished code, and whether the end of it may still be code.

    ``strip_markdown`` finds code with the same :func:`_scan_code`, so both agree. When the last
    part may be code, the text does not matter to the caller and is empty. That is so

    - after three or more backticks, or a ``~~~`` line, that nothing has closed yet;
    - when the text ends with the closing backticks, because more of them can follow and then
      they close nothing.
    """
    kept: list[str] = []
    pos = 0
    for match, tilde_closer in _scan_code(text):
        kept.append(text[pos : match.start()])
        pos = match.end()
        if tilde_closer is not None:
            # More can still follow on the closing line, and then it closes nothing.
            pos = tilde_closer[1]
            if pos == len(text):
                return "", True
            continue
        if match.group("code") is not None:
            if pos == len(text):
                return "", True
            # So that the ``__`` in ``a`x`__bold`` does not look like it is inside a word.
            kept.append(_CLOSED_CODE_STANDIN)
            continue
        if match.group("fence") is not None:
            continue
        if match.group("escape") == "\\`":
            # As above: an escaped backtick is no letter.
            kept.append(_CLOSED_CODE_STANDIN)
            continue
        token = match.group(0)
        if match.group("escape") is None and len(token) >= 3:
            return "", True
        kept.append(token)
    kept.append(text[pos:])
    return "".join(kept), False


def markdown_open_state(text: str) -> tuple[bool, bool]:
    """Return ``(is_open, awaiting_link_destination)`` for a reply that is still coming in.

    ``is_open`` is True when later text can change how this text reads, so it must not be spoken
    yet. ``awaiting_link_destination`` is True when the only reason is a ``[label]`` at the end:
    then the next character that is not a space settles it.
    """
    normalized, code_open = _drop_closed_code(text)
    if code_open or _has_open_inline_code_run(normalized):
        return True, False

    for delimiter in ("**", "__"):
        if _count_pairable_double_delimiters(normalized, delimiter) % 2 == 1:
            return True, False
    # ``strip_markdown`` reads any two ``~~`` as a pair, so all of them count.
    if normalized.count("~~") % 2 == 1:
        return True, False

    link_open, awaiting_destination = _scan_markdown_link_or_image(normalized)

    emphasis_open = _has_unclosed_single_emphasis(
        normalized, "*"
    ) or _has_unclosed_single_emphasis(normalized, "_")

    is_open = link_open or emphasis_open
    return is_open, awaiting_destination and not emphasis_open
