from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from scripts.regen_teaching_chapters import (
    DIFF_RE,
    EXERCISE_COMPLETION_RE,
    EXERCISE_HINTS_RE,
    EXERCISE_PROTOCOL_RE,
    HINT_DISCLOSURE_RE,
    NAVIGATION_RE,
    OFFLINE_CHECKPOINT_RE,
    PHASE_REVIEW_CRITERION_LABELS,
    PHASE_REVIEWS,
    PRACTICE_HANDOFF_RE,
    PROGRESS_WORKSHEET,
    ROOT,
    SELF_CHECK_PROTOCOL_RE,
    SHIP_PHASE_REVIEW,
    SHIP_PHASE_REVIEW_TITLE,
    SPACED_RETRIEVAL_RE,
    TEACHING,
    Chapter,
    _ensure_exercise_completion,
    _ensure_exercise_hints,
    _ensure_navigation,
    _ensure_offline_checkpoint,
    _ensure_practice_handoff,
    _offline_checkpoint_for,
    _resolve_child_path,
    discover_chapters,
    regen_exercises,
    regen_readme,
    render_diff,
    render_exercise_completion,
    render_exercise_hints,
    render_exercise_navigation,
    render_exercise_protocol,
    render_navigation,
    render_offline_checkpoint,
    render_practice_handoff,
    render_progress_worksheet,
    render_self_check_protocol,
    render_spaced_retrieval,
    self_check_questions,
)
from scripts.regen_teaching_chapters import (
    main as regen_main,
)

SOURCE_PATH_RE = re.compile(
    r"`(?P<path>src/easycat/[A-Za-z0-9_./-]+\.py)"
    r"(?:::(?P<symbol>[A-Za-z_][A-Za-z0-9_]*)(?:\(\))?)?`"
)


def _add_assignment_target_symbols(target: ast.AST, symbols: set[str]) -> None:
    if isinstance(target, ast.Name):
        symbols.add(target.id)
    elif isinstance(target, ast.Tuple | ast.List):
        for item in target.elts:
            _add_assignment_target_symbols(item, symbols)


def _collect_defined_symbols(nodes: list[ast.stmt], symbols: set[str]) -> None:
    for node in nodes:
        if isinstance(node, ast.ClassDef):
            symbols.add(node.name)
            _collect_defined_symbols(node.body, symbols)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            symbols.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                _add_assignment_target_symbols(target, symbols)
        elif isinstance(node, ast.AnnAssign):
            _add_assignment_target_symbols(node.target, symbols)


def _defined_symbols(source_path: Path) -> set[str]:
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=source_path.as_posix())
    symbols: set[str] = set()
    _collect_defined_symbols(tree.body, symbols)
    return symbols


def test_teaching_readmes_match_regenerated_auto_blocks() -> None:
    stale_readmes: list[str] = []

    for chapter in discover_chapters():
        readme = chapter.path / "README.md"
        if not readme.exists():
            continue
        original, updated = regen_readme(chapter)
        if original != updated:
            stale_readmes.append(readme.relative_to(ROOT).as_posix())

    assert not stale_readmes, (
        "Teaching README auto blocks are stale. Run "
        "`uv run python scripts/regen_teaching_chapters.py`: " + ", ".join(stale_readmes)
    )


