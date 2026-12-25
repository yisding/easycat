"""The processors between the agent and the speech: pronunciations and pauses."""

from __future__ import annotations

import re
from typing import Any

import pytest

from easycat.text.processors import (
    MAX_SSML_BREAK_MS,
    PauseProcessor,
    PhoneticReplacementProcessor,
    apply_output_processors,
    default_pronunciation_processors,
)
from easycat.tts.input import TTSInput, coerce_tts_input


def _process(processor: Any, text: TTSInput | str) -> TTSInput:
    """What the processor makes of a whole reply."""
    return processor.process(coerce_tts_input(text), is_final=True, is_streaming=False)


def test_phonetic_replacement_processor_replaces_whole_terms_case_insensitive() -> None:
    processor = PhoneticReplacementProcessor({"Siobhan": "shi-vawn", "Nguyen": "win"})
    payload = _process(processor, "Ask SIOBHAN and Nguyen, but not Nguyenston.")
    assert payload.text == "Ask shi-vawn and win, but not Nguyenston."
    assert payload.format == "plain"


def test_phonetic_replacement_processor_does_not_rewrite_its_own_output() -> None:
    processor = PhoneticReplacementProcessor({"AI": "A I", "I": "eye"})
    payload = _process(processor, "AI and I")
    assert payload.text == "A I and eye"


def test_phonetic_replacement_does_not_rewrite_already_spoken_terms() -> None:
    """``"Dr"`` becomes ``"Doctor"``, and the rule for ``"Doctor"`` must not change that again."""
    processor = PhoneticReplacementProcessor({"Dr": "Doctor", "Doctor": "Dok-tur"})
    payload = _process(processor, "Dr Smith asked the Doctor.")
    assert payload.text == "Doctor Smith asked the Dok-tur."


def test_default_pronunciation_processors_order() -> None:
    processors = default_pronunciation_processors(
        name_pronunciations={"Siobhan": "shi-vawn"},
        phone_pause_ms=150,
    )
    assert isinstance(processors[0], PhoneticReplacementProcessor)
    assert isinstance(processors[1], PauseProcessor)
    assert processors[1].style == "ellipsis"
    assert processors[1].pause_ms == 150


def test_regex_pause_processor_inserts_breaks_for_user_pattern() -> None:
    processor = PauseProcessor(
        pattern=r"ticket\s+#?\d+",
        pause_ms=180,
        unit_pattern=r"\d",
        minimum_units=2,
        flags=0,
        style="ssml",
    )
    payload = _process(processor, "Please reference ticket #48291 before the call.")
    assert payload.format == "ssml"
    assert '<break time="180ms"/>' in payload.text
    assert "4 <break" in payload.text


