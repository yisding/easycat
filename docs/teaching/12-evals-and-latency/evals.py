"""Chapter 12: how long callers waited, what was misheard, who interrupted whom.

    uv run python docs/teaching/12-evals-and-latency/evals.py \\
        docs/teaching/12-evals-and-latency/bundles/ \\
        docs/teaching/12-evals-and-latency/ground_truth.csv

Inputs:
- A directory of ``*.bundle`` files with one turn in each.
- A CSV with one row per bundle, filled in by someone who listened to the call:
    reference_transcript  the words the user really said
    had_real_barge_in     1 if the user tried to interrupt the bot
    user_had_finished     0 if the bot replied while the user was only pausing (optional)

Outputs (stdout):
- The wait per turn, in three parts, with the mean, P50 and P95.
- Word error rate, with the misheard words lined up, before and after normalising.
- Precision, recall and F1 for interruptions, and how many turns were cut off.

It refuses to print anything when a bundle has no label, or a turn has no first sound.
Leaving such a turn out would make the bot look better than it is.
"""

from __future__ import annotations

import argparse
import csv
import statistics
import string
import sys
from pathlib import Path

from latency_budget import split_the_wait

from easycat.bundles.percentiles import LatencyPercentileStats
from easycat.testing.turns import load_bundle

REQUIRED_COLUMNS = {"bundle", "reference_transcript", "had_real_barge_in"}
NAME = 26  # width of the first column
PUNCTUATION = str.maketrans("", "", string.punctuation.replace("'", ""))


def normalise(text: str) -> str:
    """Drop what nobody can hear: capital letters and punctuation."""
    return text.lower().translate(PUNCTUATION)


def align(said: str, heard: str) -> list[tuple[str, str, str]]:
    """Line two texts up word by word with as few corrections as possible.

    Returns ``(mark, said_word, heard_word)`` rows. The mark is ``""`` for a match, or
    ``S`` (substituted), ``D`` (deleted, the STT missed it) or ``I`` (inserted, the STT
    made it up).
    """
    ref, hyp = said.split(), heard.split()
    # cost[i][j]: corrections needed between the first i said and first j heard words.
    cost = [[i + j for j in range(len(hyp) + 1)] for i in range(len(ref) + 1)]
    for i, ref_word in enumerate(ref, start=1):
        for j, hyp_word in enumerate(hyp, start=1):
            same_or_swap = cost[i - 1][j - 1] + (ref_word != hyp_word)
            cost[i][j] = min(same_or_swap, cost[i - 1][j] + 1, cost[i][j - 1] + 1)

    # Walk back from the end along the cheapest path.
    rows = []
    i, j = len(ref), len(hyp)
    while i or j:
        differs = i and j and ref[i - 1] != hyp[j - 1]
        if i and j and cost[i][j] == cost[i - 1][j - 1] + differs:
            rows.append(("S" if differs else "", ref[i - 1], hyp[j - 1]))
            i, j = i - 1, j - 1
        elif i and cost[i][j] == cost[i - 1][j] + 1:
            rows.append(("D", ref[i - 1], ""))
            i -= 1
        else:
            rows.append(("I", "", hyp[j - 1]))
            j -= 1
    return rows[::-1]


def _wer_words(ref: str, hyp: str) -> tuple[int, int]:
    """Return (corrections, words in the reference)."""
    return sum(1 for mark, _, _ in align(ref, hyp) if mark), len(ref.split())


def _show_alignment(rows: list[tuple[str, str, str]]) -> None:
    widths = [max(len(said), len(heard), 1) for _, said, heard in rows]
    for label, column in (("said", 1), ("heard", 2), ("", 0)):
        cells = (
            (row[column] or ("-" * width if column else "")).ljust(width)
            for row, width in zip(rows, widths, strict=True)
        )
        print(f"      {label:5}  {' '.join(cells)}".rstrip())


def _stats_from_records(records, *, bundle_name: str) -> dict:
    """Measure one turn. ``records`` must hold exactly one user utterance."""
    records = list(records)
    heard = [r["data"]["text"] for r in records if r["name"] == "stt_final"]
    if len(heard) != 1:
        raise ValueError(
            f"{bundle_name}: expected exactly one stt_final, found {len(heard)}; "
            "cut one turn out of a longer call with `easycat journal promote`"
        )
    try:
        parts = split_the_wait(records)
    except ValueError as exc:
        raise ValueError(
            f"{bundle_name}: {exc}; a turn without an answer must not vanish from the results"
        ) from None
    return {
        "heard": heard[0],
        "parts_ms": tuple(parts.values()),
        "wait_ms": sum(parts.values()),
        "bot_was_interrupted": any(r["name"] == "interruption" for r in records),
    }


def _bundle_stats(path: Path) -> dict:
    return _stats_from_records(load_bundle(path).records(), bundle_name=path.name)