def test_progress_worksheet_tracks_every_chapter_and_checkpoint() -> None:
    worksheet = PROGRESS_WORKSHEET.read_text(encoding="utf-8")
    normalized_worksheet = re.sub(r"\s+", " ", worksheet)

    assert worksheet == render_progress_worksheet()
    assert worksheet.count("## Chapter ") == 16
    labels = ("Predict", "Check", "Explain", "Practice")
    for label in labels:
        assert worksheet.count(f"- [ ] **{label}:**") == 16
    assert worksheet.count("- [ ]") == 16 * len(labels) + 4 * len(PHASE_REVIEW_CRITERION_LABELS)
    assert "- [x]" not in worksheet.lower()
    for chapter in discover_chapters():
        checkpoint = _offline_checkpoint_for(chapter)
        question_count = len(self_check_questions(chapter))
        assert f"[Narrative](./{chapter.slug}/)" in worksheet
        assert f"[Exercises](./{chapter.slug}/EXERCISES.md)" in worksheet
        assert str(checkpoint["prediction"]) in normalized_worksheet
        assert str(checkpoint["command"]) in worksheet
        assert str(checkpoint["reflection"]) in normalized_worksheet
        # The worksheet asks for a prediction, so it must not print the answer.
        assert str(checkpoint["evidence"]) not in normalized_worksheet
        assert (
            f"all {question_count} [self-check](./{chapter.slug}/EXERCISES.md#self-check) "
            "questions from memory"
        ) in normalized_worksheet
    for final_chapter, review in PHASE_REVIEWS.items():
        chapter_heading = worksheet.index(f"## Chapter {final_chapter} ")
        review_heading = worksheet.index(f"## {review.title}")
        next_heading = worksheet.index(f"## Chapter {final_chapter + 1} ")
        review_section = worksheet[review_heading:next_heading]
        normalized_review = re.sub(r"\s+", " ", review_section)

        assert chapter_heading < review_heading < next_heading
        assert review.prompt in normalized_review
        for label, criterion in review.criteria:
            assert f"- [ ] **{label}:**" in review_section
            assert criterion in normalized_review

    ship_heading = worksheet.index(f"## {SHIP_PHASE_REVIEW.title}")
    normalized_ship_review = re.sub(r"\s+", " ", worksheet[ship_heading:])
    assert SHIP_PHASE_REVIEW.prompt in normalized_ship_review
    for label, criterion in SHIP_PHASE_REVIEW.criteria:
        assert f"- [ ] **{label}:**" in worksheet[ship_heading:]
        assert criterion in normalized_ship_review

    for label in PHASE_REVIEW_CRITERION_LABELS:
        assert worksheet.count(f"- [ ] **{label}:**") == 4


def test_render_navigation_handles_first_middle_and_last_chapters() -> None:
    chapters = discover_chapters()

    assert render_navigation(chapters[0]) == (
        "**Progress: 1 of 16** · [Ladder index](../) · "
        "[Progress worksheet](../PROGRESS.md) · "
        "[Exercises](./EXERCISES.md) · [Chapter 1 — Echo →](../01-echo/)"
    )
    assert render_navigation(chapters[8]) == (
        "**Progress: 9 of 16** · "
        "[← Chapter 7 — Tools, Mid-stream](../07-tools/) · "
        "[Ladder index](../) · [Progress worksheet](../PROGRESS.md) · "
        "[Exercises](./EXERCISES.md) · "
        "[Chapter 9 — Interruption / Barge-in →](../09-interruption/)"
    )
    assert render_navigation(chapters[-1]) == (
        "**Progress: 16 of 16** · "
        "[← Chapter 14 — Bring your own agent](../14-bring-your-own-agent/) · "
        "[Ladder index](../) · [Progress worksheet](../PROGRESS.md) · "
        "[Exercises](./EXERCISES.md)"
    )


def test_missing_navigation_is_inserted_immediately_after_h1() -> None:
    chapter = discover_chapters()[0]

    updated = _ensure_navigation(
        chapter,
        "# Temporary chapter\n\nIntro text.\n",
        render_navigation(chapter),
    )

    assert updated.startswith("# Temporary chapter\n\n<!-- BEGIN auto:navigation -->")
    assert updated.count("<!-- BEGIN auto:navigation -->") == 1
    assert updated.count("<!-- END auto:navigation -->") == 1
    assert updated.index("<!-- END auto:navigation -->") < updated.index("Intro text.")


