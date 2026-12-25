"""LLM output processors used to prepare speech-friendly TTS input."""

from __future__ import annotations

import html
import logging
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Literal, Protocol

from easycat._internal.numeric import require_positive_int
from easycat.text.markdown import strip_markdown
from easycat.tts.input import TTSInput, _map_ssml_text

logger = logging.getLogger(__name__)

PauseStyle = Literal["ssml", "ellipsis", "emdash"]
MAX_SSML_BREAK_MS = 5_000
_PAUSE_STYLES: frozenset[str] = frozenset({"ssml", "ellipsis", "emdash"})

# Only after one of these is "555-0100" a phone number. Else it is more likely "pages 100-2000".
_LOCAL_PHONE_CUES = (
    "call",
    "dial",
    "phone",
    "tel",
    "fax",
    "text",
    "cell",
    "mobile",
    "call me at",
    "call us at",
    "reach me at",
    "reach us at",
    "number is",
    "phone number",
    "fax number",
    "cell number",
    "mobile number",
    "text me at",
    "text us at",
    "contact",
)
# Python lookbehinds must be fixed width, so each cue/separator pair gets its own.
_LOCAL_PHONE_CUE_LOOKBEHIND = "|".join(
    rf"(?<=\b(?i:{re.escape(cue)}){re.escape(sep)})"
    for cue in _LOCAL_PHONE_CUES
    for sep in (" ", ": ", ". ")
)

# Phone numbers. The groups are fixed, so that dates, decimals, versions and ranges do not
# match. Neither does a part of a longer number, or a number over two lines.
_DEFAULT_PHONE_PATTERN = (
    r"(?<![\w.+\-)/\\:])"
    r"(?:"
    # "(415) 555-2671", "415.555.2671". A bare 1 may only come before the ``(``, or an id of
    # 11 digits would match.
    r"(?:\+\d{1,3}[ .-]?|1[ .-]?)?\(\d{3}\) ?\d{3}[ .-]?\d{4}"
    r"|(?:\+\d{1,3}[ .-]?|1[ .-])?(?:\d{3}[ .-]\d{3}[ .-]\d{4}|\d{10})"
    # 7-digit local number, only after a phone cue: "Call 555-0100".
    rf"|(?:{_LOCAL_PHONE_CUE_LOOKBEHIND})\d{{3}}-\d{{4}}"
    # "+44 20 7946 0958". At most 15 digits, which is the limit of the standard.
    r"|\+(?=(?:\d[ .-]?){7,15}(?![ .-]?\d))\d{1,3}(?:[ .-]\d{1,12}){2,5}"
    r"|\+\d{7,15}"
    r")"
    # An extension may follow directly ("2671x22"), but no other letter.
    r"(?!(?!(?i:x|ext\.?)\d)\w|[.\-/:]\d)"
)


@dataclass(frozen=True)
class _SSMLBreak:
    pause_ms: int


def _render_ssml_parts(parts: list[str | _SSMLBreak]) -> str:
    rendered: list[str] = []
    for part in parts:
        if isinstance(part, _SSMLBreak):
            pause_ms = max(0, min(part.pause_ms, MAX_SSML_BREAK_MS))
            rendered.append(f'<break time="{pause_ms}ms"/>')
        else:
            rendered.append(html.escape(part))
    return "".join(rendered)


def _to_ssml_payload(parts: list[str | _SSMLBreak]) -> TTSInput:
    return TTSInput(text=f"<speak>{_render_ssml_parts(parts)}</speak>", format="ssml")


def _map_ssml_payload(
    payload: TTSInput, transform: Callable[[str, str, str], str | None]
) -> TTSInput:
    """Change the text of an SSML payload, and leave its tags alone."""
    rendered = _map_ssml_text(payload.text, transform)
    if rendered is None:
        return payload
    return TTSInput(text=rendered, format="ssml")


def _matches_within(
    pattern: re.Pattern[str], run: str, before: str, after: str
) -> Iterator[tuple[int, int, re.Match[str]]]:
    """Yield the matches of *pattern* in *run*, with their start and end.

    *before* and *after* are the characters around it, so that a word with a tag in the middle
    (``Mc<emphasis>Donald</emphasis>``) is still one word.
    """
    text = f"{before}{run}{after}"
    offset = len(before)
    end = offset + len(run)
    pos = offset
    while (match := pattern.search(text, pos)) is not None and match.start() < end:
        if match.end() > end or match.end() == match.start():
            pos = match.start() + 1
            continue
        yield match.start() - offset, match.end() - offset, match
        pos = match.end()


