"""Tests for easycat.strip_markdown — detection and stripping utilities."""

from __future__ import annotations

import re
import sys
from collections.abc import Callable

import pytest

from easycat.strip_markdown import _MarkdownReferenceScanner, has_markdown, strip_markdown

# ── Adversarial DoS payloads ───────────────────────────────────────
#
# These exercise the bracket-scanning paths that were previously quadratic
# (O(n^2)) on unbalanced input. ``"[" * n`` and ``"[" * n + "]"`` forced
# ``strip_markdown`` to rescan every opener to end-of-string, and
# ``"[" * n + ")"`` did the same for ``has_markdown``. The builders keep
# functional coverage for those malformed shapes without wall-clock assertions.
_ADVERSARIAL_PAYLOADS: tuple[tuple[str, Callable[[int], str]], ...] = (
    ("open_brackets", lambda n: "[" * n),
    ("open_brackets_then_paren", lambda n: "[" * n + ")"),
    ("open_brackets_then_close", lambda n: "[" * n + "]"),
)


def _malformed_destinations(count: int) -> str:
    return " ".join("[label](()" for _ in range(count))


# ── has_markdown detection ─────────────────────────────────────────


class TestHasMarkdown:
    def test_plain_text(self) -> None:
        assert not has_markdown("Hello, how can I help you today?")

    def test_bold(self) -> None:
        assert has_markdown("This is **bold** text")

    def test_italic_asterisk(self) -> None:
        assert has_markdown("This is *italic* text")

    def test_italic_underscore(self) -> None:
        assert has_markdown("This is _italic_ text")

    def test_bold_underscore(self) -> None:
        assert has_markdown("This is __bold__ text")

    def test_heading(self) -> None:
        assert has_markdown("# Heading")

    def test_heading_h3(self) -> None:
        assert has_markdown("### Sub-heading")

    def test_link(self) -> None:
        assert has_markdown("Click [here](https://example.com)")

    def test_link_with_parenthesized_url(self) -> None:
        assert has_markdown("See [Function](https://en.wikipedia.org/wiki/Function_(math))")

    def test_inline_code(self) -> None:
        assert has_markdown("Use `print()` to debug")

    def test_fenced_code_block(self) -> None:
        assert has_markdown("```\nprint('hello')\n```")

    def test_unordered_list(self) -> None:
        assert has_markdown("- item one\n- item two")

    def test_ordered_list(self) -> None:
        assert has_markdown("1. first\n2. second")

    def test_blockquote(self) -> None:
        assert has_markdown("> This is a quote")

    def test_horizontal_rule(self) -> None:
        assert has_markdown("---")

    @pytest.mark.parametrize(
        "rule",
        [
            "---",
            "***",
            "___",
            "* * *",
            "_ _ _",
        ],
    )
    def test_horizontal_rule_variants_match_strip_markdown(self, rule: str) -> None:
        """Every thematic break ``strip_markdown`` removes is also detected."""
        text = f"Intro\n\n{rule}\n\nNext"
        assert strip_markdown(text) == "Intro\n\nNext"
        assert has_markdown(text)

    def test_image(self) -> None:
        assert has_markdown("![alt text](image.png)")

    def test_image_with_parenthesized_url(self) -> None:
        assert has_markdown("![alt text](https://example.com/a(b))")

    def test_strikethrough(self) -> None:
        assert has_markdown("~~deleted~~")

    def test_snake_case_not_detected(self) -> None:
        """Underscores in snake_case identifiers should not trigger detection."""
        assert not has_markdown("The variable my_variable_name is defined")

    @pytest.mark.parametrize(
        "text",
        ["foo__bar__baz", "Files test__one.py and test__two.py", "a__b c__d"],
    )
    def test_intraword_double_underscores_not_detected(self, text: str) -> None:
        """Intraword ``__`` runs cannot open or close bold, so they are not markdown."""
        assert not has_markdown(text)

    def test_empty_string(self) -> None:
        assert not has_markdown("")

    @pytest.mark.parametrize(
        "build", [b for _, b in _ADVERSARIAL_PAYLOADS], ids=[n for n, _ in _ADVERSARIAL_PAYLOADS]
    )
    def test_adversarial_brackets_not_detected(self, build: Callable[[int], str]) -> None:
        assert has_markdown(build(2000)) is False