def test_teaching_readmes_have_one_generated_navigation_block() -> None:
    missing_or_duplicated: list[str] = []

    for chapter in discover_chapters():
        readme = chapter.path / "README.md"
        text = readme.read_text(encoding="utf-8")
        if text.count("<!-- BEGIN auto:navigation -->") != 1:
            missing_or_duplicated.append(chapter.slug)
        if text.count("<!-- END auto:navigation -->") != 1:
            missing_or_duplicated.append(chapter.slug)

    assert not missing_or_duplicated, (
        "Teaching chapter navigation markers are missing or duplicated: "
        + ", ".join(sorted(set(missing_or_duplicated)))
    )


def test_each_chapter_has_one_current_generated_navigation_block() -> None:
    for chapter in discover_chapters():
        readme = (chapter.path / "README.md").read_text(encoding="utf-8")
        matches = list(NAVIGATION_RE.finditer(readme))

        assert len(matches) == 1, chapter.slug
        assert matches[0].group("body").strip() == render_navigation(chapter).strip()
        assert matches[0].start() > readme.index("# ")
        assert matches[0].start() < readme.find("\n## ")


def test_each_chapter_checkpoint_follows_the_idea_it_tests() -> None:
    for chapter in discover_chapters():
        readme = (chapter.path / "README.md").read_text(encoding="utf-8")
        matches = list(OFFLINE_CHECKPOINT_RE.finditer(readme))

        assert len(matches) == 1, chapter.slug
        assert matches[0].group("body") == render_offline_checkpoint(chapter)
        # A prediction prompt only teaches once something has been explained.
        assert matches[0].start() > readme.index("\n## "), chapter.slug
        assert matches[0].end() < readme.index("<!-- BEGIN auto:practice-handoff -->"), (
            chapter.slug
        )


def test_missing_offline_checkpoint_is_inserted_after_the_narrative() -> None:
    chapter = discover_chapters()[0]

    updated = _ensure_offline_checkpoint(
        chapter,
        "# Temporary chapter\n\n## The idea\n\nExplain it.\n\n## Try breaking it\n\nTry.\n",
    )

    assert updated.index("Explain it.") < updated.index("<!-- BEGIN auto:offline-checkpoint -->")
    assert updated.index("<!-- END auto:offline-checkpoint -->") < updated.index(
        "## Try breaking it"
    )


def test_chapters_explain_an_idea_before_listing_code_changes() -> None:
    late: list[str] = []

    for chapter in discover_chapters():
        readme = (chapter.path / "README.md").read_text(encoding="utf-8")
        first_diff = DIFF_RE.search(readme)
        if first_diff is not None and first_diff.start() < readme.index("## Try breaking it"):
            late.append(chapter.slug)

    assert not late, "Full code diffs belong at the end of the chapter: " + ", ".join(late)


def test_later_chapters_offer_a_collapsed_two_chapter_old_warm_up() -> None:
    chapters = discover_chapters()

    for chapter_number, chapter in enumerate(chapters):
        readme = (chapter.path / "README.md").read_text(encoding="utf-8")
        matches = list(SPACED_RETRIEVAL_RE.finditer(readme))
        rendered = render_spaced_retrieval(chapter)

        if chapter_number < 2:
            assert matches == [], chapter.slug
            assert rendered is None
            continue

        assert rendered is not None
        assert len(matches) == 1, chapter.slug
        body = matches[0].group("body").strip()
        earlier = chapters[chapter_number - 2]
        earlier_heading = (earlier.path / "README.md").read_text(encoding="utf-8").splitlines()[0]
        earlier_title = earlier_heading.removeprefix("# ")
        earlier_checkpoint = _offline_checkpoint_for(earlier)

        assert body == rendered.strip()
        assert matches[0].start() > readme.index("<!-- END auto:navigation -->")
        assert matches[0].end() < readme.index("\n## "), chapter.slug
        assert body.startswith('<details markdown="1">')
        assert f"Warm-up from {earlier_title}" in body
        normalized_body = re.sub(r"\s+", " ", body)
        assert str(earlier_checkpoint["prediction"]) in normalized_body
        assert str(earlier_checkpoint["command"]) in body
        assert str(earlier_checkpoint["evidence"]) not in normalized_body


