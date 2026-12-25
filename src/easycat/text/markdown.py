"""Takes the Markdown out of a reply, so that the bot does not say "star star".

:func:`strip_markdown` runs one regular expression after the other over the text, most of them
defined at the top. Code and link addresses are taken out first and put back at the end, because
a ``*`` or ``_`` in them is no markup. The rules follow the CommonMark specification.
"""

from __future__ import annotations

import re
import string
from bisect import bisect_right
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import partial

# A heading with a line of ``=`` under it. (With ``---`` it is a horizontal rule already.)
# It starts at the last letter of the line above, so that a lone ``===`` stays as it is.
_SETEXT_H1_UNDERLINE_RE = re.compile(r"(\S[ \t]*\r?\n) {0,3}=+[ \t]*(?=\r?$)", re.MULTILINE)


def _extract_fenced_code(match: re.Match[str]) -> str:
    """Extract the body of a fenced code block, discarding the fence markers."""
    body = match.group("fence")
    # Strip the optional language identifier on the first line
    lines = body.split("\n", 1)
    if len(lines) == 2:
        return lines[1].strip()
    return body.strip()


# Finds code: ```` ``` ```` blocks, ``~~~`` blocks and `inline` code. One pattern for all of
# them, read from left to right, because whichever starts first owns the backticks inside it.
#
# - ``escape``: a backslash and the next character, so that an escaped backtick starts nothing.
# - ``fence``: a block of three or more backticks. When text follows the closing backticks on the
#   same line, exactly three close it and the rest may open the next block.
# - ``tildes``: only the first line of a ``~~~`` block. :func:`_scan_code` finds its last line,
#   because a search from every such line would be quadratic.
# - ``code``: one or two backticks up to the next run of the same length, but not across a blank
#   line or the start of a block.
# - Backticks that nothing closes are taken as a whole, so no search starts in their middle.
_CODE_SPAN_RE = re.compile(
    r"(?P<escape>\\[\\`])"
    r"|```(?P<fence>[\s\S]*?)```(?:`*(?=[ \t]*(?:\r?\n|$))|(?=```)|`*)"
    r"|(?m:^) {0,3}(?P<tildes>~{3,})"
    r"|(?P<run>``?)(?!`)"
    r"(?P<code>(?:[^\n]|\n(?![ \t]*\r?\n)(?! {0,3}`{3,}[^`\r\n]*(?:\r?\n|$))(?! {0,3}~{3,}))+?)"
    r"(?<!`)(?P=run)(?!`)"
    r"|`+"
)
_TILDE_FENCE_CLOSER_RE = re.compile(r"^ {0,3}(~{3,})[ \t]*(?=\r?$)", re.MULTILINE)
_CODE_SPAN_LINE_ENDING_RE = re.compile(r"\r\n|\r|\n")
_BOLD_ASTERISK_RE = re.compile(r"\*\*(?=\S)([\s\S]+?)(?<=\S)\*\*")
# Not inside a word: ``foo__bar__baz`` keeps its underscores.
_BOLD_UNDERSCORE_RE = re.compile(r"(?<!\w)__(?=\S)([\s\S]+?)(?<=\S)__(?!\w)")
# One ``*`` alone. The ``**`` in ``2 ** 3 ** 4`` is not italic.
_ITALIC_ASTERISK_RE = re.compile(r"(?<![\w*])\*(?![\s*])(.+?)(?<![\s*])\*(?![\w*])")
_ITALIC_UNDERSCORE_RE = re.compile(r"(?<!\w)_(?=\S)(.+?)(?<=\S)_(?!\w)")
_STRIKETHROUGH_RE = re.compile(r"~~(.+?)~~")
# A heading may be inside a quote (``> # Title``). The quote marks are removed later.
_QUOTE_PREFIX = r"(?:>[ \t]*)*"
# The start of a heading, with the number of a title such as ``## 1. Setup``.
_HEADING_RE = re.compile(
    rf"^({_QUOTE_PREFIX})#{{1,6}}(\s+)(?:(\d{{1,3}})\.(?=[ \t]))?", re.MULTILINE
)
# A whole heading line, to remove the ``#`` at its end (``# Title #``) as well.
_HEADING_LINE_RE = re.compile(rf"^({_QUOTE_PREFIX}#{{1,6}}[ \t])([^\r\n]*)", re.MULTILINE)
_BLOCKQUOTE_RE = re.compile(r"^(?:>[ \t]*)+", re.MULTILINE)
# ``[ ]`` or ``[x]`` after the mark of a list item. ``- [1] source`` is text.
_TASK_CHECKBOX = r"\[[ \txX]\][ \t]+"
_UNORDERED_LIST_RE = re.compile(rf"^(\s*)[-*+](?:[ \t]+{_TASK_CHECKBOX}|\s+)", re.MULTILINE)
# At most three digits, because "2026. We launched" is a sentence. No line break may follow,
# because ``42.`` alone on a line is text.
_ORDERED_LIST_RE = re.compile(rf"^(\s*)\d{{1,3}}\.[ \t]+(?:{_TASK_CHECKBOX})?", re.MULTILINE)
# Three or more ``-``, ``*`` or ``_`` alone on a line, also with spaces between them.
_HR_RE = re.compile(r"^ {0,3}([-*_])(?:[ \t]*\1){2,}\s*$", re.MULTILINE)
_EXCESS_BLANK_LINES_RE = re.compile(r"\n{3,}")
_WS_RE = re.compile(r"\s+")
_DUNDER_NAME_RE = re.compile(r"^__([A-Za-z][A-Za-z0-9_]*)__$")
# What stands in the text for code that was taken out: a number between two characters that
# have no meaning anywhere. They are removed from the input, so a reply cannot fake one.
_CODE_TOKEN_OPEN = "\ue002"
_CODE_TOKEN_CLOSE = "\ue003"
_CODE_TOKEN_RE = re.compile(rf"{_CODE_TOKEN_OPEN}(\d+){_CODE_TOKEN_CLOSE}")
# ``\*`` means a plain ``*``. Each escaped character is replaced by one from this private range
# while the patterns run, and comes back at the end without its backslash.
_ESCAPED_STANDIN_BASE = 0xE100
_ESCAPED_STANDINS = {char: chr(_ESCAPED_STANDIN_BASE + ord(char)) for char in string.punctuation}
_ESCAPED_BACKTICK = _ESCAPED_STANDINS["`"]
_ESCAPED_EMPHASIS_RE = re.compile(r"\\([\\*_])")
_ESCAPED_PUNCTUATION_RE = re.compile(rf"\\([{re.escape(string.punctuation)}])")
_RESTORE_ESCAPED_EMPHASIS = str.maketrans(
    {standin: char for char, standin in _ESCAPED_STANDINS.items()}
)
_SENTINEL_CHARS_RE = re.compile(
    f"[{_CODE_TOKEN_OPEN}{_CODE_TOKEN_CLOSE}{''.join(_ESCAPED_STANDINS.values())}]"
)

