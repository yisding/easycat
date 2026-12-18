"""Regression tests for ``PauseProcessor.pause_ms`` validation.

``PauseProcessor.__post_init__`` validates ``style``, ``minimum_units``,
``ellipsis_count``, ``pattern`` and ``unit_pattern``, but never ``pause_ms``.
The bad value only surfaces when a ``style="ssml"`` match is rendered:

- ``pause_ms=True``: ``max(0, min(True, 5000))`` is ``True``, so the payload
  contains ``<break time="Truems"/>``, which is not a valid SSML time value.
- ``pause_ms="200"`` or ``None``: ``min(value, 5000)`` raises ``TypeError``
  inside ``process()``. ``apply_output_processors`` fails open, so the
  processor is silently skipped (with a warning) on every chunk and the
  pauses are never inserted.

``default_pronunciation_processors(phone_pause_ms=...)`` forwards the value
unchanged, so it has the same problem.

The xfails are strict: a fix that validates ``pause_ms`` at construction
flips them to failures, and the markers should then be removed.
"""

from __future__ import annotations

import logging

import pytest

from easycat.llm_output_processing import (
    PauseProcessor,
    apply_output_processors,
    default_pronunciation_processors,
)
from easycat.tts.input import TTSInput

_INVALID_PAUSE_MS = [
    pytest.param(True, id="bool"),
    pytest.param("200", id="str"),
    pytest.param(None, id="none"),
]


def _ssml_processor(pause_ms: object) -> PauseProcessor:
    return PauseProcessor(
        pattern=r"\d{4}",
        pause_ms=pause_ms,  # type: ignore[arg-type]
        unit_pattern=r"\d",
        style="ssml",
    )


def _run(processor: PauseProcessor, text: str = "code 1234") -> TTSInput:
    return apply_output_processors(
        TTSInput(text=text, format="plain"),
        [processor],
        is_final=True,
        is_streaming=False,
    )


@pytest.mark.xfail(
    strict=True,
    reason="PauseProcessor does not validate pause_ms at construction",
)
@pytest.mark.parametrize("pause_ms", _INVALID_PAUSE_MS)
def test_invalid_pause_ms_is_rejected_at_construction(pause_ms: object) -> None:
    with pytest.raises(ValueError, match="pause_ms"):
        _ssml_processor(pause_ms)


@pytest.mark.xfail(
    strict=True,
    reason="default_pronunciation_processors forwards an unvalidated phone_pause_ms",
)
def test_default_pronunciation_processors_reject_bool_phone_pause_ms() -> None:
    with pytest.raises(ValueError, match="pause_ms"):
        default_pronunciation_processors(phone_pause_ms=True, phone_pause_style="ssml")


@pytest.mark.xfail(
    strict=True,
    reason='pause_ms=True renders <break time="Truems"/>',
)
def test_bool_pause_ms_never_renders_a_non_numeric_break_time() -> None:
    try:
        processor = _ssml_processor(True)
    except ValueError:
        return  # Rejected at construction: the fix this test is waiting for.
    rendered = _run(processor).text
    assert "Truems" not in rendered, rendered


@pytest.mark.xfail(
    strict=True,
    reason="a str pause_ms raises TypeError in process(); the processor is skipped",
)
def test_str_pause_ms_does_not_silently_disable_the_processor(
    caplog: pytest.LogCaptureFixture,
) -> None:
    try:
        processor = _ssml_processor("200")
    except ValueError:
        return  # Rejected at construction: the fix this test is waiting for.
    with caplog.at_level(logging.WARNING, logger="easycat.llm_output_processing"):
        result = _run(processor)
    assert "Output processor failed" not in caplog.text
    assert "<break" in result.text, result


# ── Controls (pass today) ──────────────────────────────────────────


def test_int_pause_ms_renders_ssml_breaks() -> None:
    result = _run(_ssml_processor(120))
    assert result.format == "ssml"
    assert result.text == (
        '<speak>code 1 <break time="120ms"/> 2 <break time="120ms"/> '
        '3 <break time="120ms"/> 4</speak>'
    )


@pytest.mark.parametrize("minimum_units", [True, 0, "2"])
def test_sibling_minimum_units_is_already_validated(minimum_units: object) -> None:
    with pytest.raises(ValueError, match="minimum_units"):
        PauseProcessor(pattern=r"\d+", minimum_units=minimum_units)  # type: ignore[arg-type]
