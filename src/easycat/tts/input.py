"""Typed input payload for TTS synthesis."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal

TTSInputFormat = Literal["plain", "ssml"]
TTSStreamingBoundary = Literal["sentence", "provider_native", "unknown"]
TTSSSMLFallback = Literal["strip", "reject"]
TTSPauseSupport = Literal["none", "ssml_break", "provider_native"]
TTSPronunciationSupport = Literal["none", "ssml_phoneme", "provider_native"]
TTSMarkerSupport = Literal["none", "provider_native"]


@dataclass(frozen=True)
class TTSInput:
    """Input payload for TTS providers.

    Attributes:
        text: Text (or SSML markup) to synthesize.
        format: Input format indicator. ``plain`` is raw text;
            ``ssml`` indicates XML SSML markup.
    """

    text: str
    format: TTSInputFormat = "plain"


@dataclass(frozen=True)
class TTSInputPolicy:
    """Provider-facing TTS input contract.

    ``accepted_formats`` describes what the provider can receive natively.
    EasyCat currently falls back by stripping unsupported SSML before calling
    provider ``synthesize`` methods, which is represented by
    ``unsupported_ssml="strip"``.
    """

    accepted_formats: Sequence[TTSInputFormat] = ("plain",)
    unsupported_ssml: TTSSSMLFallback = "strip"
    streaming_boundary: TTSStreamingBoundary = "sentence"
    pause_support: TTSPauseSupport = "none"
    pronunciation_support: TTSPronunciationSupport = "none"
    marker_support: TTSMarkerSupport = "none"
    provider_options: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        accepted_formats = tuple(dict.fromkeys(self.accepted_formats))
        invalid_formats = sorted(set(accepted_formats) - {"plain", "ssml"})
        if invalid_formats:
            raise ValueError(f"unsupported TTS input formats: {invalid_formats!r}")
        if "plain" not in accepted_formats:
            raise ValueError("TTS input policy must accept plain text")

        object.__setattr__(self, "accepted_formats", accepted_formats)
        object.__setattr__(self, "provider_options", MappingProxyType(dict(self.provider_options)))

    @classmethod
    def plain_text(
        cls,
        *,
        streaming_boundary: TTSStreamingBoundary = "sentence",
        provider_options: Mapping[str, Any] | None = None,
    ) -> TTSInputPolicy:
        """Return the default policy for providers that accept plain text only."""
        return cls(
            accepted_formats=("plain",),
            streaming_boundary=streaming_boundary,
            provider_options=provider_options or {},
        )

    @classmethod
    def native_ssml(
        cls,
        *,
        streaming_boundary: TTSStreamingBoundary = "sentence",
        pause_support: TTSPauseSupport = "ssml_break",
        pronunciation_support: TTSPronunciationSupport = "ssml_phoneme",
        marker_support: TTSMarkerSupport = "none",
        provider_options: Mapping[str, Any] | None = None,
    ) -> TTSInputPolicy:
        """Return a policy for providers that accept SSML natively."""
        return cls(
            accepted_formats=("plain", "ssml"),
            streaming_boundary=streaming_boundary,
            pause_support=pause_support,
            pronunciation_support=pronunciation_support,
            marker_support=marker_support,
            provider_options=provider_options or {},
        )

    @property
    def supports_ssml(self) -> bool:
        """Whether the provider accepts SSML without EasyCat stripping it."""
        return "ssml" in self.accepted_formats

    def accepts(self, format: TTSInputFormat) -> bool:
        """Return whether ``format`` can be sent to the provider unchanged."""
        return format in self.accepted_formats

    def to_dict(self) -> dict[str, Any]:
        """Serialize the policy using report-friendly primitive values."""
        payload: dict[str, Any] = {
            "accepted_formats": list(self.accepted_formats),
            "supports_ssml": self.supports_ssml,
            "unsupported_ssml": self.unsupported_ssml,
            "streaming_boundary": self.streaming_boundary,
            "pause_support": self.pause_support,
            "pronunciation_support": self.pronunciation_support,
            "marker_support": self.marker_support,
        }
        if self.provider_options:
            payload["provider_options"] = dict(self.provider_options)
        return payload


_SSML_INLINE_TAGS = frozenset({"emphasis", "say-as", "prosody", "sub", "phoneme", "lang", "w"})


# One SSML tag.  A bare ``>`` is legal inside a quoted attribute value, so a
# quoted value is matched as a unit rather than ending the tag at the first
# ``>``.  ``<`` is not legal there, which bounds each attempt at the next tag
# and keeps the scan linear.  The second alternative is the lenient fallback
# for a tag whose quotes do not pair up.
_SSML_TAG_RE = re.compile(
    r"<(?=[^>])(?:/?\s*(?P<name>[A-Za-z][\w:-]*))?(?:\"[^\"<]*+\"|'[^'<]*+'|[^'\"<>]++)*+>"
    r"|<(?=[^>])(?:/?\s*(?P<loose_name>[A-Za-z][\w:-]*))?[^>]*>"
)


def _drop_ssml_comments(text: str) -> str:
    """Remove ``<!-- ... -->`` comments, which may hold a bare ``>``."""
    parts: list[str] = []
    pos = 0
    while (start := text.find("<!--", pos)) != -1:
        end = text.find("-->", start + 4)
        if end == -1:
            # No terminator is left for this or any later opener.
            break
        parts.append(text[pos:start])
        pos = end + 3
    if not parts:
        return text
    parts.append(text[pos:])
    return "".join(parts)


# Elements whose text content is a pronunciation contract of its own (and may
# hold only text), so text transforms leave it untouched.
_SSML_VERBATIM_TEXT_TAGS = frozenset({"say-as", "sub", "phoneme"})


def _next_ssml_markup(text: str, pos: int) -> tuple[int, int, re.Match[str] | None] | None:
    """Return the next comment or tag span at or after *pos*.

    A terminated ``<!-- ... -->`` comment is one span (it may hold a bare
    ``>``), mirroring :func:`strip_ssml_tags`; the match is ``None`` for it.
    """
    tag = _SSML_TAG_RE.search(text, pos)
    comment_start = text.find("<!--", pos)
    if comment_start != -1 and (tag is None or comment_start <= tag.start()):
        comment_end = text.find("-->", comment_start + 4)
        if comment_end != -1:
            return comment_start, comment_end + 3, None
    if tag is None:
        return None
    return tag.start(), tag.end(), tag


def _map_ssml_text(text: str, transform: Callable[[str], str | None]) -> str | None:
    """Rewrite the text runs of SSML *text*, keeping all markup verbatim.

    *transform* receives each run between tags, entity-unescaped, and returns
    replacement SSML markup (escaped by the caller) or ``None`` to keep the
    run unchanged. Runs inside ``say-as``, ``sub``, and ``phoneme`` elements
    are never transformed. Returns ``None`` when no run changed.
    """
    import html

    rendered: list[str] = []
    changed = False
    verbatim_depth = 0
    pos = 0

    def _emit_text(run: str) -> None:
        nonlocal changed
        if not run:
            return
        replacement = None if verbatim_depth else transform(html.unescape(run))
        if replacement is None:
            rendered.append(run)
        else:
            rendered.append(replacement)
            changed = True

    while (markup := _next_ssml_markup(text, pos)) is not None:
        start, end, tag = markup
        _emit_text(text[pos:start])
        rendered.append(text[start:end])
        pos = end
        if tag is None:
            continue
        name = tag.group("name") or tag.group("loose_name")
        if name is None or name.lower() not in _SSML_VERBATIM_TEXT_TAGS:
            continue
        source = tag.group(0)
        if source.startswith("</"):
            verbatim_depth = max(0, verbatim_depth - 1)
        elif not source[:-1].rstrip().endswith("/"):
            verbatim_depth += 1
    _emit_text(text[pos:])
    return "".join(rendered) if changed else None


def strip_ssml_tags(text: str) -> str:
    """Best-effort conversion from SSML markup to plain text."""
    import html

    # Inline tags can wrap part of a word or sit against punctuation, so they
    # vanish without a trace; boundary and unknown tags become a space.
    def _replace_tag(match: re.Match[str]) -> str:
        name = match.group("name") or match.group("loose_name")
        return "" if name is not None and name.lower() in _SSML_INLINE_TAGS else " "

    without_tags = _SSML_TAG_RE.sub(_replace_tag, _drop_ssml_comments(text))
    collapsed = re.sub(r"\s+", " ", without_tags).strip()
    return html.unescape(collapsed)


def coerce_tts_input(payload: TTSInput | str) -> TTSInput:
    """Accept legacy string input and normalize to ``TTSInput``."""
    if isinstance(payload, TTSInput):
        return payload
    return TTSInput(text=payload, format="plain")


def resolve_tts_input_policy(provider: Any) -> TTSInputPolicy:
    """Return a provider's typed input policy, defaulting to plain text."""
    policy = getattr(provider, "input_policy", None)
    if policy is None:
        return TTSInputPolicy.plain_text()
    if not isinstance(policy, TTSInputPolicy):
        raise TypeError(
            "provider input_policy must be an easycat.tts.input.TTSInputPolicy instance"
        )
    return policy