_SHORT_CODE_MAX_CHARS = 24

# In this order, because ``!==`` contains ``==``.
_MULTI_CHAR_CODE_SPEECH: tuple[tuple[str, str], ...] = (
    ("!==", "not equals equals"),
    ("===", "triple equals"),
    ("==", "equals equals"),
    ("!=", "not equals"),
    (">=", "greater than or equal to"),
    ("<=", "less than or equal to"),
    ("=>", "arrow"),
    ("->", "arrow"),
    ("::", "double colon"),
    ("&&", "and and"),
    ("||", "or or"),
    ("**", "star star"),
)

_SINGLE_CHAR_CODE_SPEECH: dict[str, str] = {
    "(": "open paren",
    ")": "close paren",
    "[": "open bracket",
    "]": "close bracket",
    "{": "open brace",
    "}": "close brace",
    "<": "less than",
    ">": "greater than",
    "_": "underscore",
    "*": "star",
    "/": "slash",
    "\\": "backslash",
    "|": "pipe",
    "&": "ampersand",
    "+": "plus",
    "-": "minus",
    "=": "equals",
    ".": "dot",
    ",": "comma",
    ":": "colon",
}
_CODE_SPEECH_CHARACTERS = frozenset(_SINGLE_CHAR_CODE_SPEECH)


