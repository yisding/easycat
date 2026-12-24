"""Keep Chapter 11's empty-query evidence explicit and automatable."""

from __future__ import annotations

import sys
from pathlib import Path

from tests.teaching import _script_runner as script_runner

ROOT = Path(__file__).parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "11-journal"
INVESTIGATE = CHAPTER / "investigate.py"
BUNDLE = CHAPTER / "bundles" / "bug_03_ghost_interruption.bundle"


def run_investigate(*args: str) -> script_runner.CompletedProcess[str]:
    return script_runner.run(
        [sys.executable, str(INVESTIGATE), str(BUNDLE), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )


def test_impossible_combination_is_told_apart_from_a_misspelled_value() -> None:
    # Both filters match something, but no single record satisfies both.
    impossible = run_investigate("--sequence", "10", "--stage", "agent")
    assert "matched: 0 of 73 records" in impossible.stdout
    assert "marginal sequence: 1 matches" in impossible.stdout
    assert "marginal stage: 5 matches" in impossible.stdout

    typo = run_investigate("--name", "stt.final")
    assert "marginal name: 0 matches" in typo.stdout
    assert "'stt_final'" in typo.stdout


def test_empty_query_reports_filter_coverage_and_known_values() -> None:
    completed = run_investigate("--turn", "typo")

    assert completed.returncode == 0
    assert "filters: turn='typo'" in completed.stdout
    assert "matched: 0 of 73 records" in completed.stdout
    assert "marginal turn: 0 matches" in completed.stdout
    assert "known turns: ['ch11-bug03-turn-1', 'ch11-bug03-turn-2'" in completed.stdout


def test_require_match_fails_for_automation_without_reclassifying_absence() -> None:
    completed = run_investigate("--turn", "typo", "--require-match")

    assert completed.returncode == 1
    assert "(no records matched)" in completed.stdout


def test_limit_is_positive_and_only_reports_real_truncation() -> None:
    invalid = run_investigate("--limit", "0")
    assert invalid.returncode == 2
    assert "must be a positive integer" in invalid.stderr

    exact = run_investigate("--sequence", "9", "--limit", "1")
    assert exact.returncode == 0
    assert "matched: 1 of 73 records" in exact.stdout
    assert "showing 1 of" not in exact.stdout

    truncated = run_investigate("--limit", "1")
    assert truncated.returncode == 0
    assert "... (showing 1 of 73 matches)" in truncated.stdout