def test_offline_checkpoint_comes_from_the_spine_manifest() -> None:
    for chapter in discover_chapters():
        checkpoint = _offline_checkpoint_for(chapter)
        rendered = render_offline_checkpoint(chapter)
        normalized = re.sub(r"\s+", " ", rendered.replace("\n> ", " "))

        assert "no microphone or API key needed" in rendered
        assert f"> {checkpoint['command']}\n" in rendered
        assert f"**Predict:** {checkpoint['prediction']}" in normalized
        assert f"**Look for:** {checkpoint['evidence']}." in normalized
        assert f"**Then explain:** {checkpoint['reflection']}." in normalized
        assert all(len(line) <= 99 for line in rendered.splitlines()), chapter.slug


def test_each_chapter_has_one_current_generated_practice_handoff() -> None:
    for chapter in discover_chapters():
        readme = (chapter.path / "README.md").read_text(encoding="utf-8")
        matches = list(PRACTICE_HANDOFF_RE.finditer(readme))
        closing_heading = re.search(
            r"^## (?:What's next|The ladder, complete \(really\))$",
            readme,
            re.MULTILINE,
        )

        assert len(matches) == 1, chapter.slug
        assert matches[0].group("body").strip() == render_practice_handoff()
        assert matches[0].start() > readme.index("## Try breaking it")
        assert closing_heading is not None
        assert matches[0].end() < closing_heading.start()


def test_practice_handoff_is_moved_before_the_closing_section() -> None:
    chapter = discover_chapters()[0]
    misplaced = (
        "<!-- BEGIN auto:practice-handoff -->\n"
        f"{render_practice_handoff()}\n"
        "<!-- END auto:practice-handoff -->"
    )
    text = (
        f"# Temporary chapter\n\n{misplaced}\n\n"
        "## Try breaking it\n\nTry this.\n\n"
        "## What's next\n\nContinue.\n"
    )

    updated = _ensure_practice_handoff(chapter, text)

    assert updated.count("<!-- BEGIN auto:practice-handoff -->") == 1
    assert updated.index("## Try breaking it") < updated.index(misplaced)
    assert updated.index(misplaced) < updated.index("## What's next")


def test_render_exercise_navigation_handles_first_middle_and_last_chapters() -> None:
    chapters = discover_chapters()

    assert render_exercise_navigation(chapters[0]) == (
        "[← Back to chapter](./README.md) · "
        "[Ladder index](../) · "
        "[Progress worksheet](../PROGRESS.md) · "
        "[Chapter 1 — Echo →](../01-echo/)"
    )
    assert render_exercise_navigation(chapters[8]) == (
        "[← Back to chapter](./README.md) · "
        "[Ladder index](../) · "
        "[Progress worksheet](../PROGRESS.md) · "
        "[Chapter 9 — Interruption / Barge-in →](../09-interruption/)"
    )
    assert render_exercise_navigation(chapters[-1]) == (
        "[← Back to chapter](./README.md) · [Ladder index](../) · "
        "[Progress worksheet](../PROGRESS.md)"
    )


def test_exercise_and_self_check_guidance_stays_short() -> None:
    protocol = render_exercise_protocol()
    self_check = render_self_check_protocol()

    assert "before you run anything" in protocol
    assert "one at a time" in protocol
    assert "from memory" in self_check
    assert max(len(protocol.splitlines()), len(self_check.splitlines())) <= 3


def test_render_exercise_completion_handles_first_middle_and_last_chapters() -> None:
    chapters = discover_chapters()
    replay = (
        "---\n\nReplay every no-hardware checkpoint up to this chapter:\n\n"
        "```bash\n"
        "uv run python docs/teaching/offline_spine.py --run "
        "--through {number} --jobs 4 --show-evidence\n"
        "```\n\n"
        "- [Review the chapter narrative](./README.md)\n"
        "- [Update the progress worksheet](../PROGRESS.md)\n"
    )

    assert render_exercise_completion(chapters[0]) == (
        replay.format(number=0) + "- [Continue to Chapter 1 — Echo →](../01-echo/)"
    )
    assert render_exercise_completion(chapters[8]) == (
        replay.format(number=8)
        + "- [Continue to Chapter 9 — Interruption / Barge-in →](../09-interruption/)"
    )
    assert render_exercise_completion(chapters[-1]) == (
        replay.format(number=15) + "- [Complete the Ship phase review and finish the ladder]"
        "(../PROGRESS.md#ship-phase-review-and-finish-the-ladder)\n"
        "- [Return to the teaching ladder](../)"
    )