def _stash_code_spans(
    code_spans: list[str],
    fenced_extractor: Callable[[re.Match[str]], str],
    inline_extractor: Callable[[re.Match[str]], str],
) -> Callable[[re.Match[str]], str]:
    """Take the code out of *text* and keep it in *code_spans*, with a placeholder in its place."""

    def _replace(match: re.Match[str]) -> str:
        if match.group("fence") is not None:
            extractor = fenced_extractor
        elif match.group("code") is not None:
            extractor = inline_extractor
        elif match.group("escape") == "\\`":
            return _ESCAPED_BACKTICK
        else:
            return match.group(0)
        code_spans.append(extractor(match))
        return f"{_CODE_TOKEN_OPEN}{len(code_spans) - 1}{_CODE_TOKEN_CLOSE}"

    return _replace


def _scan_code(text: str) -> Iterator[tuple[re.Match[str], tuple[int, int] | None]]:
    """Yield what :data:`_CODE_SPAN_RE` finds, from left to right.

    With a ``~~~`` line that has a closing line comes the ``(start, end)`` of that line, and the
    search goes on after it. With everything else comes None.
    """
    closers = [
        (match.start(), match.end(), len(match.group(1)))
        for match in _TILDE_FENCE_CLOSER_RE.finditer(text)
    ]
    closer_starts = [start for start, _, _ in closers]
    # The longest closing line after each point, so that a longer opening line is no search.
    longest_ahead = [0] * (len(closers) + 1)
    for index in range(len(closers) - 1, -1, -1):
        longest_ahead[index] = max(closers[index][2], longest_ahead[index + 1])
    pos = 0
    while (match := _CODE_SPAN_RE.search(text, pos)) is not None:
        pos = match.end()
        tildes = match.group("tildes")
        index = bisect_right(closer_starts, match.start()) if tildes else len(closers)
        if tildes is None or longest_ahead[index] < len(tildes):
            yield match, None
            continue
        # A closer exists, and each one skipped here lies inside this block.
        while closers[index][2] < len(tildes):
            index += 1
        start, pos, _ = closers[index]
        yield match, (start, pos)


def _stash_code(
    text: str,
    code_spans: list[str],
    fenced_extractor: Callable[[re.Match[str]], str],
    inline_extractor: Callable[[re.Match[str]], str],
    tilde_code: Callable[[str], str],
) -> str:
    """Stash every code span and fenced block of *text* behind a placeholder."""
    replace = _stash_code_spans(code_spans, fenced_extractor, inline_extractor)
    if "~~~" not in text:
        return _CODE_SPAN_RE.sub(replace, text)

    parts: list[str] = []
    pos = 0
    for match, closer in _scan_code(text):
        parts.append(text[pos : match.start()])
        pos = match.end()
        if closer is None:
            parts.append(replace(match))
            continue
        # The opener line's tail is the info string; the block body follows it.
        _, _, body = text[pos : closer[0]].partition("\n")
        code_spans.append(tilde_code(body.strip()))
        parts.append(f"{_CODE_TOKEN_OPEN}{len(code_spans) - 1}{_CODE_TOKEN_CLOSE}")
        pos = closer[1]
    parts.append(text[pos:])
    return "".join(parts)


def _extract_inline_code(match: re.Match[str]) -> str:
    # A line break inside code counts as a space.
    code = _CODE_SPAN_LINE_ENDING_RE.sub(" ", match.group("code"))
    # One space on each side does not count. It lets code start with a backtick.
    if code.startswith(" ") and code.endswith(" ") and code.strip(" "):
        return code[1:-1]
    return code


def _strip_heading_closing_sequence(match: re.Match[str], *, allow_at_text_end: bool) -> str:
    """Remove the ``#`` at the end of a heading line, as in ``# Title #``.

    Only after a space: ``# I love C#`` keeps its ``#``. With *allow_at_text_end* off, a line that
    ends with the text stays as it is, because more of it may follow.
    """
    if not allow_at_text_end and match.end() == len(match.string):
        return match.group(0)
    opener, rest = match.group(1), match.group(2)
    body = rest.rstrip(" \t")
    content = body.rstrip("#")
    if len(content) == len(body) or (content and content[-1] not in " \t"):
        return match.group(0)
    content = content.rstrip(" \t")
    # ``# #`` is an empty heading: nothing in it is speakable.
    return f"{opener}{content}" if content else ""


