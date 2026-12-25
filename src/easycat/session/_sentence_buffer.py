"""Cuts an agent's reply into pieces to speak, while the reply is still being written.

:class:`SentenceBuffer` takes the text piece by piece and puts each complete sentence into
the queue of the TTS. The first piece of a turn may be shorter, so that the bot starts to
speak sooner. Markdown is removed on the way, which needs the whole text: a ``**`` far back
may be closed only now.
"""

from __future__ import annotations

import asyncio
import re
import unicodedata
from collections.abc import Callable

from easycat.text.markdown import strip_markdown
from easycat.text.open_markdown import markdown_open_state
from easycat.text.sentences import (
    _FIRST_PHRASE_TARGET_CHARS,
    _SENTENCE_CLOSING_CHARS,
    _ends_with_held_address_separator,
    _ends_with_held_initial_period,
    _split_first_phrase,
    split_at_sentence_boundaries,
    split_first_clause,
)
from easycat.tts.input import TTSInput

# Text is only looked at again when a delta brings one of these. They must include every
# character that the sentence splitter ends a sentence at.
_STREAMING_SENTENCE_TRIGGER_CHARS = frozenset(".!?。！？．\n\r")

# While a markdown span is open, only a character that can close it is worth a look.
_MARKDOWN_RECHECK_CHARS = frozenset("`*_~])")

# The first piece of a reply may end at one of these too.
_FIRST_CLAUSE_TRIGGER_CHARS = frozenset(",;:")

# The same two sets for a scan of the whole text, see ``_plain_split_possible``.
_PLAIN_RECHECK_RE = re.compile(
    "[" + re.escape("".join(sorted(_STREAMING_SENTENCE_TRIGGER_CHARS))) + "]"
)
_PLAIN_FIRST_RECHECK_RE = re.compile(
    "["
    + re.escape("".join(sorted(_STREAMING_SENTENCE_TRIGGER_CHARS | _FIRST_CLAUSE_TRIGGER_CHARS)))
    + "]"
)

# Where ``_compact`` may drop raw text that was spoken: best after a paragraph, else after
# a line, else after a sentence.
_PARAGRAPH_BREAKS = ("\n\n", "\r\n\r\n")
# A terminator, the quotes and brackets that close with it (``."``, ``。」``), and all the
# blanks after it. Only a CJK terminator ends a sentence without a blank.
_SENTENCE_BLANKS = " \t"
_CLOSER_RUN = f"[{re.escape(_SENTENCE_CLOSING_CHARS)}]*"
_SENTENCE_END_RE = re.compile(
    f"[.!?]{_CLOSER_RUN}[{_SENTENCE_BLANKS}]+|[。！？．]{_CLOSER_RUN}[{_SENTENCE_BLANKS}]*"
)
# The same headings as ``_HEADING_RE`` of ``strip_markdown``, also in a quote (``> # T``).
_ATX_HEADING_START_RE = re.compile(r"(?:>[ \t]*)*#{1,6}\s")
# The ASCII non-letters a tail may start with (see ``_is_safe_tail_start``).
_SAFE_ASCII_TAIL_STARTS = frozenset("\"'([")


def _compaction_cuts(raw: str, bound: int) -> list[int]:
    """Return up to three offsets before ``bound`` to try to cut at, the best first.

    What remains after a cut is stripped as if it began a line. After a sentence that is
    not so, hence the conditions of ``_last_sentence_cut``.
    """
    cuts: list[int] = []
    paragraph = 0
    for sep in _PARAGRAPH_BREAKS:
        found = raw.rfind(sep, 0, bound)
        if found >= 0:
            paragraph = max(paragraph, found + len(sep))
    line = raw.rfind("\n", 0, bound) + 1
    for cut in (paragraph, line, _last_sentence_cut(raw, bound)):
        if cut > 0 and cut not in cuts:
            cuts.append(cut)
    return cuts