def test_phase_ending_exercises_hand_off_to_their_integration_reviews() -> None:
    chapters = discover_chapters()
    expected = {
        9: ("Build phase review", "build-phase-review"),
        12: ("Operate phase review", "operate-phase-review"),
        14: ("Generalise phase review", "generalise-phase-review"),
        15: (SHIP_PHASE_REVIEW_TITLE, "ship-phase-review-and-finish-the-ladder"),
    }

    for chapter_number, chapter in enumerate(chapters):
        completion = render_exercise_completion(chapter)
        if review := expected.get(chapter_number):
            title, anchor = review
            review_link = f"[Complete the {title}](../PROGRESS.md#{anchor})"
            onward_label = "[Continue to " if chapter_number < 15 else "[Return to "

            assert review_link in completion
            assert completion.index(review_link) < completion.index(onward_label)
        else:
            assert "[Complete the " not in completion


def test_each_exercise_page_has_one_current_generated_navigation_block() -> None:
    for chapter in discover_chapters():
        exercises = (chapter.path / "EXERCISES.md").read_text(encoding="utf-8")
        matches = list(NAVIGATION_RE.finditer(exercises))

        assert len(matches) == 1, chapter.slug
        assert matches[0].group("body").strip() == render_exercise_navigation(chapter)
        assert matches[0].start() > exercises.index("# ")
        assert matches[0].start() < exercises.find("\n## ")


def test_each_chapter_workflow_links_the_progress_worksheet() -> None:
    chapters = discover_chapters()
    phase_endings = {*PHASE_REVIEWS, len(chapters) - 1}
    for chapter_number, chapter in enumerate(chapters):
        readme = (chapter.path / "README.md").read_text(encoding="utf-8")
        exercises = (chapter.path / "EXERCISES.md").read_text(encoding="utf-8")

        assert readme.count("../PROGRESS.md") == 1, chapter.slug
        expected_links = 3 if chapter_number in phase_endings else 2
        assert exercises.count("../PROGRESS.md") == expected_links, chapter.slug
        assert "[Update the progress worksheet](../PROGRESS.md)" in exercises


def test_each_exercise_page_sets_completion_evidence_before_its_first_task() -> None:
    for chapter in discover_chapters():
        exercises = (chapter.path / "EXERCISES.md").read_text(encoding="utf-8")
        matches = list(EXERCISE_PROTOCOL_RE.finditer(exercises))
        navigation = NAVIGATION_RE.search(exercises)
        first_task = re.search(r"^## (?:\d+\.|Bonus\b)", exercises, re.MULTILINE)

        assert len(matches) == 1, chapter.slug
        assert matches[0].group("body").strip() == render_exercise_protocol()
        assert navigation is not None
        assert first_task is not None
        assert navigation.end() < matches[0].start() < first_task.start()


def test_each_exercise_page_ends_with_current_generated_completion() -> None:
    for chapter in discover_chapters():
        exercises = (chapter.path / "EXERCISES.md").read_text(encoding="utf-8")
        matches = list(EXERCISE_COMPLETION_RE.finditer(exercises))

        assert len(matches) == 1, chapter.slug
        assert matches[0].group("body").strip() == render_exercise_completion(chapter)
        assert matches[0].start() > exercises.index("## Self-check")
        assert exercises.rstrip().endswith("<!-- END auto:exercise-completion -->")