def _protect_escaped_emphasis(match: re.Match[str]) -> str:
    char = match.group(1)
    # A ``\\`` pair stays as written until the link pass has read it.
    return match.group(0) if char == "\\" else _ESCAPED_STANDINS[char]


def _protect_escaped_punctuation(match: re.Match[str]) -> str:
    return _ESCAPED_STANDINS[match.group(1)]


def _strip_heading_opener(match: re.Match[str]) -> str:
    """Remove the ``#`` at the start of a heading, but not the quote marks before it.

    A number after it (``## 1. Setup``) is hidden from the list pattern: it is no list item.
    """
    quote, space, number = match.groups()
    if number is None:
        return quote
    if space.strip(" \t"):
        return f"{quote}{number}."
    return f"{quote}{number}{_ESCAPED_STANDINS['.']}"


def _restore_code_spans(text: str, code_spans: list[str]) -> str:
    """Restore stashed code spans in a single pass over *text*."""
    if not code_spans:
        return text

    # A longer number is not ours. ``int()`` also refuses very long ones with a ValueError.
    max_width = len(str(len(code_spans) - 1))

    def _replace(match: re.Match[str]) -> str:
        digits = match.group(1)
        if len(digits) > max_width:
            return match.group(0)
        idx = int(digits)
        if idx >= len(code_spans):
            return match.group(0)
        return code_spans[idx]

    return _CODE_TOKEN_RE.sub(_replace, text)


def _normalize_short_code_for_tts(code: str) -> str:
    """Convert short code snippets to speech-friendly text."""
    snippet = code.strip()
    if not snippet:
        return snippet
    if "\n" in snippet or "\r" in snippet or len(snippet) > _SHORT_CODE_MAX_CHARS:
        return code

    dunder_match = _DUNDER_NAME_RE.fullmatch(snippet)
    if dunder_match:
        dunder_name = dunder_match.group(1).replace("_", " ")
        return f"dunder {dunder_name}".strip()
    if _CODE_SPEECH_CHARACTERS.isdisjoint(snippet):
        return snippet if _WS_RE.search(snippet) is None else _WS_RE.sub(" ", snippet).strip()

    normalized = snippet
    for pattern, spoken in _MULTI_CHAR_CODE_SPEECH:
        normalized = normalized.replace(pattern, f" {spoken} ")

    normalized_chars: list[str] = []
    for ch in normalized:
        char_spoken = _SINGLE_CHAR_CODE_SPEECH.get(ch)
        if char_spoken is None:
            normalized_chars.append(ch)
            continue
        normalized_chars.append(f" {char_spoken} ")

    normalized = "".join(normalized_chars)
    normalized = _WS_RE.sub(" ", normalized).strip()
    return normalized if normalized else code


def _extract_fenced_code_for_tts(match: re.Match[str]) -> str:
    return _normalize_short_code_for_tts(_extract_fenced_code(match))


def _extract_inline_code_for_tts(match: re.Match[str]) -> str:
    return _normalize_short_code_for_tts(_extract_inline_code(match))


def _is_escaped(text: str, idx: int) -> bool:
    """Return True when character at *idx* is escaped by an odd '\' run."""
    backslashes = 0
    i = idx - 1
    while i >= 0 and text[i] == "\\":
        backslashes += 1
        i -= 1
    return backslashes % 2 == 1


class _DelimiterScanner:
    """Index balanced delimiters and malformed-input recovery in linear time."""

    def __init__(
        self,
        text: str,
        opener: str,
        closer: str,
        *,
        track_recovery: bool = False,
    ) -> None:
        self._matches: dict[int, int | None] = {}
        self._next_closes: dict[int, int | None] | None = None
        stack: list[int] = []
        i = 0
        length = len(text)
        while i < length:
            ch = text[i]
            if ch == "\\":
                i += 2
                continue
            if ch == opener:
                stack.append(i)
            elif ch == closer and stack:
                self._matches[stack.pop()] = i
            i += 1

        for unmatched in stack:
            self._matches[unmatched] = None

        if track_recovery:
            self._next_closes = self._index_next_closes(text, closer)

    def _index_next_closes(self, text: str, closer: str) -> dict[int, int | None]:
        """Index literal recovery closers for malformed references."""
        next_closes: dict[int, int | None] = {}
        next_close: int | None = None
        for i in range(len(text) - 1, -1, -1):
            # Also an escaped one: this is where the search goes on after a link that is not one.
            if text[i] == closer:
                next_close = i
            if i in self._matches:
                next_closes[i] = next_close
        return next_closes

    def find_close(self, start: int) -> int | None:
        """Return the balanced close for the opener at *start*, if any."""
        return self._matches.get(start)

    def find_next_close(self, start: int) -> int | None:
        """Return the first literal closer after the opener at *start*."""
        if self._next_closes is None:
            raise RuntimeError("recovery indexing is disabled")
        return self._next_closes.get(start)