class TestMarkdownReferenceScanner:
    @pytest.mark.parametrize(
        ("text", "detected", "expected"),
        [
            (
                "broken [x](a(b) then [ok](url)",
                True,
                "broken [x](a(b) then ok url",
            ),
            (
                "broken [x](a(b then [ok](url)",
                False,
                "broken [x](a(b then [ok](url)",
            ),
            (
                r"broken [x](a(b\) then [ok](url)",
                True,
                "broken [x](a(b) then ok url",
            ),
            ("![one](img) and [two](url)", True, "one and two url"),
            ("[label]   (url)", True, "label url"),
            ("[outer [inner]](url)", True, "outer [inner] url"),
            ('[Docs](https://example.test "title")', True, "Docs https://example.test"),
        ],
    )
    def test_detection_and_rendering_share_reference_policy(
        self,
        text: str,
        detected: bool,
        expected: str,
    ) -> None:
        assert has_markdown(text) is detected
        assert strip_markdown(text) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "Press [Enter] (the big key on the right) to continue.",
            "Choose [yes] (or no) now.",
            "Press [Enter](the big key) now.",
            "Item [1] (see above).",
            "![chart] (shown below)",
            '[Docs](https://example.test "title" extra)',
            "[Enter]\n(Return)",
            "[Enter]\r\n(Return)",
            "[Enter]\v(Return)",
            "[Enter]\f(Return)",
            "[Enter]\x85(Return)",
            "[Enter]\u2028(Return)",
            "[Enter]\u2029(Return)",
            "[a](<b\u2028c>)",
        ],
    )
    def test_bracketed_prose_before_parenthetical_is_kept_verbatim(self, text: str) -> None:
        """A parenthetical that is not a valid link destination is prose.

        The scanner used to treat any ``[x] (...)`` as a link and keep only the
        first word inside the parentheses as its "URL", so ``Press [Enter]
        (the big key on the right)`` was spoken as ``Press Enter the``. A line
        break between ``]`` and ``(`` also made one.
        """
        assert has_markdown(text) is False
        assert strip_markdown(text) == text

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("[Enter] (Return)", "Enter Return"),
            ("[Docs](https://example.test 'title')", "Docs https://example.test"),
            ("[Docs](https://example.test (title))", "Docs https://example.test"),
            ('[Docs](https://example.test "a \\" b")', "Docs https://example.test"),
            ("[Docs](<https://example.test/a b> 'title')", "Docs https://example.test/a b"),
            ("[Docs]( https://example.test )", "Docs https://example.test"),
            ("[Docs]()", "Docs"),
            ("![alt](img.png 'caption')", "alt"),
            ("[x](not a url) then [ok](url)", "[x](not a url) then ok url"),
            ("[x]([ok](url) more)", "[x](ok url more)"),
            ("[x](foo\\ 'title')", "x foo\\"),
        ],
    )
    def test_valid_destinations_with_titles_still_render(self, text: str, expected: str) -> None:
        assert has_markdown(text) is True
        assert strip_markdown(text) == expected

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("[x](<foo\\>bar>)", "x foo\\>bar"),
            ("[x](<foo\\>bar> 'title')", "x foo\\>bar"),
        ],
    )
    def test_escaped_angle_close_stays_inside_destination(self, text: str, expected: str) -> None:
        """A backslash-escaped ``>`` does not close an ``<...>`` destination,
        and the rendered URL runs to the unescaped closing ``>``."""
        assert has_markdown(text) is True
        assert strip_markdown(text) == expected

    def test_backslash_does_not_escape_whitespace_in_destination(self) -> None:
        """CommonMark only escapes ASCII punctuation: ``foo\\ bar`` is two
        tokens, so the parenthetical is not a destination and stays prose."""
        text = "Use [x](foo\\ bar) here."
        assert has_markdown(text) is False
        assert strip_markdown(text) == text

    @pytest.mark.parametrize(
        "build",
        [
            lambda n: "[a](" * n + "x y" + ")" * n,
            lambda n: "[a](<" * n + "x y" + ")" * n,
        ],
        ids=["nested_tokens", "nested_angle"],
    )
    def test_nested_invalid_destinations_are_left_verbatim(
        self, build: Callable[[int], str]
    ) -> None:
        text = build(2000)
        assert has_markdown(text) is False
        assert strip_markdown(text) == text

    @pytest.mark.parametrize(
        ("prefix", "inner"),
        [
            ("[a](", 'x "{title}"'),
            ("[a](<", 'x> "{title}"'),
            ("[a](", "x ({title})"),
        ],
        ids=["double_quoted", "angle_double_quoted", "parenthesized"],
    )
    def test_nested_candidates_sharing_one_title_scan_it_once(
        self, monkeypatch: pytest.MonkeyPatch, prefix: str, inner: str
    ) -> None:
        """Every nesting level resolves to the same title start; only the
        innermost level's destination ends with the title, so it alone is a
        link. Each title start must be matched once, not once per level, or
        the scan turns quadratic in the nesting depth times the title length.
        """
        import easycat.strip_markdown as module

        title_pattern = module._LINK_TITLE_RE
        title_starts: list[int] = []

        class _CountingPattern:
            def match(self, text: str, pos: int = 0) -> re.Match[str] | None:
                title_starts.append(pos)
                return title_pattern.match(text, pos)

            def fullmatch(self, text: str, pos: int = 0, endpos: int = sys.maxsize) -> object:
                title_starts.append(pos)
                return title_pattern.fullmatch(text, pos, endpos)

        monkeypatch.setattr(module, "_LINK_TITLE_RE", _CountingPattern())
        n = 2000
        text = prefix * n + inner.format(title="t" * n) + ")" * n
        expected = prefix * (n - 1) + "a x" + ")" * (n - 1)

        assert has_markdown(text) is True
        assert title_starts
        assert len(title_starts) == len(set(title_starts))

        title_starts.clear()
        assert strip_markdown(text) == expected
        assert title_starts
        assert len(title_starts) == len(set(title_starts))

    def test_scanner_yields_consecutive_typed_references(self) -> None:
        references = list(
            _MarkdownReferenceScanner('![diagram](image.png) [Docs](https://example.test "title")')
        )

        assert [reference.is_image for reference in references] == [True, False]
        assert [reference.label for reference in references] == ["diagram", "Docs"]
        assert [reference.destination_url for reference in references] == [
            "image.png",
            "https://example.test",
        ]


# ── strip_markdown ─────────────────────────────────────────────────