def _is_safe_tail_start(ch: str, sentence_end: str) -> bool:
    """Whether *ch* can never open a heading, list, quote, rule or fence at a line start.

    That leaves letters, a few ASCII marks, and the punctuation and symbols outside ASCII.
    A ``(`` after a ``]`` is refused as well: the two could still become a link.
    """
    if ch.isalpha():
        return True
    if ch.isascii():
        if ch == "(" and sentence_end.rstrip(_SENTENCE_BLANKS).endswith("]"):
            return False
        return ch in _SAFE_ASCII_TAIL_STARTS
    return unicodedata.category(ch)[0] in "PS"


def _last_sentence_cut(raw: str, bound: int) -> int:
    """Return the offset after the last sentence that may be cut off, or 0.

    A sentence in a heading may not: the closing ``#`` of the heading can still come.
    """
    heading_line_start = -1
    for match in reversed(list(_SENTENCE_END_RE.finditer(raw, 0, bound))):
        cut = match.end()
        if match.start() >= heading_line_start >= 0:
            continue
        if not _is_safe_tail_start(raw[cut : cut + 1], match.group()):
            continue
        line_start = raw.rfind("\n", 0, cut) + 1
        if _ATX_HEADING_START_RE.match(raw, line_start):
            heading_line_start = line_start
            continue
        return cut
    return 0


def _spoken_prefix_end(stripped: str, spoken: str) -> int | None:
    """Return where *stripped* continues past the *spoken* prefix, or ``None``.

    The blanks at the end of *spoken* may differ: the closing ``#`` of a heading, which
    comes after ``# Title. `` was spoken, takes the blank before it away.
    """
    if stripped.startswith(spoken):
        return len(spoken)
    content = spoken.rstrip()
    if not stripped.startswith(content):
        return None
    start = len(content)
    while start < len(stripped) and stripped[start].isspace():
        start += 1
    return start