# A backslash before anything else is a plain backslash.
_ESCAPABLE = frozenset(string.punctuation)


def _escapes_next(text: str, idx: int) -> bool:
    """Return True when ``text[idx]`` is a backslash escaping the next char."""
    return text[idx] == "\\" and idx + 1 < len(text) and text[idx + 1] in _ESCAPABLE


def _find_unescaped(text: str, start: int, stop: Callable[[str], bool]) -> int:
    """Return the first index from *start* whose char satisfies *stop*,
    skipping backslash-escaped characters, or ``len(text)`` when none does."""
    i = start
    while i < len(text):
        if _escapes_next(text, i):
            i += 2
            continue
        if stop(text[i]):
            return i
        i += 1
    return len(text)


def _extract_markdown_destination_url(destination: str) -> str:
    """Extract URL token from markdown destination, dropping optional titles."""
    token = destination.strip()
    if not token:
        return ""

    if token.startswith("<"):
        end = _find_unescaped(token, 1, lambda ch: ch == ">")
        if 1 < end < len(token):
            return token[1:end].strip()

    return token[: _find_unescaped(token, 0, str.isspace)].strip()


# The title in ``[label](address "title")``. It must be the last thing.
_LINK_TITLE_RE = re.compile(
    r'"(?:[^"\\]|\\.)*+"' r"|'(?:[^'\\]|\\.)*+'" r"|\((?:[^()\\]|\\.)*+\)",
    re.DOTALL,
)

# A link address never goes over the end of a line.
_LINE_BREAKS = frozenset("\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029")


@dataclass(frozen=True, slots=True)
class _MarkdownReference:
    start: int
    end: int
    label: str
    destination_url: str
    is_image: bool