@pytest.mark.parametrize(
    "text",
    [
        "Released on 2024-01-15.",
        "Released on 2024/01/15.",
        "Meeting 2024-01-15 at 10.30",
        "10:30 2024-01-15",
        "Revenue grew in 2023 (12.5%) overall.",
        "Pi is roughly 3.14159265.",
        "The ratio was 123.4567890.",
        "Scores: 12 34 56 78.",
        "Upgrade to 1.2.3.4.5.6.7 today.",
        "Room 555\n1234 is free.",
        "Call 555\n123\n4567 later.",
        "Part 555-123-4567-89 shipped.",
        "ID 12-555-1234 closed.",
        "2024-01-15",
        "12.5%",
        "100-2000",
        "Read pages 100-2000 first.",
        "pages 555-1234",
        "Valid range 555-1234 to 555-9999.",
        "Serial 12345678901 shipped.",
        "Path a/555-2671 moved.",
        "At 10:555-2671 it stopped.",
        "Token x)555-2671 expired.",
        "Extension 415-555-2671/22 is busy.",
        r"File C:\Users\4155552671 saved.",
        r"File D:\2024\415-555-2671 saved.",
        "Call +1 2345 6789 0123 4567 8901 now.",
        "Call +123 4567 8901 2345 6789.",
        "Call +44 7911 12345678901 now.",
        "He was recalled 555-0100 times.",
        # Only ``x`` and ``ext`` with digits can touch the number.
        "Call 415-555-2671abc.",
        "Call 415-555-2671xyz22.",
        "Call 415-555-2671x.",
        "Call 415-555-2671ext.",
    ],
)
def test_other_numbers_stay_as_they_are(text: str) -> None:
    """Dates, decimals, ranges and runs of short numbers are not phone numbers.

    Three and four digits with a dash need a word such as "call" or "tel:" before them.
    """
    payload = TTSInput(text)
    assert _process(default_pronunciation_processors()[-1], payload) is payload


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Call (415) 555-2671.", "Call <4155552671>."),
        ("Call 415-555-2671.", "Call <4155552671>."),
        ("Call 415.555.2671.", "Call <4155552671>."),
        ("Call 415 555 0142.", "Call <4155550142>."),
        ("Call 555-0100.", "Call <5550100>."),
        ("call me at 555-0100", "call me at <5550100>"),
        ("Phone number: 555-0100", "Phone number: <5550100>"),
        ("Text me at 555-0100", "Text me at <5550100>"),
        ("Text us at 555-0100", "Text us at <5550100>"),
        ("Fax number: 555-0100", "Fax number: <5550100>"),
        ("Cell number is 555-0100", "Cell number is <5550100>"),
        ("Contact: 555-0100", "Contact: <5550100>"),
        ("Tel: 555-0100", "Tel: <5550100>"),
        ("(415) 555-2671", "<4155552671>"),
        ("1(415)555-2671", "<14155552671>"),
        ("Call 1(415)555-2671 now.", "Call <14155552671> now."),
        ("+1 415 555 2671", "<14155552671>"),
        ("+44 20 7946 0958", "<442079460958>"),
        ("Call +1 (555) 123-4567.", "Call <15551234567>."),
        ("Call +1 415 555 0100.", "Call <14155550100>."),
        ("Call +44 20 7946 0958.", "Call <442079460958>."),
        ("Call 2024-01-15 at (415) 555-2671.", "Call 2024-01-15 at <4155552671>."),
        # UK mobile, the national-standard 4+6 grouping.
        ("Call +44 7911 123456.", "Call <447911123456>."),
        # Indian mobile, the usual 5+5 grouping.
        ("Call +91 98765 43210.", "Call <919876543210>."),
        # German landline: area code plus an unbroken subscriber number.
        ("Call +49 30 12345678.", "Call <493012345678>."),
        # Brazilian mobile, 2+5+4.
        ("Call +55 11 91234-5678.", "Call <5511912345678>."),
        # An extension that is glued to the number stays as it is written.
        ("Call 415-555-2671x22.", "Call <4155552671>x22."),
        ("Call (415) 555-2671x22.", "Call <4155552671>x22."),
        ("Call 415-555-2671X22.", "Call <4155552671>X22."),
        ("Call 415-555-2671ext22.", "Call <4155552671>ext22."),
        ("Call 415-555-2671ext.22.", "Call <4155552671>ext.22."),
    ],
)
def test_a_phone_number_is_spoken_digit_by_digit(text: str, expected: str) -> None:
    """``<4155>`` in the expected text stands for ``4 ... 1 ... 5 ... 5``."""
    expected = re.sub(r"<(\d+)>", lambda digits: " ... ".join(digits[1]), expected)

    result = _process(default_pronunciation_processors()[-1], text)

    assert (result.text, result.format) == (expected, "plain")