def test_each_self_check_starts_with_current_closed_book_retrieval_gate() -> None:
    for chapter in discover_chapters():
        exercises = (chapter.path / "EXERCISES.md").read_text(encoding="utf-8")
        matches = list(SELF_CHECK_PROTOCOL_RE.finditer(exercises))
        heading = re.search(r"^## Self-check$", exercises, re.MULTILINE)

        assert len(matches) == 1, chapter.slug
        assert matches[0].group("body").strip() == render_self_check_protocol()
        assert heading is not None
        assert not exercises[heading.end() : matches[0].start()].strip()
        assert matches[0].end() < exercises.index("<!-- BEGIN auto:exercise-completion -->")


def test_each_self_check_uses_sequential_answerable_questions() -> None:
    for chapter in discover_chapters():
        questions = self_check_questions(chapter)

        assert 3 <= len(questions) <= 6, chapter.slug
        for number, question in enumerate(questions, start=1):
            assert question.startswith(f"{number}. "), chapter.slug
            assert "?" in question, chapter.slug
            assert "You should" not in question, chapter.slug


@pytest.mark.parametrize("question_count", [2, 7])
def test_self_check_question_count_must_stay_between_three_and_six(
    question_count: int,
) -> None:
    chapter = discover_chapters()[0]
    questions = "\n".join(
        f"{number}. What evidence answers question {number}?"
        for number in range(1, question_count + 1)
    )
    exercises = (
        "## Self-check\n\n"
        "<!-- BEGIN auto:self-check-protocol -->\n"
        f"{render_self_check_protocol()}\n"
        "<!-- END auto:self-check-protocol -->\n\n"
        f"{questions}\n\n"
        "<!-- BEGIN auto:exercise-completion -->"
    )

    with pytest.raises(ValueError, match="needs between three and six self-check questions"):
        self_check_questions(chapter, exercises=exercises)


def test_exercise_hint_wrapper_preserves_content_and_is_idempotent() -> None:
    source = (
        "## 1. Try it\n\n"
        "**Task.** Make a prediction.\n\n"
        "**Hints**\n\n"
        "1. First clue.\n"
        "2. Second clue.\n\n"
        "## Self-check\n\n"
        "Recall the result.\n"
    )

    wrapped = _ensure_exercise_hints(source)

    assert render_exercise_hints("1. First clue.\n2. Second clue.") in wrapped
    assert wrapped.count('<details markdown="1">') == 2
    assert "<summary>Hint 1 of 2</summary>" in wrapped
    assert "<summary>Hint 2 of 2</summary>" in wrapped
    assert "open one hint at a time" in wrapped
    assert wrapped.index("<!-- END auto:exercise-hints -->") < wrapped.index("## Self-check")
    assert _ensure_exercise_hints(wrapped) == wrapped


def test_exercise_hint_splitter_preserves_numbered_fence_and_nested_content() -> None:
    source = (
        "1. First clue.\n\n"
        "   1. Nested numbered step.\n\n"
        "```text\n"
        "1. Literal fenced line.\n"
        "```\n\n"
        "~~~text\n"
        "2. Another literal fenced line.\n"
        "~~~\n\n"
        "2. Second clue."
    )

    rendered = render_exercise_hints(source)
    disclosures = list(HINT_DISCLOSURE_RE.finditer(rendered))

    assert len(disclosures) == 2
    assert "   1. Nested numbered step." in disclosures[0].group("body")
    assert "1. Literal fenced line." in disclosures[0].group("body")
    assert "2. Another literal fenced line." in disclosures[0].group("body")
    assert disclosures[1].group("body").strip() == "Second clue."
    assert _ensure_exercise_hints(rendered) == rendered