class _MarkdownReferenceScanner:
    """Yield balanced inline links/images and own malformed-input recovery."""

    def __init__(self, text: str) -> None:
        self._text = text
        self._length = len(text)
        self._labels = _DelimiterScanner(text, "[", "]")
        self._destinations = _DelimiterScanner(text, "(", ")", track_recovery=True)
        # Tables for :meth:`_is_destination`. ``_build_destination_index`` makes them when needed.
        self._next_space: list[int] | None = None
        self._next_non_space: list[int] = []
        self._next_angle_stop: list[int] = []
        # Where the title that starts at a point ends, or -1. Nested links ask more than once.
        self._title_ends: dict[int, int] = {}

    def __iter__(self) -> Iterator[_MarkdownReference]:
        index = 0
        while index < self._length:
            candidate = self._candidate_at(index)
            if candidate is None:
                index += 1
                continue

            label_start, is_image = candidate
            reference, next_index = self._parse_candidate(
                start=index,
                label_start=label_start,
                is_image=is_image,
            )
            if reference is not None:
                yield reference
            if next_index is None:
                return
            index = next_index

    def _candidate_at(self, index: int) -> tuple[int, bool] | None:
        char = self._text[index]
        if (
            char == "!"
            and index + 1 < self._length
            and self._text[index + 1] == "["
            and not _is_escaped(self._text, index)
        ):
            return index + 1, True
        if char == "[" and not _is_escaped(self._text, index):
            return index, False
        return None

    def _parse_candidate(
        self,
        *,
        start: int,
        label_start: int,
        is_image: bool,
    ) -> tuple[_MarkdownReference | None, int | None]:
        label_end = self._labels.find_close(label_start)
        if label_end is None:
            return None, start + 1

        destination_start = self._destination_start(label_end + 1)
        if destination_start is None:
            return None, start + 1

        destination_end = self._destinations.find_close(destination_start)
        if destination_end is None:
            recovery_close = self._destinations.find_next_close(destination_start)
            return None, recovery_close + 1 if recovery_close is not None else None

        if not self._is_destination(destination_start + 1, destination_end):
            # ``[Enter] (the big key on the right)`` is text and no link.
            return None, start + 1

        label = self._text[label_start + 1 : label_end].strip()
        destination = self._text[destination_start + 1 : destination_end]
        return (
            _MarkdownReference(
                start=start,
                end=destination_end + 1,
                label=label,
                destination_url=_extract_markdown_destination_url(destination),
                is_image=is_image,
            ),
            destination_end + 1,
        )

    def _destination_start(self, index: int) -> int | None:
        # Spaces may come before the ``(``, but no line break.
        while index < self._length and self._text[index].isspace():
            if self._text[index] in _LINE_BREAKS:
                return None
            index += 1
        if index >= self._length or self._text[index] != "(":
            return None
        return index

    def _is_destination(self, start: int, end: int) -> bool:
        """Whether ``text[start:end]`` can be the address of a link.

        It can be empty, ``<...>`` on one line, or one word, with a title after it. The tables keep
        this fast for many links inside each other.
        """
        text = self._text
        while start < end and text[start].isspace():
            start += 1
        while end > start and text[end - 1].isspace():
            end -= 1
        if start == end:
            return True

        next_space = self._next_space
        if next_space is None:
            next_space = self._build_destination_index()
        token_end = -1
        if text[start] == "<":
            angle = self._next_angle_stop[start + 1]
            if start + 1 < angle < end and text[angle] == ">":
                token_end = angle + 1
        if token_end < 0:
            token_end = min(next_space[start], end)
        if token_end == end:
            return True
        if not text[token_end].isspace():
            return False
        return self._title_end(self._next_non_space[token_end]) == end

    def _title_end(self, title_start: int) -> int:
        """Return where the title that starts at ``title_start`` ends, or -1."""
        title_end = self._title_ends.get(title_start)
        if title_end is None:
            match = _LINK_TITLE_RE.match(self._text, title_start)
            title_end = match.end() if match is not None else -1
            self._title_ends[title_start] = title_end
        return title_end

    def _build_destination_index(self) -> list[int]:
        """Index the next whitespace, the next non-whitespace and the next
        unescaped ``>`` or line break for every position, in linear time."""
        text = self._text
        length = self._length
        # Which characters are escaped. A space never is, so it always ends the address.
        escaped = [False] * length
        for i in range(1, length):
            escaped[i] = text[i - 1] == "\\" and not escaped[i - 1] and text[i] in _ESCAPABLE

        next_space = [length] * (length + 1)
        next_non_space = [length] * (length + 1)
        next_angle_stop = [length] * (length + 1)
        for i in range(length - 1, -1, -1):
            ch = text[i]
            is_space = ch.isspace()
            next_space[i] = i if is_space else next_space[i + 1]
            next_non_space[i] = next_non_space[i + 1] if is_space else i
            stop = (ch == ">" and not escaped[i]) or ch in _LINE_BREAKS
            next_angle_stop[i] = i if stop else next_angle_stop[i + 1]

        self._next_space = next_space
        self._next_non_space = next_non_space
        self._next_angle_stop = next_angle_stop
        return next_space


# How deep links in links are read. Real text needs two (an image in a link). Without a limit,
# ``[[[...](u)](u)`` could fill the stack. Deeper ones stay as they are.
_MAX_LABEL_NESTING = 4


def _replace_markdown_links_and_images(
    text: str,
    protect_destination: Callable[[str], str] | None = None,
    *,
    depth: int = 0,
) -> str:
    """Write a link as its label and address, and an image as its description.

    *protect_destination* gets each address and returns what to write for it.
    """
    if "[" not in text:
        return text

    out: list[str] = []
    cursor = 0
    changed = False
    for reference in _MarkdownReferenceScanner(text):
        out.append(text[cursor : reference.start])
        out.append(_render_markdown_reference(reference, protect_destination, depth=depth))
        cursor = reference.end
        changed = True
    if not changed:
        return text
    out.append(text[cursor:])
    return "".join(out)