def _load_ground_truth(path: Path) -> dict[str, dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        missing_columns = REQUIRED_COLUMNS - set(reader.fieldnames or ())
        if missing_columns:
            raise ValueError(f"ground truth is missing columns: {sorted(missing_columns)}")

        rows: dict[str, dict[str, str]] = {}
        for line_number, row in enumerate(reader, start=2):
            name = (row.get("bundle") or "").strip()
            if not name:
                raise ValueError(f"ground truth line {line_number}: bundle is empty")
            if name in rows:
                raise ValueError(f"ground truth line {line_number}: duplicate bundle {name!r}")
            row.setdefault("user_had_finished", "1")
            for column in ("had_real_barge_in", "user_had_finished"):
                row[column] = (row[column] or "").strip()
                if row[column] not in {"0", "1"}:
                    raise ValueError(f"ground truth line {line_number}: {column} must be 0 or 1")
            if not (row.get("reference_transcript") or "").strip():
                raise ValueError(f"ground truth line {line_number}: reference_transcript is empty")
            rows[name] = row
    return rows


def _validate_coverage(bundles: list[Path], rows: dict[str, dict[str, str]]) -> None:
    bundle_names = {path.name for path in bundles}
    missing_labels = sorted(bundle_names - set(rows))
    stale_labels = sorted(set(rows) - bundle_names)
    details = []
    if missing_labels:
        details.append(f"missing labels for {missing_labels}")
    if stale_labels:
        details.append(f"labels without bundles {stale_labels}")
    if details:
        raise ValueError("coverage mismatch: " + "; ".join(details))


def _percentile(values: list[float], name: str) -> float:
    value = getattr(LatencyPercentileStats.from_values(values), name)
    assert value is not None
    return value


def _show_waits(stats: dict[str, dict]) -> None:
    print("=== How long the caller waited (ms) ===")
    print(f"  {'':{NAME}} {'end of turn':>11} {'first word':>11} {'first sound':>12} {'total':>7}")

    def row(label: str, parts: tuple[float, ...], total: float) -> None:
        wait, word, sound = parts
        print(f"  {label:{NAME}} {wait:>11.0f} {word:>11.0f} {sound:>12.0f} {total:>7.0f}")

    for name, s in stats.items():
        row(name, s["parts_ms"], s["wait_ms"])
    columns = list(zip(*(s["parts_ms"] for s in stats.values()), strict=True))
    waits = [s["wait_ms"] for s in stats.values()]
    print()
    row("mean", tuple(statistics.fmean(c) for c in columns), statistics.fmean(waits))
    for name in ("p50", "p95"):
        row(name.upper(), tuple(_percentile(c, name) for c in columns), _percentile(waits, name))
    if len(waits) > 1:
        slowest = max(stats, key=lambda name: stats[name]["wait_ms"])
        others = [s["wait_ms"] for name, s in stats.items() if name != slowest]
        print(f"  P95 without {slowest}: {_percentile(others, 'p95'):.0f}")


def _show_word_errors(stats: dict[str, dict], labels: dict[str, dict[str, str]]) -> None:
    print("\n=== Words misheard (after normalising) ===")
    raw_errors = errors = words = 0
    for name, s in stats.items():
        said = labels[name]["reference_transcript"]
        raw_errors += _wer_words(said, s["heard"])[0]
        aligned = align(normalise(said), normalise(s["heard"]))
        wrong, count = _wer_words(normalise(said), normalise(s["heard"]))
        errors += wrong
        words += count
        print(f"  {name:{NAME}} {wrong:>2} of {count:>2}   WER {wrong / count:>6.1%}")
        if wrong:
            _show_alignment(aligned)
    for label, count in (("aggregate", errors), ("aggregate, raw text", raw_errors)):
        print(f"  {label:{NAME}} {count:>2} of {words:>2}   WER {count / words:>6.1%}")


def _show_turn_taking(stats: dict[str, dict], labels: dict[str, dict[str, str]]) -> None:
    print("\n=== Interruptions ===")
    cells: dict[tuple[bool, bool], list[str]] = {}
    for name, s in stats.items():
        real = labels[name]["had_real_barge_in"] == "1"
        cells.setdefault((s["bot_was_interrupted"], real), []).append(name)
    for stopped, real, label in (
        (True, True, "TP  the bot stopped, and the user wanted it to"),
        (True, False, "FP  the bot stopped, and nobody had asked"),
        (False, True, "FN  the user tried, and the bot went on"),
        (False, False, "TN  neither"),
    ):
        names = cells.get((stopped, real), [])
        listed = "" if not (stopped or real) else "  ".join(names)
        print(f"  {label:48} {len(names):>2}  {listed}".rstrip())
    tp, fp, fn = (len(cells.get(key, [])) for key in ((True, True), (True, False), (False, True)))

    def ratio(top: int, bottom: int) -> str:
        return f"{top / bottom:.2f}" if bottom else "n/a"

    print(
        f"  precision = {ratio(tp, tp + fp)}   recall = {ratio(tp, tp + fn)}   "
        f"F1 = {ratio(2 * tp, 2 * tp + fp + fn)}"
    )

    print("\n=== Replies that came too early ===")
    early = [name for name in stats if labels[name]["user_had_finished"] == "0"]
    print(f"  {len(early)} of {len(stats)}   {'  '.join(early)}".rstrip())


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("bundles_dir", type=Path)
    ap.add_argument("ground_truth_csv", type=Path)
    args = ap.parse_args()

    if not args.bundles_dir.is_dir():
        sys.exit(f"{args.bundles_dir} is not a directory.")
    if not args.ground_truth_csv.exists():
        sys.exit(f"{args.ground_truth_csv} does not exist.")
    bundles = sorted(args.bundles_dir.glob("*.bundle"))
    if not bundles:
        sys.exit("No bundles found.")
    try:
        rows = _load_ground_truth(args.ground_truth_csv)
        _validate_coverage(bundles, rows)
        stats = {path.stem: _bundle_stats(path) for path in bundles}
    except ValueError as exc:
        sys.exit(f"Invalid eval set: {exc}")

    labels = {Path(name).stem: row for name, row in rows.items()}
    print(f"{len(bundles)} turns, {len(labels)} labels\n")
    _show_waits(stats)
    _show_word_errors(stats, labels)
    _show_turn_taking(stats, labels)


if __name__ == "__main__":
    main()