class TestStripMarkdown:
    def test_empty_string(self) -> None:
        assert strip_markdown("") == ""

    def test_plain_text_unchanged(self) -> None:
        text = "Hello, how can I help you today?"
        assert strip_markdown(text) == text

    def test_bold_asterisks(self) -> None:
        assert strip_markdown("This is **bold** text") == "This is bold text"

    def test_bold_underscores(self) -> None:
        assert strip_markdown("This is __bold__ text") == "This is bold text"

    def test_italic_asterisk(self) -> None:
        assert strip_markdown("This is *italic* text") == "This is italic text"

    def test_italic_underscore(self) -> None:
        assert strip_markdown("This is _italic_ text") == "This is italic text"

    def test_bold_italic(self) -> None:
        assert strip_markdown("This is ***bold italic*** text") == "This is bold italic text"

    def test_strikethrough(self) -> None:
        assert strip_markdown("This is ~~deleted~~ text") == "This is deleted text"

    def test_inline_code(self) -> None:
        assert strip_markdown("Use `print()` for output") == "Use print() for output"

    def test_inline_code_preserves_literal_markdown_chars(self) -> None:
        text = "Use `__init__` and `*args*` literally"
        assert strip_markdown(text) == "Use __init__ and *args* literally"

    def test_inline_code_tts_normalization(self) -> None:
        text = "Use `print()` and `__init__`."
        assert (
            strip_markdown(text, normalize_code_spans=True)
            == "Use print open paren close paren and dunder init."
        )

    @pytest.mark.xfail(
        strict=True,
        reason="the `==` speech rule runs before `!=`, so it consumes the tail of `!==` and "
        "leaves a bare `!`: strict inequality is spoken as '! equals equals'",
    )
    @pytest.mark.parametrize(
        "text",
        ["Use `a !== b` here.", "The `!==` operator.", "```js\nx !== y\n```"],
    )
    def test_strict_inequality_code_tts_normalization_keeps_negation(self, text: str) -> None:
        # ``!=`` reads "not equals" and ``===`` reads "triple equals"; ``!==``
        # must not degrade to an unspeakable ``!`` followed by "equals equals",
        # which a TTS engine voices as plain equality.
        spoken = strip_markdown(text, normalize_code_spans=True)
        equality = strip_markdown(text.replace("!==", "=="), normalize_code_spans=True)

        assert "!" not in spoken
        assert spoken != equality

    @pytest.mark.parametrize("whitespace", ["  ", "\t", "\v", "\N{NO-BREAK SPACE}"])
    def test_plain_inline_code_still_collapses_whitespace(self, whitespace: str) -> None:
        text = f"say `hello{whitespace}world` now"

        assert strip_markdown(text, normalize_code_spans=True) == "say hello world now"

    def test_long_inline_code_not_tts_normalized(self) -> None:
        text = "Use `very_long_identifier_name_for_internal_config`."
        assert (
            strip_markdown(text, normalize_code_spans=True)
            == "Use very_long_identifier_name_for_internal_config."
        )

    def test_many_inline_code_spans_are_restored(self) -> None:
        text = " ".join("`x`" for _ in range(1_000))
        result = strip_markdown(text, normalize_code_spans=True)

        assert result == " ".join("x" for _ in range(1_000))

    def test_oversized_token_shaped_digits_left_unchanged(self) -> None:
        # A real code span stashes one placeholder (index 0), then the input
        # carries a token-shaped substring with a 5000-digit run. The digit run
        # exceeds the largest stashed index width, so restoration must leave it
        # untouched without raising (int() caps very long digit strings).
        #
        # The sentinel delimiters are stripped from the input before stashing,
        # so this shape can only arise from the restore pass itself; the guard
        # is asserted directly on ``_restore_code_spans`` (gh 1069).
        from easycat.strip_markdown import (
            _CODE_TOKEN_CLOSE,
            _CODE_TOKEN_OPEN,
            _restore_code_spans,
        )

        oversized_token = _CODE_TOKEN_OPEN + ("1" * 5000) + _CODE_TOKEN_CLOSE
        placeholder = f"{_CODE_TOKEN_OPEN}0{_CODE_TOKEN_CLOSE}"

        result = _restore_code_spans(f"{placeholder} {oversized_token}", ["code"])

        assert result == f"code {oversized_token}"

    def test_literal_plaintext_token_text_is_preserved(self) -> None:
        # The sentinel used to be plaintext, so a literal occurrence in model
        # output was replaced with an unrelated stashed code span: this input
        # returned "code literal plus code" (gh 1069).
        text = "EASYCATCODETOKEN0X literal plus `code`"

        assert strip_markdown(text) == "EASYCATCODETOKEN0X literal plus code"

    def test_preexisting_sentinel_delimiters_cannot_collide(self) -> None:
        # A private-use delimiter arriving in the input is dropped before
        # stashing, so it can never be read back as a placeholder index.
        from easycat.strip_markdown import _CODE_TOKEN_CLOSE, _CODE_TOKEN_OPEN

        injected = f"{_CODE_TOKEN_OPEN}0{_CODE_TOKEN_CLOSE}"

        assert strip_markdown(f"{injected} literal plus `code`") == "0 literal plus code"

    def test_link(self) -> None:
        assert (
            strip_markdown("Visit [Google](https://google.com) for search")
            == "Visit Google https://google.com for search"
        )

    def test_image_removed(self) -> None:
        assert strip_markdown("Look at this: ![photo](image.jpg)") == "Look at this: photo"

    def test_link_with_parenthesized_url(self) -> None:
        text = "See [Function](https://en.wikipedia.org/wiki/Function_(mathematics))."
        assert (
            strip_markdown(text)
            == "See Function https://en.wikipedia.org/wiki/Function_(mathematics)."
        )

    def test_image_with_parenthesized_url(self) -> None:
        text = "Diagram: ![plot](https://example.com/a(b))."
        assert strip_markdown(text) == "Diagram: plot."

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            (
                "[![build](https://img.shields.io/b.svg)](https://ci.example.com)",
                "build https://ci.example.com",
            ),
            ("See [![logo](a.png)](https://x.com) here", "See logo https://x.com here"),
            ("[![moon](moon.jpg)](/uri)", "moon /uri"),
            ("[a ![b](c) d](e)", "a b d e"),
        ],
        ids=["badge", "badge-in-sentence", "commonmark-moon", "image-mid-label"],
    )
    def test_image_nested_in_link_label_renders_as_alt_text(
        self, text: str, expected: str
    ) -> None:
        """A badge-style ``[![alt](img)](url)`` speaks the alt text and link URL.

        The scanner resumed after the outer destination without rendering the
        label, so the inner image markup and its URL reached TTS verbatim.
        """
        assert strip_markdown(text) == expected

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("[a [b](c) d](e)", "a b c d e"),
            ("![alt [x](y)](img.png)", "alt x y"),
            ("[outer [inner]](url)", "outer [inner] url"),
        ],
        ids=["link-in-link-label", "link-in-image-alt", "bare-brackets-in-label"],
    )
    def test_nested_references_in_labels_are_rendered(self, text: str, expected: str) -> None:
        """Links nested in labels render too; bracket pairs without a destination stay."""
        assert strip_markdown(text) == expected

    def test_deeply_nested_link_labels_do_not_exhaust_the_stack(self) -> None:
        """Adversarial ``[[[...x](u)](u)`` nesting must not raise RecursionError.

        Label rendering recurses once per nesting level, so it is depth-capped:
        the outer levels render and the deepest label is left literal.
        """
        depth = 2000
        payload = "[" * depth + "x" + "](u)" * depth
        result = strip_markdown(payload)
        assert result.endswith(")](u) u u u u u")
        assert result.count("u") == depth

    @pytest.mark.parametrize(
        "build", [b for _, b in _ADVERSARIAL_PAYLOADS], ids=[n for n, _ in _ADVERSARIAL_PAYLOADS]
    )
    def test_adversarial_brackets_left_intact(self, build: Callable[[int], str]) -> None:
        payload = build(2000)
        assert strip_markdown(payload) == payload

    def test_malformed_destinations_are_left_intact(self) -> None:
        payload = _malformed_destinations(100)
        assert strip_markdown(payload) == payload

    def test_heading_h1(self) -> None:
        assert strip_markdown("# Main Title") == "Main Title"

    def test_heading_h3(self) -> None:
        assert strip_markdown("### Sub Title") == "Sub Title"

    def test_blockquote(self) -> None:
        assert strip_markdown("> Important note") == "Important note"

    def test_nested_blockquote(self) -> None:
        assert strip_markdown(">> Nested quote") == "Nested quote"

    def test_unordered_list_dash(self) -> None:
        text = "- First item\n- Second item"
        expected = "First item\nSecond item"
        assert strip_markdown(text) == expected

    def test_unordered_list_asterisk(self) -> None:
        text = "* First item\n* Second item"
        expected = "First item\nSecond item"
        assert strip_markdown(text) == expected

    def test_ordered_list(self) -> None:
        text = "1. First\n2. Second\n3. Third"
        expected = "First\nSecond\nThird"
        assert strip_markdown(text) == expected

    def test_ordered_list_up_to_three_digits(self) -> None:
        text = "100. First\n101. Second"
        expected = "First\nSecond"
        assert strip_markdown(text) == expected

    def test_numeric_sentence_with_year_preserved(self) -> None:
        text = "2026. We launched globally."
        assert strip_markdown(text) == text

    def test_horizontal_rule_dashes(self) -> None:
        text = "Above\n---\nBelow"
        result = strip_markdown(text)
        assert "---" not in result
        assert "Above" in result
        assert "Below" in result

    def test_multiple_underscore_horizontal_rules_are_removed(self) -> None:
        text = "A\n\n___\n\nB\n\n___\n\nC"
        assert strip_markdown(text) == "A\n\nB\n\nC"

    @pytest.mark.parametrize("rule", ["___", "_____", "****"])
    def test_horizontal_rule_underscores_and_long_asterisks_removed(self, rule: str) -> None:
        # HR lines are stripped before the emphasis passes, which would otherwise
        # eat part of the rule and leave a stray "_" / "**" that TTS would speak.
        result = strip_markdown(f"Above\n{rule}\nBelow")
        assert "_" not in result
        assert "*" not in result
        assert result.split() == ["Above", "Below"]

    def test_fenced_code_block(self) -> None:
        text = "Here is code:\n```python\nprint('hello')\n```"
        result = strip_markdown(text)
        assert "```" not in result
        assert "print('hello')" in result

    def test_fenced_code_block_no_language(self) -> None:
        text = "```\nsome code\n```"
        result = strip_markdown(text)
        assert "```" not in result
        assert "some code" in result

    def test_snake_case_preserved(self) -> None:
        """Underscores inside words (snake_case) should not be stripped."""
        text = "Set my_variable to 5"
        assert strip_markdown(text) == "Set my_variable to 5"

    @pytest.mark.parametrize(
        "text",
        ["foo__bar__baz", "Files test__one.py and test__two.py", "a__b c__d", "a__b\nc__d"],
    )
    def test_intraword_double_underscores_preserved(self, text: str) -> None:
        """Intraword ``__`` runs are literal text, not bold delimiters.

        The bold-underscore pass previously had no word-boundary guards, so any
        two intraword ``__`` runs were deleted (``foo__bar__baz`` -> ``foobarbaz``).
        """
        assert strip_markdown(text) == text

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("Run my__script and __real bold__ ok", "Run my__script and real bold ok"),
            ("(__bold__)", "(bold)"),
            ("__bold__.", "bold."),
            ("__init__", "init"),
            ("call obj.__init__() now", "call obj.init() now"),
            ("a**b**c", "abc"),
        ],
    )
    def test_word_bounded_bold_still_stripped(self, text: str, expected: str) -> None:
        """Bold delimiters at word boundaries (and intraword ``**``) still strip."""
        assert strip_markdown(text) == expected

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("**left**__right__", "leftright"),
            ("__left__**right**", "leftright"),
            ("**__x__**", "x"),
            ("__**x**__", "x"),
            ("**__init__**", "init"),
            ("[__x__](u)", "x u"),
        ],
    )
    def test_bold_underscore_beside_other_markup_still_stripped(
        self, text: str, expected: str
    ) -> None:
        """``__`` touching ``**`` is judged by the ``*`` CommonMark sees there.

        Stripping ``**`` first exposed the word character inside it to the
        intraword guard, so ``**left**__right__`` kept ``__right__`` for TTS.
        """
        assert strip_markdown(text) == expected
        assert strip_markdown(text, trim=False) == expected

    def test_multiple_formatting_combined(self) -> None:
        text = "# Welcome\n\nThis is **bold** and *italic* with a [link](http://x.com)."
        result = strip_markdown(text)
        assert result == "Welcome\n\nThis is bold and italic with a link http://x.com."

    def test_blank_lines_collapsed(self) -> None:
        text = "Line one\n\n\n\nLine two"
        assert strip_markdown(text) == "Line one\n\nLine two"

    def test_trim_false_preserves_boundary_whitespace(self) -> None:
        text = "Then "
        assert strip_markdown(text, trim=False) == "Then "

    def test_typical_llm_response(self) -> None:
        """Simulate a typical LLM markdown response for voice output."""
        text = (
            "## How to Reset Your Password\n\n"
            "Here are the steps:\n\n"
            "1. Go to the **Settings** page\n"
            "2. Click on *Security*\n"
            "3. Select `Reset Password`\n\n"
            "For more info, visit [our help page](https://example.com/help)."
        )
        result = strip_markdown(text)
        assert "##" not in result
        assert "**" not in result
        assert "*Security*" not in result
        assert "`" not in result
        assert "[our help page]" not in result
        assert "Settings" in result
        assert "Security" in result
        assert "Reset Password" in result
        assert "our help page" in result
        assert "https://example.com/help" in result


