"""Markdown detection and stripping for voice output.

LLMs sometimes produce Markdown-formatted text even when the output is
destined for TTS. Markdown artefacts (``**``, ``#``, backticks, etc.)
cause TTS engines to literally speak the formatting characters, degrading
voice quality.

This module provides lightweight, regex-based utilities to detect and
strip common Markdown formatting while preserving the readable text
content.
"""

from __future__ import annotations

import re
import string
from bisect import bisect_right
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import partial

# ── Detection patterns ─────────────────────────────────────────────

# A setext level-1 heading underline: a line of ``=`` (up to three spaces of
# indent, trailing spaces allowed) straight after a non-blank line.  The level-2
# ``---`` form is already a horizontal rule.  Requiring text on the line before
# keeps a lone ``===`` paragraph, and prose such as ``a == b``, as text.  The
# match starts at the last non-space character of that line, so the scan stays
# linear without a variable-length lookbehind.
_SETEXT_H1_UNDERLINE_RE = re.compile(r"(\S[ \t]*\r?\n) {0,3}=+[ \t]*(?=\r?$)", re.MULTILINE)

_MD_DETECT_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\*\*(?=\S).+?(?<=\S)\*\*"),  # bold **text**
    re.compile(r"(?<!\w)__(?=\S).+?(?<=\S)__(?!\w)"),  # bold __text__ (not intraword)
    re.compile(r"(?<![\w*])\*(?![\s*])(.+?)(?<![\s*])\*(?![\w*])"),  # italic *text*
    re.compile(r"(?<!\w)_(?=\S)(.+?)(?<=\S)_(?!\w)"),  # italic _text_
    re.compile(r"~~.+?~~"),  # strikethrough
    re.compile(r"`.+?`"),  # inline code
    re.compile(r"^(?:>[ \t]*)*#{1,6}\s+", re.MULTILINE),  # headings, also quoted
    re.compile(r"^\s*[-*+]\s+", re.MULTILINE),  # unordered lists
    # Ordered lists: intentionally cap to 1–3 digits to avoid stripping
    # leading year-like numeric sentences (e.g. "2026. We launched").
    re.compile(r"^\s*\d{1,3}\.[ \t]+", re.MULTILINE),
    re.compile(r"^>\s+", re.MULTILINE),  # blockquotes
    # Horizontal rules: the same shape ``_HR_RE`` strips (---, ***, ___, * * *).
    re.compile(r"^ {0,3}([-*_])(?:[ \t]*\1){2,}\s*$", re.MULTILINE),
    re.compile(r"^(?:```| {0,3}~~~)", re.MULTILINE),  # fenced code blocks
    _SETEXT_H1_UNDERLINE_RE,  # setext level-1 heading underline
]


def has_markdown(text: str) -> bool:
    """Return ``True`` if *text* contains recognisable Markdown formatting."""
    return _has_markdown_link_or_image(text) or any(p.search(text) for p in _MD_DETECT_PATTERNS)


# ── Stripping ──────────────────────────────────────────────────────


def _extract_fenced_code(match: re.Match[str]) -> str:
    """Extract the body of a fenced code block, discarding the fence markers."""
    body = match.group("fence")
    # Strip the optional language identifier on the first line
    lines = body.split("\n", 1)
    if len(lines) == 2:
        return lines[1].strip()
    return body.strip()