def test_default_pronunciation_helper_can_opt_into_exact_ssml_breaks() -> None:
    processors = default_pronunciation_processors(
        phone_pause_style="ssml",
        phone_pause_ms=130,
    )
    payload = _process(processors[-1], "Call 415-555-2671.")

    assert payload.format == "ssml"
    assert '<break time="130ms"/>' in payload.text


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ({"style": "ellipsis", "ellipsis_count": 1}, "4 ... 8 ... 2"),
        ({"style": "ellipsis", "ellipsis_count": 2}, "4 ... ... 8 ... ... 2"),
        ({"style": "emdash"}, "4 — 8 — 2"),
        # Groups in the pattern of a unit do not matter.
        ({"style": "ellipsis", "unit_pattern": r"(\d)"}, "4 ... 8 ... 2"),
    ],
)
def test_the_styles_of_a_pause_in_plain_text(settings: dict[str, Any], expected: str) -> None:
    settings = {"unit_pattern": r"\d", "minimum_units": 2} | settings
    result = _process(PauseProcessor(pattern=r"ticket\s+#?\d+", **settings), "ticket #482")
    assert (result.text, result.format) == (expected, "plain")


def test_pause_processor_escapes_literal_break_markup_from_model_text() -> None:
    processor = PauseProcessor(
        pattern=r"ticket\s+#?\d+",
        pause_ms=180,
        unit_pattern=r"\d",
        minimum_units=2,
        style="ssml",
    )
    payload = _process(processor, 'Literal <break time="999999ms"/> text before ticket #48291.')

    assert payload.format == "ssml"
    assert "&lt;break time=&quot;999999ms&quot;/&gt;" in payload.text
    assert '<break time="999999ms"/>' not in payload.text
    assert '<break time="180ms"/>' in payload.text


def test_pause_processor_clamps_ssml_break_duration() -> None:
    processor = PauseProcessor(
        pattern=r"ticket\s+#?\d+",
        pause_ms=99_999,
        unit_pattern=r"\d",
        minimum_units=2,
        style="ssml",
    )
    payload = _process(processor, "Please reference ticket #48291 before the call.")

    assert payload.format == "ssml"
    assert f'<break time="{MAX_SSML_BREAK_MS}ms"/>' in payload.text
    assert '<break time="99999ms"/>' not in payload.text


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"style": "comma"}, "pause style"),
        ({"minimum_units": 0}, "minimum_units"),
        ({"minimum_units": True}, "minimum_units"),
        ({"style": "ellipsis", "ellipsis_count": 0}, "ellipsis_count"),
        ({"style": "ellipsis", "ellipsis_count": True}, "ellipsis_count"),
        ({"pattern": "["}, "invalid pattern"),
        ({"unit_pattern": "["}, "invalid unit_pattern"),
    ],
)
def test_pause_processor_rejects_invalid_policy(kwargs, message) -> None:
    with pytest.raises(ValueError, match=message):
        PauseProcessor(**({"pattern": r"\d+"} | kwargs))


def test_pause_processor_no_match_preserves_original_payload() -> None:
    payload = TTSInput('<speak>Keep <break time="50ms"/> this.</speak>', format="ssml")
    processor = PauseProcessor(pattern=r"ticket\s+#?\d+", unit_pattern=r"\d")

    result = _process(processor, payload)

    assert result is payload


def test_phonetic_replacement_empty_key_does_not_inject_text() -> None:
    processor = PhoneticReplacementProcessor({"": "x"})
    payload = TTSInput(text="Hi, there", format="plain")

    result = _process(processor, payload)

    assert result.text == "Hi, there"


def test_chained_ssml_pause_processors_keep_earlier_breaks() -> None:
    processors = [
        *default_pronunciation_processors(phone_pause_style="ssml", phone_pause_ms=130),
        PauseProcessor(
            pattern=r"\b[A-Z]{2}\d{4}\b",
            pause_ms=200,
            unit_pattern=r"\w",
            style="ssml",
        ),
    ]

    payload = apply_output_processors(
        TTSInput("Call 415-555-2671 about order AB1234."),
        processors,
        is_final=True,
        is_streaming=False,
    )

    assert payload.format == "ssml"
    # Order-code pauses from the second processor are present...
    assert '<break time="200ms"/>' in payload.text
    # ...but the phone-number pauses from the first processor must survive too.
    assert '<break time="130ms"/>' in payload.text