# ── GFM task-list items ────────────────────────────────────────────


@pytest.mark.xfail(
    strict=True,
    reason="GFM task-list checkboxes are not stripped: the bullet is removed but "
    "`[ ]` / `[x]` is left in the TTS text",
)
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("- [x] Pay rent\n- [ ] Book flight", "Pay rent\nBook flight"),
        ("* [X] Done", "Done"),
        ("+ [ ] Open", "Open"),
        ("1. [ ] Call the bank", "Call the bank"),
        ("Steps:\n  - [x] Nested item", "Steps:\n  Nested item"),
    ],
)
def test_strip_markdown_removes_task_list_checkboxes(text: str, expected: str) -> None:
    """A GFM task-list checkbox is list decoration, like the bullet before it.

    Leaving it in hands TTS ``[x]`` / ``[ ]`` to read aloud ("bracket x
    bracket"), which is the artefact ``strip_markdown`` exists to remove.
    """
    assert strip_markdown(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("- [Docs](https://example.com) here", "Docs https://example.com here"),
        ("- [1] is the first source", "[1] is the first source"),
        ("Reply [x] to confirm", "Reply [x] to confirm"),
    ],
)
def test_strip_markdown_keeps_brackets_that_are_not_task_checkboxes(
    text: str, expected: str
) -> None:
    """Only ``[ ]``/``[x]``/``[X]`` right after a list marker is a checkbox."""
    assert strip_markdown(text) == expected


# ── Backslash-escaped emphasis markers ─────────────────────────────


@pytest.mark.parametrize(
    ("text", "acceptable"),
    [
        (r"\*literal\*", {r"\*literal\*", "*literal*"}),
        (r"price \*5\* ok", {r"price \*5\* ok", "price *5* ok"}),
        (r"\_literal\_", {r"\_literal\_", "_literal_"}),
    ],
)
def test_strip_markdown_does_not_treat_escaped_asterisks_as_emphasis(
    text: str, acceptable: set[str]
) -> None:
    """``\\*x\\*`` is literal text in Markdown, not italic.

    The italic regex used to consume the ``*`` between the backslash and the
    word, so ``\\*literal\\*`` became ``\\literal\\`` and TTS spoke
    "backslash". The result must be either the untouched escape sequence or
    the unescaped literal marker.
    """
    assert strip_markdown(text) in acceptable