# Fenced blocks, inline code spans and backslash escapes are found in one
# left-to-right scan, so whichever construct opens first owns the backticks
# after it, as in CommonMark:
#
# - A backslash escape (``\\`` or ``\` ``) is consumed whole, so an escaped
#   backtick can neither open nor close a span, while a backslash inside a span
#   stays literal and never escapes its closing backtick.
# - A fence (``fence`` group) is tried before an inline span at the same offset.
#   Its closer starts at the next run of three or more backticks.  It takes
#   the whole run when the run ends the line, so a four-backtick fence closes
#   on its four-backtick line.  A run with text after it on the line takes
#   exactly three backticks when three or more would be left, which open the
#   next block (six backticks then ``js`` close one block and open another),
#   and otherwise the whole run, leaving no stray tick that could pair with a
#   later one.
# - A tilde fence opens with a run of three or more ``~`` at the start of a
#   line (up to three spaces of indent; ``tildes`` group) and closes on a line
#   holding only a run at least as long.  Backticks inside it are code, and an
#   opener with no closing line is left as literal text.  The pattern matches
#   only the opener: ``_scan_code`` pairs it with its closing line from an
#   index of closer lines, since a lazy scan per opener would be quadratic.
# - An inline span (``code`` group) is a run of N backticks closed by the next
#   run of exactly N, so a double-backtick span can carry a literal backtick,
#   and a triple-backtick run inside it is content rather than a nested fence.
#   It may wrap across line endings but not across a blank line or a code
#   fence line (up to three spaces, then a run of three or more backticks with
#   no backtick after it on the line): both end the paragraph, and pairing
#   stray backticks across them would swallow the prose or the fenced block
#   between them.  Only runs of one or two backticks open a span: a longer
#   run reaches this alternative only when its fence found no closer, so no
#   run of three or more follows it to close a span either, and trying would
#   rescan the rest of the paragraph for nothing.
# - A run with no matching closer is consumed whole by the last alternative
#   and left as literal text, so the scan never restarts in the middle of it.
#
# Separate fence and inline passes stashed a fence first and then wrapped its
# placeholder inside a surrounding inline span, where the restore pass never
# expanded it and the stash index leaked into the spoken text.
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
# Underscore runs inside a word never open or close emphasis (CommonMark), so
# ``foo__bar__baz`` and ``test__one.py`` keep their underscores.
_BOLD_UNDERSCORE_RE = re.compile(r"(?<!\w)__(?=\S)([\s\S]+?)(?<=\S)__(?!\w)")
# An italic delimiter is a lone ``*``: one that is part of a longer run (the
# spaced ``**`` in ``2 ** 3 ** 4``) neither opens nor closes emphasis.
_ITALIC_ASTERISK_RE = re.compile(r"(?<![\w*])\*(?![\s*])(.+?)(?<![\s*])\*(?![\w*])")
_ITALIC_UNDERSCORE_RE = re.compile(r"(?<!\w)_(?=\S)(.+?)(?<=\S)_(?!\w)")
_STRIKETHROUGH_RE = re.compile(r"~~(.+?)~~")
# Blockquote markers before a block (``> # Title``), as ``_BLOCKQUOTE_RE``
# strips them.  The heading passes run before the blockquote pass, so they look
# past these markers (and keep them for that pass) to reach a quoted heading.
_QUOTE_PREFIX = r"(?:>[ \t]*)*"
# The opener, plus a leading ``1.`` section number of the heading text (see
# ``_strip_heading_opener``).
_HEADING_RE = re.compile(
    rf"^({_QUOTE_PREFIX})#{{1,6}}(\s+)(?:(\d{{1,3}})\.(?=[ \t]))?", re.MULTILINE
)
# A whole ATX heading line, split into its opener and the rest of the line, so
# the optional closing ``#`` run (``# Title #``) can be dropped before the
# opener pass.  The closer is located with ``str.rstrip`` in the callback
# rather than a backtracking pattern, keeping the pass linear on long lines.
_HEADING_LINE_RE = re.compile(rf"^({_QUOTE_PREFIX}#{{1,6}}[ \t])([^\r\n]*)", re.MULTILINE)
_BLOCKQUOTE_RE = re.compile(r"^(?:>[ \t]*)+", re.MULTILINE)
# A GFM task-list checkbox (``[ ]``, ``[x]`` or ``[X]`` then whitespace) right
# after a list marker on the same line is decoration like the marker itself, so
# the list passes drop it too.  Any other bracket (``- [1] source``) is text.
_TASK_CHECKBOX = r"\[[ \txX]\][ \t]+"
_UNORDERED_LIST_RE = re.compile(rf"^(\s*)[-*+](?:[ \t]+{_TASK_CHECKBOX}|\s+)", re.MULTILINE)
# Ordered lists: cap to 1–3 digits (mirrors the detect pattern) to avoid
# stripping leading year-like numeric sentences (e.g. "2026. We launched").
# Only horizontal whitespace may follow the marker: a number alone on its line
# (``42.``) is paragraph text, and ``\s+`` would also eat the line ending.
_ORDERED_LIST_RE = re.compile(rf"^(\s*)\d{{1,3}}\.[ \t]+(?:{_TASK_CHECKBOX})?", re.MULTILINE)
# Horizontal rules: three or more of one of ``-``, ``*`` or ``_`` alone on a
# line, optionally spaced (``* * *``) and indented up to three spaces.
_HR_RE = re.compile(r"^ {0,3}([-*_])(?:[ \t]*\1){2,}\s*$", re.MULTILINE)
_EXCESS_BLANK_LINES_RE = re.compile(r"\n{3,}")
_WS_RE = re.compile(r"\s+")
_DUNDER_NAME_RE = re.compile(r"^__([A-Za-z][A-Za-z0-9_]*)__$")
# Code spans are stashed behind a sentinel while the markdown passes run.  The
# delimiters are private-use code points chosen so a placeholder cannot collide
# with the caller's own text: no markdown pass matches them, and any occurrence
# already present in the input is dropped before stashing.  A plaintext
# sentinel ("EASYCATCODETOKEN<n>X") could collide, and a literal one in model
# output was silently replaced with an unrelated stashed code span (gh 1069).
_CODE_TOKEN_OPEN = "\ue002"
_CODE_TOKEN_CLOSE = "\ue003"
_CODE_TOKEN_RE = re.compile(rf"{_CODE_TOKEN_OPEN}(\d+){_CODE_TOKEN_CLOSE}")
# A backslash before ASCII punctuation is a CommonMark escape: the character
# is literal text, not a delimiter, and the backslash is not rendered.  Each
# escaped character is swapped for a private-use stand-in before the markdown
# passes run and restored as the bare character afterwards, so ``\*x\*`` reads
# as ``*x*`` and ``1\. foo`` as ``1. foo`` instead of a pass eating the marker
# or TTS speaking "backslash".  A ``\\`` pair is consumed as a unit (and reads
# as one backslash), so the character after an escaped backslash is still
# treated as markdown.  A backslash before anything else (``C:\Users``) stays.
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