class SentenceBuffer:
    """Accumulates text deltas and queues complete sentences for TTS.

    With ``strip_md`` it keeps the raw markdown of the turn in ``_text`` and what was
    spoken of the stripped text in ``_spoken``. Each look at the text strips all of the raw
    text again and speaks what follows ``_spoken``. It never strips the remainder of an
    earlier strip: that would take ``_a_`` in a URL for emphasis.
    """

    def __init__(
        self,
        *,
        tts_queue: asyncio.Queue[TTSInput | None],
        prepare_tts_payload: Callable[..., TTSInput],
        strip_md: bool,
    ) -> None:
        self._tts_queue = tts_queue
        self._prepare = prepare_tts_payload
        self._strip_md = strip_md
        # What is not queued yet, or with markdown the whole raw text of the turn, less
        # what ``_compact`` dropped.
        self._text = ""
        # For markdown. The stripped turn is ``_carry`` and then the stripped ``_text``, and
        # it begins with ``_spoken``. The snapshot is the last strip where that was so,
        # for the fallback in ``_unspoken_window``, which alone fills ``_carry``.
        self._carry = ""
        self._spoken = ""
        self._snapshot_raw_len = 0
        self._snapshot_stripped = ""
        # The first piece of a turn may end at a comma, so that the bot speaks sooner.
        self._first_payload_pending = True
        self._markdown_window_open = False
        # The window is open only because the text ends in ``[label]``, which is a link if
        # a ``(`` follows and text if anything else does.
        self._awaiting_link_dest = False
        # The stripped text ended in something that only the next delta can decide.
        self._stripped_lookahead_hold = False
        self._payload_count = 0
        self._suppressed = False

    @property
    def has_payloads(self) -> bool:
        """Whether any text has crossed the replaceable TTS boundary."""
        return self._payload_count > 0

    def replace(self, text: str) -> None:
        """Take the full text of a ``done`` event that came without any delta before it."""
        if not self._suppressed:
            self._text = text
            self._carry = ""
            self._snapshot_raw_len = 0
            self._snapshot_stripped = self._spoken

    async def replace_pending(self, text: str) -> bool:
        """Replace all uncommitted text and re-run streaming segmentation."""
        if self.has_payloads:
            raise RuntimeError("cannot replace text after a TTS payload was admitted")
        if self._suppressed:
            return False
        self._reset_text()
        self._first_payload_pending = True
        self._markdown_window_open = False
        self._awaiting_link_dest = False
        return await self.add_delta(text)

    def suppress(self) -> None:
        """Drop pending text and prevent further payloads for this turn."""
        self._suppressed = True
        self._reset_text()

    async def add_delta(self, delta: str) -> bool:
        """Buffer *delta* and report whether it queued a TTS payload."""
        if self._suppressed:
            return False
        if self._strip_md:
            return await self._add_markdown_delta(delta)
        self._text += delta
        if not self._plain_split_possible():
            return False
        ready, self._text = self._split_pending(self._text)
        if ready:
            return await self._put_payload(ready, is_final=False)
        return False

    def _plain_split_possible(self) -> bool:
        """Whether a split is worth the scan of the whole pending text.

        Not the delta alone decides: it can settle an earlier "Dr." or "http:".
        """
        if self._first_payload_pending:
            if len(self._text) >= _FIRST_PHRASE_TARGET_CHARS:
                return True
            return _PLAIN_FIRST_RECHECK_RE.search(self._text) is not None
        return _PLAIN_RECHECK_RE.search(self._text) is not None

    async def _add_markdown_delta(self, delta: str) -> bool:
        # The text so far ends in something that this delta decides: "3.", "1,", "e.g." cut
        # at "e.", "localhost:". Markdown can hide it (``**localhost:**``), which the last
        # look at the stripped text has noted.
        had_lookahead_hold = (
            self._stripped_lookahead_hold
            or self._has_trailing_numeric_separator(self._text)
            or _ends_with_held_initial_period(self._text)
            or _ends_with_held_address_separator(self._text)
        )
        self._stripped_lookahead_hold = False
        # So do backticks or a tilde fence at the end, which can still grow, and ``**`` or
        # ``__``, which open or close a span depending on what follows.
        had_trailing_backtick = self._text.rstrip(" \t").endswith(("`", "~~~"))
        had_trailing_double = self._text.endswith(("**", "__"))
        self._text += delta

        # Stripping and splitting are slow, so skip them for a delta that decides nothing.
        if self._markdown_window_open:
            recheck = (
                had_trailing_backtick
                or had_trailing_double
                or any(ch in delta for ch in _MARKDOWN_RECHECK_CHARS)
            )
            if not recheck and self._awaiting_link_dest:
                recheck = any(not ch.isspace() and ch != "(" for ch in delta)
            if not recheck:
                return False
        else:
            triggers = _STREAMING_SENTENCE_TRIGGER_CHARS
            if self._first_payload_pending:
                triggers = triggers | _FIRST_CLAUSE_TRIGGER_CHARS
            bounded_first_phrase_ready = (
                self._first_payload_pending
                and len(self._text) >= _FIRST_PHRASE_TARGET_CHARS
                and bool(_split_first_phrase(self._text)[0])
            )
            if (
                not bounded_first_phrase_ready
                and not had_lookahead_hold
                and not any(ch in delta for ch in triggers)
            ):
                return False

        self._markdown_window_open, self._awaiting_link_dest = markdown_open_state(self._text)
        if self._markdown_window_open:
            return False

        window = self._unspoken_window()
        self._stripped_lookahead_hold = _ends_with_held_initial_period(
            window
        ) or _ends_with_held_address_separator(window)
        ready, _remaining = self._split_pending(window)
        # Before queueing: a cancellation there must not make ``flush`` speak this again.
        self._spoken += ready
        if self._carry and self._spoken.startswith(self._carry):
            # The carried text is all spoken: fold it away.
            carried = len(self._carry)
            self._carry = ""
            self._spoken = self._spoken[carried:]
            self._snapshot_stripped = self._snapshot_stripped[carried:]
        self._compact()
        queued = False
        if ready:
            queued = await self._put_payload(ready, is_final=False)
        return queued

    async def flush(self) -> bool:
        """Queue remaining text and report whether it produced a payload."""
        if self._suppressed:
            self._reset_text()
            return False
        text = self._text if self._text.strip() else ""
        if text and self._strip_md:
            text = self._unspoken_window(final=True).strip()
        # Before queueing, as in ``_add_markdown_delta``.
        self._reset_text()
        if not text:
            return False
        return await self._put_payload(text, is_final=True)

    def _reset_text(self) -> None:
        self._text = ""
        self._stripped_lookahead_hold = False
        self._carry = ""
        self._spoken = ""
        self._snapshot_raw_len = 0
        self._snapshot_stripped = ""

    def _strip_turn(self, *, final: bool) -> str:
        """Return the stripped turn. The final strip is trimmed at both ends."""
        if not final:
            return self._carry + strip_markdown(self._text, trim=False, normalize_code_spans=True)
        stripped = strip_markdown(self._text, trim=True, normalize_code_spans=True)
        if self._carry:
            # The blanks between the two are not at an end.
            lead = self._text[: len(self._text) - len(self._text.lstrip())]
            stripped = f"{self._carry}{lead}{stripped}".lstrip()
        return stripped

    def _unspoken_window(self, *, final: bool = False) -> str:
        """Strip the raw markdown once and return the part not yet spoken.

        Rarely, later text changes how the spoken part strips, such as a ``**`` that pairs
        with one that was already read out. Nothing may be spoken twice, so the fallback
        keeps what the last good strip left unspoken as it is, and strips only the raw
        text that came after it.
        """
        stripped = self._strip_turn(final=final)
        start = _spoken_prefix_end(stripped, self._spoken.lstrip() if final else self._spoken)
        if start is None:
            self._carry = self._snapshot_stripped[len(self._spoken) :]
            self._text = self._text[self._snapshot_raw_len :]
            self._spoken = ""
            stripped = self._strip_turn(final=final)
            start = 0
        self._spoken = stripped[:start]
        self._snapshot_raw_len = len(self._text)
        self._snapshot_stripped = stripped
        return stripped[start:]

    def _compact(self) -> None:
        """Drop raw text that was spoken, so that a long turn is not stripped in full each time.

        A cut is taken only if the two halves, stripped apart, give the same text.
        """
        if self._carry or not self._spoken:
            return
        raw = self._text
        # The unspoken rest is at least as long in markdown. Only a hint: the checks decide.
        bound = len(raw) - (len(self._snapshot_stripped) - len(self._spoken))
        for cut in _compaction_cuts(raw, bound):
            head = strip_markdown(raw[:cut], trim=False, normalize_code_spans=True)
            if not self._spoken.startswith(head):
                continue
            tail = raw[cut:]
            tail_stripped = strip_markdown(tail, trim=False, normalize_code_spans=True)
            if head + tail_stripped != self._snapshot_stripped:
                continue
            self._text = tail
            self._spoken = self._spoken[len(head) :]
            self._snapshot_raw_len = len(tail)
            self._snapshot_stripped = tail_stripped
            return

    def _split_pending(self, text: str) -> tuple[str, str]:
        """Split off what can be spoken now: whole sentences, or the first clause of a turn."""
        if self._first_payload_pending:
            ready, remaining = split_first_clause(text)
            if ready:
                self._first_payload_pending = False
                return ready, remaining
            ready, remaining = _split_first_phrase(text)
            if ready:
                self._first_payload_pending = False
                return ready, remaining
        return split_at_sentence_boundaries(text)

    @staticmethod
    def _has_trailing_numeric_separator(text: str) -> bool:
        # The same characters as in ``_is_numeric_separator`` of ``text/sentences.py``.
        return len(text) >= 2 and text[-2].isdigit() and text[-1] in ".．:,，"

    async def _put_payload(self, text: str, *, is_final: bool) -> bool:
        payload = self._prepare(text, is_streaming=True, is_final=is_final)
        if payload.text.strip():
            await self._tts_queue.put(payload)
            first_payload = self._payload_count == 0
            self._payload_count += 1
            if first_payload:
                # One turn of the event loop for the TTS consumer to start the synthesis,
                # and one for the synthesis to reach the provider.
                await asyncio.sleep(0)
                await asyncio.sleep(0)
            return True
        return False


__all__ = ["SentenceBuffer"]