def test_legacy_hint_wrapper_migrates_without_losing_clues() -> None:
    legacy = (
        "<!-- BEGIN auto:exercise-hints -->\n"
        '<details markdown="1">\n'
        "<summary>Reveal hints after your first attempt</summary>\n\n"
        "**Hints**\n\n"
        "1. First clue.\n"
        "2. Second clue.\n\n"
        "</details>\n"
        "<!-- END auto:exercise-hints -->"
    )

    migrated = _ensure_exercise_hints(legacy)

    assert "First clue." in migrated
    assert "Second clue." in migrated
    assert "Reveal hints after your first attempt" not in migrated
    assert "<summary>Hint 1 of 2</summary>" in migrated
    assert "<summary>Hint 2 of 2</summary>" in migrated
    assert _ensure_exercise_hints(migrated) == migrated


def test_every_exercise_hint_is_revealed_one_at_a_time_between_attempts() -> None:
    for chapter in discover_chapters():
        exercises = (chapter.path / "EXERCISES.md").read_text(encoding="utf-8")
        matches = list(EXERCISE_HINTS_RE.finditer(exercises))

        assert matches, chapter.slug
        assert len(matches) == exercises.count("**Hints**"), chapter.slug
        assert "Reveal hints after your first attempt" not in exercises
        for match in matches:
            body = match.group("body").strip()
            disclosures = list(HINT_DISCLOSURE_RE.finditer(body))
            assert disclosures, chapter.slug
            assert "open one hint at a time" in body
            assert [int(item.group("number")) for item in disclosures] == list(
                range(1, len(disclosures) + 1)
            )
            assert {int(item.group("total")) for item in disclosures} == {len(disclosures)}
            for disclosure in disclosures:
                assert disclosure.group("body").strip()
                assert re.match(r"^\d+\. ", disclosure.group("body").strip()) is None
            outside_disclosures = HINT_DISCLOSURE_RE.sub("", body)
            assert re.search(r"^\d+\. ", outside_disclosures, re.MULTILINE) is None


def test_exercise_completion_is_moved_after_the_self_check() -> None:
    chapter = discover_chapters()[0]
    misplaced = (
        "<!-- BEGIN auto:exercise-completion -->\n"
        f"{render_exercise_completion(chapter)}\n"
        "<!-- END auto:exercise-completion -->"
    )
    text = f"# Exercises\n\n{misplaced}\n\n## Self-check\n\nAnswer from memory.\n"

    updated = _ensure_exercise_completion(chapter, text)

    assert updated.count("<!-- BEGIN auto:exercise-completion -->") == 1
    assert updated.index("## Self-check") < updated.index(misplaced)
    assert updated.rstrip().endswith("<!-- END auto:exercise-completion -->")


def test_teaching_exercises_match_regenerated_auto_blocks() -> None:
    stale_exercises: list[str] = []

    for chapter in discover_chapters():
        exercises = chapter.path / "EXERCISES.md"
        if not exercises.exists():
            continue
        original, updated = regen_exercises(chapter)
        if original != updated:
            stale_exercises.append(exercises.relative_to(ROOT).as_posix())

    assert not stale_exercises, (
        "Teaching exercise auto blocks are stale. Run "
        "`uv run python scripts/regen_teaching_chapters.py`: " + ", ".join(stale_exercises)
    )


def test_check_mode_reports_missing_generated_self_check_gates(monkeypatch, capsys) -> None:
    exercises_path = TEACHING / "00-hello-audio" / "EXERCISES.md"
    original_read_text = Path.read_text
    stale_exercises = original_read_text(exercises_path, encoding="utf-8")
    stale_exercises = SELF_CHECK_PROTOCOL_RE.sub("", stale_exercises)
    stale_exercises = EXERCISE_COMPLETION_RE.sub("", stale_exercises)

    def read_with_stale_exercises(path: Path, *args, **kwargs) -> str:
        if path == exercises_path:
            return stale_exercises
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_with_stale_exercises)

    assert regen_main(["--check"]) == 1
    stderr = capsys.readouterr().err
    assert "would update docs/teaching/00-hello-audio/EXERCISES.md" in stderr


def test_resolve_child_path_rejects_traversal_outside_base() -> None:
    with pytest.raises(ValueError, match="prev_src=.*escapes docs/teaching/00-hello-audio"):
        _resolve_child_path(
            TEACHING / "00-hello-audio",
            "../../../../../etc/hostname",
            "prev_src",
        )