def test_ssml_pause_processor_keeps_wrapper_markup_on_match() -> None:
    processor = PauseProcessor(pattern=r"\d{4}", unit_pattern=r"\d", pause_ms=90, style="ssml")
    payload = TTSInput('<speak><prosody rate="slow">code 1234</prosody></speak>', format="ssml")

    result = _process(processor, payload)

    assert result.format == "ssml"
    assert result.text == (
        '<speak><prosody rate="slow">code 1 <break time="90ms"/> 2 <break time="90ms"/> 3 '
        '<break time="90ms"/> 4</prosody></speak>'
    )


def test_ssml_input_pause_processor_never_matches_inside_tags_or_say_as() -> None:
    processor = PauseProcessor(pattern=r"\d{4}", unit_pattern=r"\d", style="ellipsis")
    text = (
        '<speak><break time="1234ms"/><say-as interpret-as="digits">5678</say-as>'
        "<!-- 4321 --> 9012 &amp; more</speak>"
    )

    result = _process(processor, TTSInput(text, format="ssml"))

    assert result.format == "ssml"
    assert result.text == (
        '<speak><break time="1234ms"/><say-as interpret-as="digits">5678</say-as>'
        "<!-- 4321 --> 9 ... 0 ... 1 ... 2 &amp; more</speak>"
    )


def test_phonetic_replacement_after_ssml_pauses_keeps_breaks() -> None:
    processors = [
        PauseProcessor(pattern=r"\d{4}", unit_pattern=r"\d", pause_ms=90, style="ssml"),
        PhoneticReplacementProcessor({"Nguyen": "Win"}),
    ]

    result = apply_output_processors(
        TTSInput("Nguyen, code 1234."), processors, is_final=True, is_streaming=False
    )

    assert result.format == "ssml"
    assert result.text.count('<break time="90ms"/>') == 3
    assert result.text.startswith("<speak>Win, code 1 ")


@pytest.mark.parametrize(
    ("ssml", "expected"),
    [
        # An inline tag does not end a word: ``McDonald`` is not ``Donald``.
        ("<speak>Mc<emphasis>Donald</emphasis></speak>", None),
        ("<speak><emphasis>Donald</emphasis>son</speak>", None),
        # A standalone word inside an inline tag still matches.
        (
            "<speak>Hi <emphasis>Donald</emphasis>!</speak>",
            "<speak>Hi <emphasis>DON-uld</emphasis>!</speak>",
        ),
        # A break or block tag separates words.
        (
            '<speak>Donald<break time="1s"/>Donald</speak>',
            '<speak>DON-uld<break time="1s"/>DON-uld</speak>',
        ),
        (
            "<speak><s>Donald</s><s>Donald</s></speak>",
            "<speak><s>DON-uld</s><s>DON-uld</s></speak>",
        ),
    ],
)
def test_phonetic_replacement_keeps_word_boundaries_across_ssml_tags(
    ssml: str, expected: str | None
) -> None:
    processor = PhoneticReplacementProcessor({"Donald": "DON-uld"})
    payload = TTSInput(text=ssml, format="ssml")

    result = _process(processor, payload)

    assert result.text == (ssml if expected is None else expected)
    assert result.format == "ssml"


@pytest.mark.parametrize("style", ["ellipsis", "ssml"])
@pytest.mark.parametrize(
    ("ssml", "paced"),
    [
        # Digits split by an inline tag form one longer identifier.
        ("<speak>123<emphasis>4155552671</emphasis></speak>", False),
        ("<speak>4155552671<emphasis>9</emphasis></speak>", False),
        # A standalone number inside an inline tag is still paced.
        ("<speak><emphasis>4155552671</emphasis></speak>", True),
        # A phone cue before the inline tag still qualifies a local number.
        ("<speak>Call <emphasis>555-0100</emphasis></speak>", True),
    ],
)
def test_phone_pacing_keeps_number_boundaries_across_ssml_tags(
    ssml: str, paced: bool, style: str
) -> None:
    processors = default_pronunciation_processors(phone_pause_style=style)

    result = apply_output_processors(
        TTSInput(text=ssml, format="ssml"), processors, is_final=True, is_streaming=False
    )

    assert result.format == "ssml"
    assert (result.text != ssml) is paced