@pytest.mark.parametrize("normalize_code_spans", [False, True])
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (r"Type \`ls\` to list.", "Type `ls` to list."),
        (r"\`x\`", "`x`"),
        (r"Use \`a\` and `b`.", "Use `a` and b."),
        (r"a \` b", "a ` b"),
        # CommonMark: the escaped backtick is literal and ``x``` has no
        # closing run of exactly two, so every backtick stays as text.
        (r"\```x```", "```x```"),
        (r"\```code``", "`code"),
    ],
)
def test_strip_markdown_does_not_treat_escaped_backticks_as_code_spans(
    text: str, expected: str, normalize_code_spans: bool
) -> None:
    """``\\`x\\``` is literal text in Markdown, not an inline code span.

    The inline-code regex used to open a span at the escaped backtick and take
    the closing backslash into the code body, so ``\\`ls\\``` became
    ``\\ls\\`` and TTS spoke "backslash" twice. The escaping backslash must be
    dropped and the backtick kept, exactly as ``\\*`` becomes ``*``.
    """
    assert strip_markdown(text, normalize_code_spans=normalize_code_spans) == expected


@pytest.mark.parametrize(
    ("text", "normalize_code_spans", "expected"),
    [
        # An escaped backslash does not escape the backtick after it, and
        # reads as the single backslash it stands for.
        (r"\\`code`", False, r"\code"),
        (r"\\`code`", True, r"\code"),
        # Backslashes inside a code span are literal and do not escape its close.
        (r"`a\`b`", False, r"a\b`"),
        (r"`foo\`bar`", True, "foo backslashbar`"),
        (r"`\*x\*`", False, r"\*x\*"),
        ("```\n\\`\n```", False, r"\`"),
    ],
)
def test_strip_markdown_keeps_code_span_backslashes_literal(
    text: str, normalize_code_spans: bool, expected: str
) -> None:
    """Escape handling applies outside code spans only, never to their contents."""
    assert strip_markdown(text, normalize_code_spans=normalize_code_spans) == expected


def test_strip_markdown_keeps_paragraph_break_inside_multi_paragraph_blockquote() -> None:
    """A bare ``>`` line separates quoted paragraphs and must stay a paragraph break.

    ``_BLOCKQUOTE_RE`` must only consume horizontal whitespace after ``>``; matching
    the newline would swallow the marker-only line together with the next line's
    marker and run the two quoted paragraphs together.
    """
    assert strip_markdown("> Quote one.\n>\n> Quote two.") == "Quote one.\n\nQuote two."


@pytest.mark.xfail(
    strict=True,
    reason="both heading passes (closer at step 2c, opener at step 8) are anchored at line "
    "start and run before the blockquote marker is stripped, so an ATX heading inside a "
    "blockquote keeps its '#' runs in the text sent to TTS",
)
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("> # Title", "Title"),
        ("> ## Note\n> Body text.", "Note\nBody text."),
        ("Intro.\n\n> ### Heads up ###\n> Details.", "Intro.\n\nHeads up\nDetails."),
    ],
)
def test_strip_markdown_strips_heading_inside_blockquote(text: str, expected: str) -> None:
    """A quoted heading (``> # Title``) must lose its ``#`` marker like a bare one.

    Stripping the ``>`` marker exposes the heading at the start of the line, the
    same way it exposes a quoted horizontal rule (``> ---``), which already gets a
    second pass.
    """
    assert strip_markdown(text) == expected


# ── ATX heading closing sequences ──────────────────────────────────


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("# Title #", "Title"),
        ("## Overview ##\n\nBody text.", "Overview\n\nBody text."),
        ("### Steps ###   ", "Steps"),
        ("#  Spaced  ##  ", "Spaced"),
        ("# Title # #", "Title #"),
        ("# **Bold** title #", "Bold title"),
        ("# Title #\r\nBody", "Title\r\nBody"),
        ("Intro.\n\n## Next ##\nMore.", "Intro.\n\nNext\nMore."),
        ("# #", ""),
    ],
)
def test_strip_markdown_removes_atx_heading_closing_sequence(text: str, expected: str) -> None:
    """``# Title #`` is an ATX heading whose trailing ``#`` run is only decoration.

    ``_HEADING_RE`` strips the opening marker but used to leave the closing
    sequence, so TTS spoke a stray "hash"/"pound" after the heading text.
    """
    assert strip_markdown(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("# I love C#", "I love C#"),
        ("# Title#", "Title#"),
        ("# Title #x", "Title #x"),
        ("Issue #5 #", "Issue #5 #"),
        ("Issue #5 #\nNext", "Issue #5 #\nNext"),
        ("## Foo \\#", "Foo #"),
        ("####### Seven #", "####### Seven #"),
        ("# Use `x #` here", "Use x # here"),
        ("# **C #**", "C #"),
        ("# *x #*", "x #"),
        ("# ~~value #~~", "value #"),
        ("# Title **#**", "Title #"),
    ],
)
def test_strip_markdown_keeps_hash_that_is_not_a_heading_closer(text: str, expected: str) -> None:
    """Only a whitespace-preceded ``#`` run ending a heading line is a closer."""
    assert strip_markdown(text) == expected


def test_strip_markdown_streaming_strips_heading_closer_only_at_end_of_line() -> None:
    """A ``trim=False`` window may end mid-line, so the closer needs its newline."""
    assert strip_markdown("## Overview ##\nBody", trim=False) == "Overview\nBody"
    assert strip_markdown("# Title #", trim=False) == "Title #"


def test_strip_markdown_heading_closer_scan_handles_long_lines() -> None:
    """Closer detection stays linear on a long heading line full of ``#`` runs."""
    body = " a #" * 20_000
    assert strip_markdown(f"#{body}") == body.strip().removesuffix(" #")
    assert strip_markdown(f"#{body}x") == f"{body}x".strip()


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("``a``", "a"),
        ("``co`de``", "co`de"),
        ("see ``a`b`` ok", "see a`b ok"),
        ("```a``` and ``b``", "a and b"),
        ("``a`` then `b` then ``c`d``", "a then b then c`d"),
        ("``__init__`` and ``*x*``", "__init__ and *x*"),
    ],
)
def test_strip_markdown_handles_multi_backtick_inline_code_spans(text: str, expected: str) -> None:
    """A CommonMark code span delimited by N backticks must lose its delimiters.

    ``_INLINE_CODE_RE`` only matched single-backtick spans, leaving stray
    backticks in the TTS text. Double-backtick spans are the standard way to
    embed a literal backtick in inline code.
    """
    assert strip_markdown(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # One padding space is stripped from each side so a span can begin or
        # end with a literal backtick.
        ("`` `a` ``", "`a`"),
        ("say `` ` `` now", "say ` now"),
        ("x ` a ` y", "x a y"),
        # Padding on only one side is kept.
        ("x `` a`` y", "x  a y"),
        # An all-space span is not stripped.
        ("x ``  `` y", "x    y"),
    ],
)
def test_strip_markdown_strips_one_padding_space_from_code_spans(text: str, expected: str) -> None:
    assert strip_markdown(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        # A closer must be exactly as long as its opener; otherwise the run is
        # literal text.
        "``a```",
        "```a``",
        "`a`` b",
        "a ` b",
        "a `` b",
    ],
)
def test_strip_markdown_leaves_unmatched_backtick_runs_literal(text: str) -> None:
    assert strip_markdown(text) == text