# Applied in order as plain replacements, so an operator must come before any
# shorter one it contains: ``!==`` before ``==`` (which would otherwise take its
# tail and leave a bare, unspoken ``!``) and ``===`` before ``==``.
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
    """Protect code text from markdown passes, restoring it at the end.

    Each ``_CODE_SPAN_RE`` match is stashed with the extractor for its kind.
    An escaped backtick becomes its literal stand-in; any other escape or an
    unpaired backtick run outside a code span is left as text.
    """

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
    """Yield each ``_CODE_SPAN_RE`` match of *text* in left-to-right order.

    A tilde fence opener that has a closing line comes with that line's
    ``(start, end)`` span, and the scan resumes after it; every other match
    comes with ``None``.
    """
    closers = [
        (match.start(), match.end(), len(match.group(1)))
        for match in _TILDE_FENCE_CLOSER_RE.finditer(text)
    ]
    closer_starts = [start for start, _, _ in closers]
    # Longest closer run from each index on: an opener longer than that has no
    # closing line ahead, which is answered without rescanning the closers.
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
    # CommonMark turns each line ending inside a code span into a space before
    # the padding rule below, so a wrapped span reads as one line.
    code = _CODE_SPAN_LINE_ENDING_RE.sub(" ", match.group("code"))
    # CommonMark strips one space from each side when both are present and the
    # span is not all spaces; the padding lets a span start or end with a
    # backtick (a double-backtick span around " `a` " reads as "`a`").
    if code.startswith(" ") and code.endswith(" ") and code.strip(" "):
        return code[1:-1]
    return code