def _sub_within(
    pattern: re.Pattern[str],
    replacement: Callable[[re.Match[str]], str],
    run: str,
    before: str,
    after: str,
) -> str:
    """Substitute *pattern* in *run*, judging lookarounds with its neighbours."""
    parts: list[str] = []
    cursor = 0
    for start, stop, match in _matches_within(pattern, run, before, after):
        parts.append(run[cursor:start])
        parts.append(replacement(match))
        cursor = stop
    parts.append(run[cursor:])
    return "".join(parts)


def _escaped_if_changed(source: str, transformed: str) -> str | None:
    return None if transformed == source else html.escape(transformed)


class LLMOutputProcessor(Protocol):
    """Processor that can transform text before TTS synthesis."""

    def process(self, payload: TTSInput, *, is_final: bool, is_streaming: bool) -> TTSInput: ...


@dataclass(frozen=True)
class MarkdownStripProcessor:
    """Strip markdown formatting before TTS."""

    normalize_code_spans: bool = True

    def process(self, payload: TTSInput, *, is_final: bool, is_streaming: bool) -> TTSInput:
        if payload.format == "ssml":
            return payload
        return TTSInput(
            text=strip_markdown(payload.text, normalize_code_spans=self.normalize_code_spans),
            format="plain",
        )


@dataclass(frozen=True)
class PauseProcessor:
    """Adds pauses inside everything that matches ``pattern``, such as a phone number.

    A pause goes between each two things that match ``unit_pattern``; without one, between any two
    characters. ``style="ellipsis"`` works with every voice; ``ellipsis_count`` makes it longer.
    ``style="ssml"`` waits exactly ``pause_ms``, for a provider that reads SSML.
    """

    pattern: str
    pause_ms: int = 120
    unit_pattern: str = r"\S"
    minimum_units: int = 2
    flags: int = 0
    style: PauseStyle = "ellipsis"
    ellipsis_count: int = 1
    _pattern_re: re.Pattern[str] = field(init=False, repr=False, compare=False)
    _unit_re: re.Pattern[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.style not in _PAUSE_STYLES:
            raise ValueError(f"unsupported pause style: {self.style!r}")
        require_positive_int("minimum_units", self.minimum_units)
        if self.style == "ellipsis":
            require_positive_int("ellipsis_count", self.ellipsis_count)
        object.__setattr__(
            self, "_pattern_re", _compile_regex(self.pattern, self.flags, "pattern")
        )
        object.__setattr__(
            self,
            "_unit_re",
            _compile_regex(self.unit_pattern, 0, "unit_pattern"),
        )

    def process(self, payload: TTSInput, *, is_final: bool, is_streaming: bool) -> TTSInput:
        if payload.format == "ssml":
            # Only the text between the tags. A tag in the middle of a number does not split it.
            if self.style == "ssml":
                return _map_ssml_payload(payload, self._render_ssml_run)
            return _map_ssml_payload(payload, self._render_plain_run)
        if self.style == "ssml":
            parts = self._ssml_parts(payload.text, "", "")
            return payload if parts is None else _to_ssml_payload(parts)
        return self._process_plain(payload, payload.text)

    def _matched_units(self, match_text: str) -> list[str] | None:
        units = [match.group(0) for match in self._unit_re.finditer(match_text)]
        return units if len(units) >= self.minimum_units else None

    def _ssml_parts(self, source: str, before: str, after: str) -> list[str | _SSMLBreak] | None:
        parts: list[str | _SSMLBreak] = []
        cursor = 0

        for start, stop, match in _matches_within(self._pattern_re, source, before, after):
            units = self._matched_units(match.group(0))
            if units is None:
                continue
            parts.append(source[cursor:start])
            self._append_ssml_units(parts, units)
            cursor = stop

        if not parts:
            return None
        parts.append(source[cursor:])
        return parts

    def _render_ssml_run(self, source: str, before: str, after: str) -> str | None:
        parts = self._ssml_parts(source, before, after)
        return None if parts is None else _render_ssml_parts(parts)

    def _render_plain_run(self, source: str, before: str, after: str) -> str | None:
        transformed = _sub_within(
            self._pattern_re, self._replace_plain_match, source, before, after
        )
        return _escaped_if_changed(source, transformed)

    def _append_ssml_units(self, parts: list[str | _SSMLBreak], units: list[str]) -> None:
        for index, unit in enumerate(units):
            if index:
                parts.extend((" ", _SSMLBreak(self.pause_ms), " "))
            parts.append(unit)

    def _process_plain(self, payload: TTSInput, source: str) -> TTSInput:
        transformed = self._pattern_re.sub(self._replace_plain_match, source)
        if transformed == source:
            return payload
        return TTSInput(text=transformed, format="plain")

    def _replace_plain_match(self, match: re.Match[str]) -> str:
        units = self._matched_units(match.group(0))
        if units is None:
            return match.group(0)
        pause = " ".join(["..."] * self.ellipsis_count) if self.style == "ellipsis" else "—"
        return f" {pause} ".join(units)


def _compile_regex(pattern: str, flags: int, name: str) -> re.Pattern[str]:
    try:
        return re.compile(pattern, flags)
    except re.error as exc:
        raise ValueError(f"invalid {name}: {exc}") from exc


@dataclass(frozen=True)
class PhoneticReplacementProcessor:
    """Writes names and terms the way they are pronounced.

    Only whole words are replaced, in capitals or not, and each once: with
    ``{"Dr": "Doctor", "Doctor": "Dok-tur"}``, "Dr" is spoken as "Doctor". When two terms start
    at the same place, the longer one wins.
    """

    replacements: dict[str, str]

    def process(self, payload: TTSInput, *, is_final: bool, is_streaming: bool) -> TTSInput:
        if not self.replacements:
            return payload

        # The longest first, so that "New York" wins over "New". An empty term matches anywhere.
        entries = sorted(
            ((term, spoken) for term, spoken in self.replacements.items() if term),
            key=lambda item: len(item[0]),
            reverse=True,
        )
        if not entries:
            return payload
        spoken_terms = [spoken for _term, spoken in entries]
        # One group for each term, which tells below which one it was.
        alternation = "|".join(f"({re.escape(term)})" for term, _spoken in entries)
        pattern = re.compile(rf"(?<!\w)(?:{alternation})(?!\w)", flags=re.IGNORECASE)

        # As a function, because ``re`` gives backslashes in a replacement text a meaning.
        def _literal_replacement(match: re.Match[str]) -> str:
            assert match.lastindex is not None
            return spoken_terms[match.lastindex - 1]

        if payload.format == "ssml":
            return _map_ssml_payload(
                payload,
                lambda run, before, after: _escaped_if_changed(
                    run, _sub_within(pattern, _literal_replacement, run, before, after)
                ),
            )
        transformed = pattern.sub(_literal_replacement, payload.text)
        if transformed == payload.text:
            return payload
        return TTSInput(text=transformed, format="plain")


def default_pronunciation_processors(
    *,
    name_pronunciations: dict[str, str] | None = None,
    phone_pause_ms: int = 120,
    phone_pause_style: PauseStyle = "ellipsis",
    phone_ellipsis_count: int = 1,
) -> list[LLMOutputProcessor]:
    """Build the common stack for pronunciations + provider-compatible phone pauses."""
    processors: list[LLMOutputProcessor] = []
    if name_pronunciations:
        processors.append(PhoneticReplacementProcessor(name_pronunciations))
    processors.append(
        PauseProcessor(
            pattern=_DEFAULT_PHONE_PATTERN,
            pause_ms=phone_pause_ms,
            unit_pattern=r"\d",
            minimum_units=7,
            style=phone_pause_style,
            ellipsis_count=phone_ellipsis_count,
        )
    )
    return processors


def apply_output_processors(
    payload: TTSInput,
    processors: list[LLMOutputProcessor],
    *,
    is_final: bool,
    is_streaming: bool,
) -> TTSInput:
    """Run processors in sequence with fail-open behavior."""
    current = payload
    for processor in processors:
        try:
            current = processor.process(current, is_final=is_final, is_streaming=is_streaming)
        except Exception:
            logger.warning("Output processor failed: %s", type(processor).__name__, exc_info=True)
    return current