def test_strip_markdown_unmatched_opener_run_does_not_swallow_later_span() -> None:
    # ``a has no closing double run, so it stays literal; the later single
    # backtick pair is still a code span.
    assert strip_markdown("``a `b` c") == "``a b c"


def test_strip_markdown_normalizes_multi_backtick_code_spans_for_tts() -> None:
    text = "Call ``print()`` or ``a`b``."

    assert (
        strip_markdown(text, normalize_code_spans=True)
        == "Call print open paren close paren or a`b."
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # CommonMark: a code span may wrap across line endings, and each line
        # ending inside it reads as a single space.
        ("`foo\nbar`", "foo bar"),
        ("``a\nb``", "a b"),
        ("`foo\r\nbar`", "foo bar"),
        ("``a\r\nb``", "a b"),
        ("Run `pip\ninstall easycat` now.", "Run pip install easycat now."),
        # The line ending becomes a space before the padding rule runs.
        ("``\nfoo\n``", "foo"),
    ],
)
def test_strip_markdown_inline_code_span_crosses_line_endings(text: str, expected: str) -> None:
    assert strip_markdown(text) == expected
    assert strip_markdown(text, trim=False) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Use `x here.\n\nThen y` there.",
        "Use ``x here.\n\nThen y`` there.",
        "Use `x here.\r\n\r\nThen y` there.",
        # A whitespace-only line is still a blank line.
        "Use `x here.\n  \t\nThen y` there.",
    ],
)
def test_strip_markdown_inline_code_span_does_not_cross_blank_line(text: str) -> None:
    """Backticks in different paragraphs must not pair into one code span.

    A blank line ends the paragraph, so the opener and closer are literal
    text; pairing them would hide the prose between them inside a span.
    """
    assert strip_markdown(text) == text


def test_strip_markdown_wrapped_code_span_normalizes_for_tts() -> None:
    assert (
        strip_markdown("Call `print(\n)` now.", normalize_code_spans=True)
        == "Call print open paren close paren now."
    )


def test_strip_markdown_fenced_code_wins_over_wrapped_inline_span() -> None:
    text = "```py\nx = `a\nb`\n```"

    assert strip_markdown(text) == "x = `a\nb`"


@pytest.mark.parametrize("normalize_code_spans", [False, True])
def test_strip_markdown_fence_run_inside_inline_span_is_span_content(
    normalize_code_spans: bool,
) -> None:
    """A triple-backtick run inside a double-backtick span is code content.

    The fenced pass used to stash ```` ```b``` ```` first; the inline pass then
    wrapped that placeholder in the surrounding span, so the restore pass
    never expanded it and ``a <sentinel>0<sentinel> c`` reached TTS.
    CommonMark reads one span: the triple run cannot close a double-run span.
    """
    text = "``a ```b``` c``"

    assert strip_markdown(text, normalize_code_spans=normalize_code_spans) == "a ```b``` c"
    assert has_markdown(text)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("`x` ```py\ncode\n```", "x code"),
        ("`x` ```py\ncode\n``` and `y`", "x code and y"),
        ("Use `x`\n```py\nprint(1)\n```\nthen `y`.", "Use x\nprint(1)\nthen y."),
        # A stray backtick before a fence line cannot pair across the block.
        ("`a\n```py\ncode\n```\nb`", "`a\ncode\nb`"),
    ],
)
def test_strip_markdown_fenced_block_after_inline_span_stays_a_block(
    text: str, expected: str
) -> None:
    assert strip_markdown(text) == expected


def test_strip_markdown_fence_closer_takes_whole_backtick_run() -> None:
    """A longer closing run is all delimiter, never a stray spoken backtick."""
    assert strip_markdown("````\ncode\n````") == "code"
    assert strip_markdown("```a````") == "a"
    assert strip_markdown("```a```` b `c`") == "a b c"
    # A run that ends its line is all closer, however long.
    assert strip_markdown("```py\nx\n``````\nafter") == "x\nafter"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("```py\nx\n``````js\ny\n```", "xy"),
        ("b cDone. ```z``````z```", "b cDone. zz"),
    ],
)
@pytest.mark.parametrize("normalize_code_spans", [False, True])
def test_strip_markdown_fence_closer_leaves_the_next_fence_opener(
    text: str, expected: str, normalize_code_spans: bool
) -> None:
    """A closer run with text after it on the line keeps a following opener.

    Taking the whole run as the closer swallowed the next block's opening
    backticks, so its info string and code were spoken with the fence after
    them (``xjs y ```...``) and the streaming window stayed open.
    """
    assert strip_markdown(text, normalize_code_spans=normalize_code_spans) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("`a\n````\ncode with `tick\n````", "`a\ncode with `tick"),
        ("`a\n````py\ncode `x`\n````\nb`", "`a\ncode `x`\nb`"),
        ("`a\n  `````\ncode\n`````\nb`", "`a\n  code\nb`"),
        # A double-backtick span cannot cross the fence line either.  The fence
        # it opens has no closer, so the whole text stays literal, as it does
        # with a three-backtick line.
        ("``a\n````\nb``", "``a\n````\nb``"),
        ("``a\n```\nb``", "``a\n```\nb``"),
    ],
)
def test_strip_markdown_stray_tick_never_pairs_across_long_fence_line(
    text: str, expected: str
) -> None:
    """A fence line of four or more backticks ends the paragraph too.

    Only exactly-three-backtick lines stopped an inline span, so a stray tick
    before a ```` ```` ```` fence paired with a tick after the block, read the
    block as one wrapped span and spoke its fence markers.
    """
    assert strip_markdown(text) == expected