def _render_markdown_reference(
    reference: _MarkdownReference,
    protect_destination: Callable[[str], str] | None = None,
    *,
    depth: int = 0,
) -> str:
    # A label can contain an image or a link: ``[![build](img.svg)](https://ci)``.
    label = reference.label
    if depth < _MAX_LABEL_NESTING:
        label = _replace_markdown_links_and_images(label, protect_destination, depth=depth + 1)
    if reference.is_image:
        return label
    url = reference.destination_url
    if url and protect_destination is not None:
        # A label that is the address itself is no text either.
        if reference.label == url:
            label = protect_destination(url)
        url = protect_destination(url)
    return " ".join(part for part in (label, url) if part)


def _stash_link_destination(code_spans: list[str]) -> Callable[[str], str]:
    """Return a function that takes an address out of the text, like code.

    The end result is put into *code_spans*, because everything there is put back in one go.
    """

    def _replace(url: str) -> str:
        url = _restore_code_spans(url.translate(_RESTORE_ESCAPED_EMPHASIS), code_spans)
        code_spans.append(url)
        return f"{_CODE_TOKEN_OPEN}{len(code_spans) - 1}{_CODE_TOKEN_CLOSE}"

    return _replace


def strip_markdown(text: str, *, trim: bool = True, normalize_code_spans: bool = False) -> str:
    """Return *text* without Markdown.

    ``[Docs](https://x)`` becomes ``Docs https://x``, and ``![diagram](https://img)`` becomes
    ``diagram``. More than one blank line in a row becomes one.

    ``trim=False`` keeps spaces at both ends, for a part of a longer text. With
    ``normalize_code_spans``, short code is written the way one says it: ``print()`` becomes
    "print open paren close paren".
    """
    if not text:
        return text

    result = _SENTINEL_CHARS_RE.sub("", text)
    code_spans: list[str] = []

    # Take out the code.
    fenced_extractor: Callable[[re.Match[str]], str] = _extract_fenced_code
    inline_extractor: Callable[[re.Match[str]], str] = _extract_inline_code
    tilde_code: Callable[[str], str] = str
    if normalize_code_spans:
        fenced_extractor = _extract_fenced_code_for_tts
        inline_extractor = _extract_inline_code_for_tts
        tilde_code = _normalize_short_code_for_tts
    result = _stash_code(result, code_spans, fenced_extractor, inline_extractor, tilde_code)

    # Hide escaped marks. Then remove the lines, or bold takes a part of a ``****``.
    result = _ESCAPED_EMPHASIS_RE.sub(_protect_escaped_emphasis, result)
    result = _HR_RE.sub("", result)
    result = _SETEXT_H1_UNDERLINE_RE.sub(r"\1", result)

    # The ``#`` at the end of a heading, before bold is gone: in ``# **C #**`` it is text.
    result = _HEADING_LINE_RE.sub(
        partial(_strip_heading_closing_sequence, allow_at_text_end=trim), result
    )

    # Links and images. The addresses are taken out like code.
    result = _replace_markdown_links_and_images(result, _stash_link_destination(code_spans))

    # Hide all other escaped marks. The links above needed them as they were.
    result = _ESCAPED_PUNCTUATION_RE.sub(_protect_escaped_punctuation, result)

    # Bold before italic. ``__`` goes first, because ``**left**__right__`` without its ``**``
    # would look like one word.
    result = _BOLD_UNDERSCORE_RE.sub(r"\1", result)
    result = _BOLD_ASTERISK_RE.sub(r"\1", result)
    result = _ITALIC_ASTERISK_RE.sub(r"\1", result)
    result = _ITALIC_UNDERSCORE_RE.sub(r"\1", result)
    result = _STRIKETHROUGH_RE.sub(r"\1", result)
    result = _HEADING_RE.sub(_strip_heading_opener, result)
    result = _BLOCKQUOTE_RE.sub("", result)
    result = _UNORDERED_LIST_RE.sub(r"\1", result)
    result = _ORDERED_LIST_RE.sub(r"\1", result)

    # A rule can also be left after a quote or list mark is gone (``> ---``).
    result = _HR_RE.sub("", result)

    # Put back what was hidden and taken out.
    result = result.translate(_RESTORE_ESCAPED_EMPHASIS)
    result = _restore_code_spans(result, code_spans)
    result = _EXCESS_BLANK_LINES_RE.sub("\n\n", result)

    return result.strip() if trim else result