def _strip_heading_closing_sequence(match: re.Match[str], *, allow_at_text_end: bool) -> str:
    """Drop the optional closing ``#`` run of an ATX heading line.

    The run only counts as a closer when it is preceded by a space or tab and
    followed by nothing but spaces/tabs to the end of the line, so
    ``# I love C#``, ``# Title#`` and an escaped ``\\#`` keep their ``#``.
    When *allow_at_text_end* is ``False`` (streaming windows), a line that
    runs to the end of the text may still be continued by the next chunk, so
    it is left alone until its newline arrives.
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
    """Drop an ATX heading opener, keeping any blockquote markers before it.

    A heading's text is inline content, never a list item (CommonMark 4.2),
    so a section number it starts with (``## 1. Setup``) is protected like an
    escaped ``1\\.`` from the ordered-list pass that would otherwise read the
    exposed ``1. `` as a list marker.  When the opener's whitespace runs onto
    the next line (an empty heading), that line's number is a real list marker.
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

    # A real placeholder index never has more digits than the largest stashed
    # index. Token-shaped substrings with an oversized digit run are left
    # unchanged, which also avoids parsing arbitrarily long ints (Python caps
    # int(str) at sys.set_int_max_str_digits and raises ValueError otherwise).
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
            # Malformed-reference recovery historically advanced to the next
            # literal closer, including an escaped one. Keep that policy while
            # balanced matching above continues to honor escapes.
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


# CommonMark backslash escapes apply only to ASCII punctuation: ``\ `` is a
# literal backslash followed by a (still significant) space.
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


# A link title after the destination: one ``"..."``, ``'...'`` or ``(...)``
# group (backslash escapes allowed) that must run to the end of the
# destination text.
_LINK_TITLE_RE = re.compile(
    r'"(?:[^"\\]|\\.)*+"' r"|'(?:[^'\\]|\\.)*+'" r"|\((?:[^()\\]|\\.)*+\)",
    re.DOTALL,
)

# Characters ``str.splitlines`` treats as line breaks. A link destination never
# crosses one: not between ``]`` and ``(``, and not inside ``<...>``.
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
        # Lookup tables for destination validation, built on first use by
        # ``_build_destination_index``.
        self._next_space: list[int] | None = None
        self._next_non_space: list[int] = []
        self._next_angle_stop: list[int] = []
        # End of the title match starting at each position (-1 when none),
        # so nested candidates sharing one long title scan it only once.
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
            # Bracketed prose followed by a parenthetical, such as
            # ``[Enter] (the big key on the right)``, is not a link. Leave it
            # intact rather than keeping only its first word as a "URL".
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
        # Spaces between ``]`` and ``(`` are tolerated, but never a line
        # break: a parenthetical on the next line is prose, not a destination.
        while index < self._length and self._text[index].isspace():
            if self._text[index] in _LINE_BREAKS:
                return None
            index += 1
        if index >= self._length or self._text[index] != "(":
            return None
        return index

    def _is_destination(self, start: int, end: int) -> bool:
        """Return True when ``text[start:end]`` is a link destination.

        Valid destinations (after trimming whitespace) are empty, ``<...>``
        without a line break, or one token without whitespace, each
        optionally followed by whitespace and a single title (see
        ``_LINK_TITLE_RE``) that runs to the end. Anything else is prose. The
        lookup tables keep each check cheap, so nested invalid candidates such
        as ``[a]([a]([a](x y)))`` still scan in linear time overall.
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
        """Return where the title starting at ``title_start`` ends, or -1.

        The title pattern cannot extend past its first unescaped closing
        delimiter, so the unbounded match end is the only ``end`` for which a
        bounded full match can succeed. Caching it per start keeps nested
        candidates that share one title linear instead of rescanning it at
        every nesting level.
        """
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
        # ``escaped[i]``: ``text[i]`` is ASCII punctuation escaped by an
        # unescaped backslash. Whitespace is never escapable, so a backslash
        # before it does not stop it ending the destination token.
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


# Deepest label nesting rendered recursively. Real Markdown nests a level or
# two (a badge image inside a link); the cap keeps adversarial ``[[[...](u)](u)``
# input from exhausting the stack or going quadratic. Deeper labels stay literal.
_MAX_LABEL_NESTING = 4


def _replace_markdown_links_and_images(
    text: str,
    protect_destination: Callable[[str], str] | None = None,
    *,
    depth: int = 0,
) -> str:
    """Render links as label+URL and images as alt text for voice output.

    *protect_destination*, when given, maps a rendered link URL to the text
    spliced in its place, so ``strip_markdown`` can stash the URL behind a
    placeholder and keep the later emphasis passes away from it.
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
    # The label may itself hold inline links/images (for example a README badge
    # ``[![build](img.svg)](https://ci)``). The scanner resumes after the outer
    # destination, so render the label here or the nested markup reaches TTS
    # verbatim. Each call scans a strict substring of the label. Nested link
    # URLs go through *protect_destination* too; nested image alt text and the
    # rest of the label stay prose.
    label = reference.label
    if depth < _MAX_LABEL_NESTING:
        label = _replace_markdown_links_and_images(label, protect_destination, depth=depth + 1)
    if reference.is_image:
        return label
    url = reference.destination_url
    if url and protect_destination is not None:
        # A label that repeats the destination (``[https://x/_a_](https://x/_a_)``,
        # common in LLM output) is a URL too, so it gets the same protection;
        # every other label stays prose.
        if reference.label == url:
            label = protect_destination(url)
        url = protect_destination(url)
    return " ".join(part for part in (label, url) if part)


def _stash_link_destination(code_spans: list[str]) -> Callable[[str], str]:
    """Protect a rendered link URL from markdown passes, restoring it at the end.

    The URL is spoken verbatim, so ``_`` / ``*`` / ``~~`` inside it (Next.js
    ``/_next_/`` paths) must not be read as emphasis.  It shares the code-span
    stash; because the final restore is a single pass, the URL is resolved to
    its final text here: escaped-emphasis stand-ins become their characters
    and any code-span placeholder already inside it is expanded.
    """

    def _replace(url: str) -> str:
        url = _restore_code_spans(url.translate(_RESTORE_ESCAPED_EMPHASIS), code_spans)
        code_spans.append(url)
        return f"{_CODE_TOKEN_OPEN}{len(code_spans) - 1}{_CODE_TOKEN_CLOSE}"

    return _replace


def _has_markdown_link_or_image(text: str) -> bool:
    """Return True when *text* contains a balanced markdown link or image.

    This avoids the formerly regex-based ``[label](destination)`` detection,
    which could repeatedly rescan malformed fragments such as ``[x](``. Label
    matching is resolved once in linear time via :class:`_DelimiterScanner`,
    keeping detection O(n) on adversarial inputs such as ``"[" * n + ")"``.
    """
    return "[" in text and next(iter(_MarkdownReferenceScanner(text)), None) is not None


def strip_markdown(text: str, *, trim: bool = True, normalize_code_spans: bool = False) -> str:
    """Remove Markdown formatting from *text*, preserving readable content.

    Handles fenced code blocks, inline code, images, links, bold, italic,
    strikethrough, headings, blockquotes, lists, and horizontal rules.

    Link handling preserves both label and URL (for example ``[Docs](https://x)``
    becomes ``Docs https://x``). Image handling preserves alt text and removes
    destination URLs (for example ``![diagram](https://img)`` becomes
    ``diagram``).

    Returns the cleaned text with extra blank lines collapsed.

    Parameters
    ----------
    trim:
        When ``True`` (default), trims leading/trailing whitespace on the
        final result. Set to ``False`` for incremental/streaming use cases
        that must preserve chunk-boundary spaces.
    normalize_code_spans:
        When ``True``, converts short inline/fenced code snippets to
        speech-friendly text (e.g. ``print()`` -> ``print open paren close
        paren``), while leaving longer code unchanged.
    """
    if not text:
        return text

    # Drop any sentinel character the input already carries, so a stashed
    # placeholder cannot be confused with the caller's own text.  These are
    # unassigned private-use code points with no spoken form, so removing them
    # costs nothing downstream (gh 1069).
    result = _SENTINEL_CHARS_RE.sub("", text)
    code_spans: list[str] = []

    # 1. Fenced and inline code: remove markdown wrappers, then protect
    # extracted text from later markdown regex passes.
    fenced_extractor: Callable[[re.Match[str]], str] = _extract_fenced_code
    inline_extractor: Callable[[re.Match[str]], str] = _extract_inline_code
    tilde_code: Callable[[str], str] = str
    if normalize_code_spans:
        fenced_extractor = _extract_fenced_code_for_tts
        inline_extractor = _extract_inline_code_for_tts
        tilde_code = _normalize_short_code_for_tts
    result = _stash_code(result, code_spans, fenced_extractor, inline_extractor, tilde_code)

    # 2a. Backslash-escaped emphasis markers are literal text: hide them from
    # the bold/italic/list/rule passes (code spans keep their escapes).
    result = _ESCAPED_EMPHASIS_RE.sub(_protect_escaped_emphasis, result)

    # 2b. Horizontal rules (---, ***, ___) before the emphasis and list passes,
    # which would otherwise eat part of a ``___`` / ``****`` / ``* * *`` rule
    # and leave stray characters for TTS to speak.
    result = _HR_RE.sub("", result)
    # Setext level-1 underlines (``Title`` over ``=====``) likewise; the heading
    # text stays and the underline becomes a blank line, as a ``---`` one does.
    result = _SETEXT_H1_UNDERLINE_RE.sub(r"\1", result)

    # 2c. ATX heading closers (``# Title #``) while the heading line is still
    # intact: a ``#`` that only ends the line once emphasis, strikethrough or
    # link markup has been stripped (``# **C #**``) is content, not a closer.
    result = _HEADING_LINE_RE.sub(
        partial(_strip_heading_closing_sequence, allow_at_text_end=trim), result
    )

    # 3/4. Links/images with balanced destination parsing.  A rendered link
    # URL is stashed like a code span so the emphasis, strikethrough, heading
    # and list passes below never rewrite it (``/_next_/`` keeps its ``_``).
    # Labels and image alt text stay in the text: they are prose.
    result = _replace_markdown_links_and_images(result, _stash_link_destination(code_spans))

    # 4b. Every other backslash-escaped punctuation character is literal text
    # too (``1\.`` is not a list marker, ``\#`` not a heading).  This runs after
    # the link pass, which reads backslash escapes in the raw text itself.
    result = _ESCAPED_PUNCTUATION_RE.sub(_protect_escaped_punctuation, result)

    # 5. Bold (before italic so ** is matched before *).  ``__`` goes first:
    # its intraword guard reads the character beside the run, and stripping
    # ``**`` first would turn the punctuation CommonMark sees there into a
    # word character (``**left**__right__`` would keep ``__right__``).
    result = _BOLD_UNDERSCORE_RE.sub(r"\1", result)
    result = _BOLD_ASTERISK_RE.sub(r"\1", result)

    # 6. Italic
    result = _ITALIC_ASTERISK_RE.sub(r"\1", result)
    result = _ITALIC_UNDERSCORE_RE.sub(r"\1", result)

    # 7. Strikethrough
    result = _STRIKETHROUGH_RE.sub(r"\1", result)

    # 8. Headings: the opener (the closing ``#`` run went in step 2c).
    result = _HEADING_RE.sub(_strip_heading_opener, result)

    # 9. Blockquotes
    result = _BLOCKQUOTE_RE.sub("", result)

    # 10. Unordered list markers (preserve indentation)
    result = _UNORDERED_LIST_RE.sub(r"\1", result)

    # 11. Ordered list markers (preserve indentation)
    result = _ORDERED_LIST_RE.sub(r"\1", result)

    # 12. Horizontal rules exposed by stripping blockquote/list markers
    # (e.g. ``> ---``).
    result = _HR_RE.sub("", result)

    # 13. Restore escaped punctuation as the bare literal characters,
    # then the protected code spans and link URLs in one substitution pass.
    result = result.translate(_RESTORE_ESCAPED_EMPHASIS)
    result = _restore_code_spans(result, code_spans)

    # 14. Collapse runs of blank lines
    result = _EXCESS_BLANK_LINES_RE.sub("\n\n", result)

    return result.strip() if trim else result