def test_strip_markdown_code_scan_stays_fast_on_fence_runs_after_ticks() -> None:
    """Ticks left mid-run by a fence closer would rescan the paragraph each time.

    With a closer that stopped after three backticks, every leftover tick
    searched to the end of the text for a single-tick closer, so this input
    took quadratic time.
    """
    text = "`a ```" * 20_000

    assert strip_markdown(text) == "`a " + "`aa " * 9_999 + "`a"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("``a ```b``` c``", "a ```b``` c"),
        ("`a ```b``` c`", "a ```b``` c"),
        ("``a ```b``` c`` and ```d```", "a ```b``` c and d"),
        ("`x ```y` z```", "x ```y z```"),
        ("```a``` ``b ```c``` d`` `e`", "a b ```c``` d e"),
        ("``a\n```b``` c``", "a ```b``` c"),
        # A code span inside a link destination is restored there too.
        ("[l](https://x/``a ```b``` c``)", "l https://x/a ```b``` c"),
    ],
)
@pytest.mark.parametrize("normalize_code_spans", [False, True])
def test_strip_markdown_nested_backtick_runs_never_leak_placeholders(
    text: str, expected: str, normalize_code_spans: bool
) -> None:
    from easycat.strip_markdown import _SENTINEL_CHARS_RE

    result = strip_markdown(text, normalize_code_spans=normalize_code_spans)

    assert _SENTINEL_CHARS_RE.search(result) is None
    assert not any(0xE000 <= ord(ch) <= 0xF8FF for ch in result)
    # The leak read as a bare stash index ("a 0 c") once the sentinels were
    # dropped downstream.
    assert not any(ch.isdigit() for ch in result)
    assert result == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("[docs](https://example.com/_next_/static)", "docs https://example.com/_next_/static"),
        ("[docs](https://example.com/_foo_)", "docs https://example.com/_foo_"),
        ("[docs](https://example.com/__init__/x)", "docs https://example.com/__init__/x"),
        ("[docs](https://x/*a*/b)", "docs https://x/*a*/b"),
        ("[docs](https://x/**a**/b)", "docs https://x/**a**/b"),
        ("[docs](https://x/~~u~~)", "docs https://x/~~u~~"),
        ("[docs](<https://x/_a_>)", "docs https://x/_a_"),
        ('[docs](https://x/_a_ "a _title_")', "docs https://x/_a_"),
        # An escaped marker in the destination still reads as the bare character.
        ("[docs](https://x/\\_a\\_)", "docs https://x/_a_"),
    ],
)
def test_strip_markdown_link_destination_is_not_treated_as_emphasis(
    text: str, expected: str
) -> None:
    """Link rendering promises ``label URL``; the URL must survive verbatim.

    The URL used to be spliced into the text before the emphasis passes ran,
    so ``/_foo_`` (underscores after a non-word ``/``) was read as italic and
    the spoken URL lost its underscores (gh 1209).
    """
    assert strip_markdown(text) == expected
    assert strip_markdown(text, trim=False) == expected
    assert strip_markdown(text, normalize_code_spans=True) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Only the destination is protected: the label and alt text are prose.
        ("[_foo_](https://x/_a_)", "foo https://x/_a_"),
        ("[**bold** ~~old~~](https://x/_a_)", "bold old https://x/_a_"),
        ("![_alt_](https://x/_a_.png)", "alt"),
        # Emphasis wrapping a whole link still strips around the URL.
        ("*see [docs](https://x/_a_)*", "see docs https://x/_a_"),
        ("**[docs](https://x/_a_)**", "docs https://x/_a_"),
        ("_see [docs](https://x/_a_)_ now", "see docs https://x/_a_ now"),
        # Block-level markers around the link are still stripped.
        ("# See [docs](https://x/_a_) #", "See docs https://x/_a_"),
        (
            "- [docs](https://x/_a_)\n- [more](https://x/*b*/c)",
            "docs https://x/_a_\nmore https://x/*b*/c",
        ),
        ("1. [docs](https://x/_a_)", "docs https://x/_a_"),
        ("> [docs](https://x/__a__)", "docs https://x/__a__"),
        # Code spans and link URLs share one stash and restore in order.
        ("`a_b` [docs](https://x/_a_) `*c*`", "a_b docs https://x/_a_ *c*"),
        ("[`_x_`](https://x/_a_)", "_x_ https://x/_a_"),
    ],
)
def test_strip_markdown_link_destination_protection_keeps_surrounding_markdown(
    text: str, expected: str
) -> None:
    assert strip_markdown(text) == expected


def test_strip_markdown_code_span_inside_link_destination_is_restored() -> None:
    # A code span stashed before link rendering sits inside the URL; it must be
    # expanded, not left as a placeholder, when the URL itself is stashed.
    text = "[docs](https://x/`_a_`/b)"

    assert strip_markdown(text) == "docs https://x/_a_/b"
    assert (
        strip_markdown(text, normalize_code_spans=True)
        == "docs https://x/underscore a underscore/b"
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("[https://x/_a_](https://x/_a_)", "https://x/_a_ https://x/_a_"),
        (
            "[https://x/__init__/*b*](https://x/__init__/*b*)",
            ("https://x/__init__/*b* " * 2).strip(),
        ),
        ("[https://x/_a_](<https://x/_a_>)", "https://x/_a_ https://x/_a_"),
        ("[https://x/\\_a\\_](https://x/\\_a\\_)", "https://x/_a_ https://x/_a_"),
        # Only a label that repeats the destination is protected; any other
        # label, even a URL-shaped one, stays prose.
        ("[https://x/_a_](https://x/_b_)", "https://x/a https://x/_b_"),
        ("[_docs_](https://x/_a_)", "docs https://x/_a_"),
    ],
)
def test_strip_markdown_link_label_repeating_destination_is_kept_verbatim(
    text: str, expected: str
) -> None:
    """LLMs often write ``[url](url)``; the label is then a URL, not prose."""
    assert strip_markdown(text) == expected
    assert strip_markdown(text, trim=False, normalize_code_spans=True) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "[![build](https://img.shields.io/b.svg)](https://ci.example.com/_a_)",
            "build https://ci.example.com/_a_",
        ),
        ("[[docs](https://x/_a_)](https://y/_b_)", "docs https://x/_a_ https://y/_b_"),
        (
            "[see [docs](https://x/__a__) _now_](https://y/*b*)",
            "see docs https://x/__a__ now https://y/*b*",
        ),
        # Nested image alt text is prose even when its image URL has underscores.
        ("[![_alt_](https://i/_x_.png)](https://y/_b_)", "alt https://y/_b_"),
    ],
    ids=["badge", "link-in-link-label", "link-and-emphasis-in-label", "image-alt-is-prose"],
)
def test_strip_markdown_nested_link_destinations_are_kept_verbatim(
    text: str, expected: str
) -> None:
    """URLs of links nested in a label are stashed like the outer destination.

    Label rendering recurses into nested links (gh 1209 follow-up); the inner
    URL must get the same protection or its ``_`` / ``*`` read as emphasis.
    """
    assert strip_markdown(text) == expected
    assert strip_markdown(text, trim=False, normalize_code_spans=True) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("The answer is\n42.\n\nDone", "The answer is\n42.\n\nDone"),
        ("Step\n7.\nThen", "Step\n7.\nThen"),
    ],
    ids=["number-line-before-paragraph", "number-line-before-text"],
)
def test_strip_markdown_keeps_lone_marker_line_content(text: str, expected: str) -> None:
    """A line holding only ``42.`` after a paragraph line is prose, not a list item.

    The ordered-list pass matches ``\\s+`` after the marker, which
    spans the line ending, so the number is dropped from the spoken text and the
    following line (or paragraph break) is glued on.
    """
    assert strip_markdown(text) == expected


