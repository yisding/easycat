"""The numbers in chapter 12's text are the numbers its scripts print."""

from __future__ import annotations

import sys
from pathlib import Path

from tests.teaching import _script_runner as script_runner

ROOT = Path(__file__).resolve().parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "12-evals-and-latency"


def _run(script: str, *args: Path) -> str:
    completed = script_runner.run(
        [sys.executable, str(CHAPTER / script), *map(str, args)],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    assert completed.stderr == ""
    return completed.stdout


def _readme() -> str:
    return (CHAPTER / "README.md").read_text(encoding="utf-8")


def test_evals_reports_the_eight_turns_the_way_the_readme_shows_them() -> None:
    output = _run("evals.py", CHAPTER / "bundles", CHAPTER / "ground_truth.csv")
    readme = _readme()

    waits, rest = output.split("=== Words misheard", 1)
    assert waits.strip() in readme
    interruptions = rest.split("=== Interruptions ===\n", 1)[1].split("\n\n", 1)[0]
    assert interruptions in readme

    assert output.startswith("8 turns, 8 labels")
    assert "mean                               351         708          266    1325" in output
    assert "P50                                351         485          250    1176" in output
    assert "P95                                501        2100          340    2551" in output
    assert "P95 without turn_02_slow_agent: 1661" in output
    for line in (
        "  turn_05_medium              1 of  5   WER  20.0%",
        "      heard  remind me to buy silk",
        "  aggregate                   2 of 44   WER   4.5%",
        "  aggregate, raw text        10 of 44   WER  22.7%",
    ):
        assert line in output
        assert line in readme
    assert "precision = 0.67   recall = 0.67   F1 = 0.67" in output
    assert "1 of 8   turn_07_cut_off" in output


def test_golden_transcripts_have_the_word_error_rates_their_names_promise() -> None:
    golden = CHAPTER / "bundles" / "golden"
    output = _run("evals.py", golden, golden / "ground_truth.csv")

    assert "golden_01_wer_5pct          1 of 20   WER   5.0%" in output
    assert "golden_02_wer_10pct         1 of 10   WER  10.0%" in output
    assert "golden_03_wer_25pct         2 of  8   WER  25.0%" in output
    assert "aggregate                   4 of 38   WER  10.5%" in output
    aligned = [
        "said   the meeting starts at three in the afternoon",
        "heard  --- meeting starts at four  in the afternoon",
        "       D                     S",
    ]
    assert "\n".join("      " + line for line in aligned) in output
    assert "\n".join(aligned) in _readme()


def test_latency_budget_prints_what_the_readme_shows() -> None:
    output = _run("latency_budget.py", CHAPTER / "bundles" / "turn_05_medium.bundle")

    assert output.strip() in _readme()


def test_docs_describe_the_checked_in_set() -> None:
    readme = _readme()
    exercises = (CHAPTER / "EXERCISES.md").read_text(encoding="utf-8")
    generator = (CHAPTER / "generate_bundles.py").read_text(encoding="utf-8")

    assert len(list((CHAPTER / "bundles").glob("*.bundle"))) == 8
    assert "eight recorded turns" in readme
    assert "all eight turns" in exercises
    assert '"""Build eight one-turn bundles' in generator