def test_render_diff_rejects_traversed_prev_src_before_reading() -> None:
    chapter = Chapter(TEACHING / "01-echo")

    with pytest.raises(ValueError, match="prev_src=.*escapes docs/teaching/00-hello-audio"):
        render_diff(
            chapter,
            {
                "prev": "00-hello-audio",
                "prev_src": "../../../../../etc/hostname",
                "src": "main.py",
            },
        )


def test_render_diff_still_allows_chapter_local_prev_src() -> None:
    chapter = Chapter(TEACHING / "03-parrot-naive")

    rendered = render_diff(
        chapter,
        {"prev": "02-transcribe", "prev_src": "streaming.py", "src": "main.py"},
    )

    assert "docs/teaching/02-transcribe/streaming.py" in rendered
    assert "docs/teaching/03-parrot-naive/main.py" in rendered


def test_render_diff_can_trim_markdown_blank_context_whitespace() -> None:
    chapter = Chapter(TEACHING / "14-bring-your-own-agent")

    rendered = render_diff(
        chapter,
        {
            "prev": "13-swap-providers-and-transports",
            "src": "main.py",
            "trim_blank_context": "true",
        },
    )

    assert not any(line == " " for line in rendered.splitlines())


def test_teaching_plan_source_path_mentions_resolve() -> None:
    """Keep teaching-plan code-span source pointers from drifting after refactors."""
    docs = sorted((ROOT / "docs" / "teaching").rglob("*.md"))
    missing: list[str] = []
    symbols_by_path: dict[str, set[str]] = {}

    for doc in docs:
        for line_number, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
            for match in SOURCE_PATH_RE.finditer(line):
                path_text = match.group("path")
                symbol = match.group("symbol")
                source_path = ROOT / path_text
                rel = doc.relative_to(ROOT).as_posix()
                if not source_path.exists():
                    missing.append(f"{rel}:{line_number}: `{path_text}`")
                    continue
                if symbol is not None:
                    defined_symbols = symbols_by_path.setdefault(
                        path_text,
                        _defined_symbols(source_path),
                    )
                    if symbol not in defined_symbols:
                        missing.append(f"{rel}:{line_number}: `{path_text}::{symbol}`")

    assert not missing, "Teaching docs reference missing source files or symbols:\n" + "\n".join(
        missing
    )


def test_teaching_materials_use_current_beginner_config_name() -> None:
    """Keep teaching materials aligned with the public EasyConfig surface."""
    docs = sorted((ROOT / "docs" / "teaching").rglob("*.md"))
    stale: list[str] = []

    for doc in docs:
        for line_number, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
            if "EasyCatConfig" in line:
                stale.append(f"{doc.relative_to(ROOT).as_posix()}:{line_number}: {line.strip()}")

    assert not stale, "Teaching materials should say EasyConfig, not EasyCatConfig:\n" + "\n".join(
        stale
    )


def test_teaching_easyconfig_examples_rely_on_openai_env_key() -> None:
    """EasyConfig teaching scripts preflight OPENAI_API_KEY but let config read it."""
    stale: list[str] = []

    for path in sorted((ROOT / "docs" / "teaching").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=path.as_posix())
        for node in ast.walk(tree):
            if not isinstance(node, ast.keyword) or node.arg != "openai_api_key":
                continue
            value = node.value
            if not (
                isinstance(value, ast.Subscript)
                and isinstance(value.value, ast.Attribute)
                and isinstance(value.value.value, ast.Name)
                and value.value.value.id == "os"
                and value.value.attr == "environ"
                and isinstance(value.slice, ast.Constant)
                and value.slice.value == "OPENAI_API_KEY"
            ):
                continue
            stale.append(f"{path.relative_to(ROOT).as_posix()}:{node.lineno}")

    assert not stale, (
        "Teaching EasyConfig examples should let EasyConfig read OPENAI_API_KEY:\n"
        + "\n".join(stale)
    )