def test_strip_markdown_keeps_spaced_double_asterisk_operators() -> None:
    """Whitespace-flanked ``**`` is not emphasis and must survive verbatim.

    ``2 ** 10`` is already preserved, but with two operators the italic regex
    treats the first ``*`` of the first ``**`` (left-flanked by ``**``) as an
    opener and the last ``*`` of the second ``**`` as its closer, rewriting
    the text to ``2 * 3 * 4``.
    """
    assert strip_markdown("2 ** 3 ** 4") == "2 ** 3 ** 4"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (r"The total is 5\.00 dollars", "The total is 5.00 dollars"),
        (r"Great\! See you soon", "Great! See you soon"),
        (r"Call it \(optional\)", "Call it (optional)"),
        (r"Step 1\. Open the app", "Step 1. Open the app"),
        # An escaped marker is literal text, never a heading, list or quote.
        (r"\# not a heading", "# not a heading"),
        (r"\- not a list", "- not a list"),
        (r"\> not a quote", "> not a quote"),
        (r"\[not a link\](x)", "[not a link](x)"),
        # ``\\`` is one literal backslash; the next character is still markdown.
        (r"a \\ b", r"a \ b"),
        (r"\\*x*", r"\x"),
        # Only ASCII punctuation is escapable: paths and ``\n`` keep theirs.
        (r"C:\Users\foo", r"C:\Users\foo"),
        (r"literal \n here", r"literal \n here"),
        # Code keeps its backslashes.
        (r"`5\.00`", r"5\.00"),
        ("```\n5\\.00\n```", r"5\.00"),
    ],
)
def test_strip_markdown_unescapes_punctuation_backslash_escapes(text: str, expected: str) -> None:
    """CommonMark ``\\.``, ``\\!`` and ``\\(`` render as the bare punctuation.

    Left in place, the backslash reaches a TTS provider, which reads
    "five backslash dot zero zero".
    """
    assert strip_markdown(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Here:\n~~~python\nprint(1)\n~~~\nDone", "Here:\nprint(1)\nDone"),
        ("~~~\nx = 1\n~~~", "x = 1"),
        ("~~~\ncode\n~~~", "code"),
        ("~~~python\nx = 1\n~~~", "x = 1"),
        # A longer closing run closes; markdown inside the block is code.
        ("~~~~\n**kept**\n~~~\nstill code\n~~~~~", "**kept**\n~~~\nstill code"),
        ("~~~\n```\ncode\n```\n~~~", "```\ncode\n```"),
        ("  ~~~\ncode\n  ~~~\nafter", "code\nafter"),
        ("Here:\r\n~~~python\r\nprint(1)\r\n~~~\r\nDone", "Here:\r\nprint(1)\r\nDone"),
        # A backtick span does not wrap across a tilde fence line.
        ("a `b\n~~~\ncode\n~~~\nc` d", "a `b\ncode\nc` d"),
    ],
)
def test_strip_markdown_strips_tilde_fenced_code_markers(text: str, expected: str) -> None:
    """``~~~`` is a CommonMark code fence just like three backticks.

    Left verbatim, TTS would speak the fence delimiters and the info string.
    """
    assert has_markdown(text)
    assert strip_markdown(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "~~~\nnever closed",
        "~~struck~~ and ~~again~~",
    ],
)
def test_strip_markdown_tilde_runs_that_are_not_fences(text: str) -> None:
    """Only a closed, line-start ``~~~`` run is a fence."""
    assert strip_markdown(text) == text.replace("~~struck~~", "struck").replace(
        "~~again~~", "again"
    )


@pytest.mark.xfail(
    strict=True,
    reason="the ordered-list pass runs after the ATX opener (and emphasis) is stripped, so a "
    "heading whose text starts with a number like '1. ' loses that number",
)
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("## 1. Getting started", "1. Getting started"),
        ("# 2. Install\n\nRun it.", "2. Install\n\nRun it."),
        ("### 10. Wrap up", "10. Wrap up"),
        ("## **1. Bold**", "1. Bold"),
        # A real list item under a numbered heading still loses its marker.
        ("## 1. Setup\n1. do x", "1. Setup\ndo x"),
    ],
    ids=["h2-numbered", "h1-numbered-with-body", "h3-two-digit", "h2-bold", "heading-then-list"],
)
def test_strip_markdown_keeps_section_number_of_numbered_heading(text: str, expected: str) -> None:
    """``## 1. Getting started`` is a heading whose text is ``1. Getting started``.

    An ATX heading's content is inline text (CommonMark 4.2), never a list
    item, so the section number is part of what TTS should speak.  Stripping
    the ``#`` opener leaves the number at the start of the line, where the
    ordered-list pass then deletes it.
    """
    assert strip_markdown(text) == expected
    assert strip_markdown(text, trim=False, normalize_code_spans=True) == expected


# ── Setext headings ────────────────────────────────────────────────


@pytest.mark.parametrize(
    "text",
    [
        "Summary\n-------\nAll good.",
        "Summary\n---\nAll good.",
    ],
)
def test_strip_markdown_removes_setext_level_two_underline(text: str) -> None:
    """A ``---`` setext underline is removed (it doubles as a thematic break)."""
    assert has_markdown(text)
    stripped = strip_markdown(text)
    assert "-" not in stripped
    assert stripped.startswith("Summary")
    assert stripped.endswith("All good.")


@pytest.mark.xfail(
    strict=True,
    reason="setext level-1 headings are not handled: the `===` underline is left in the "
    "TTS text and has_markdown() does not detect it, unlike the `---` level-2 form",
)
@pytest.mark.parametrize(
    "text",
    [
        "Summary\n=======\nAll good.",
        "Summary\n===\nAll good.",
        "Intro.\n\nSummary\n=======\n\nAll good.",
        "Summary\n   ===   \nAll good.",
    ],
)
def test_strip_markdown_removes_setext_level_one_underline(text: str) -> None:
    """``Title`` over a ``=`` run is a CommonMark level-1 heading.

    Only the heading text should reach TTS; the underline is decoration,
    just like the ``---`` underline of a level-2 setext heading.
    """
    assert has_markdown(text)
    stripped = strip_markdown(text)
    assert "=" not in stripped
    assert "Summary" in stripped
    assert stripped.endswith("All good.")


@pytest.mark.parametrize("text", ["a == b\nc", "x = 1\ny = 2", "Total = 5"])
def test_strip_markdown_keeps_equals_signs_in_prose(text: str) -> None:
    """``=`` inside prose lines is content, not a setext underline."""
    assert strip_markdown(text) == text
