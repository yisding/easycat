"""Chapter 3's two offline scripts: the timeout sweep and the four replayed failures."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from tests.teaching import _script_runner as script_runner

ROOT = Path(__file__).resolve().parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "03-parrot-naive"


def _run(script: str) -> str:
    return script_runner.run(
        [sys.executable, str(CHAPTER / script)],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def test_timeout_sweep_trades_cut_turns_for_waiting() -> None:
    rows = json.loads(_run("timeout_policy_probe.py"))

    assert rows == [
        {"timeout_ms": 200, "turns_cut_short": "7 of 10", "wait_after_every_turn_ms": 200},
        {"timeout_ms": 500, "turns_cut_short": "5 of 10", "wait_after_every_turn_ms": 500},
        {"timeout_ms": 700, "turns_cut_short": "2 of 10", "wait_after_every_turn_ms": 700},
        {"timeout_ms": 1000, "turns_cut_short": "1 of 10", "wait_after_every_turn_ms": 1000},
        {"timeout_ms": 1500, "turns_cut_short": "0 of 10", "wait_after_every_turn_ms": 1500},
    ]
    # The chapter prints this table, so the two must not drift apart.
    readme = (CHAPTER / "README.md").read_text(encoding="utf-8")
    for row in rows:
        assert json.dumps(row) in readme


def test_replayed_failures_come_from_the_real_parrot_loop() -> None:
    output = _run("parrot_failures_probe.py")
    spoken = [re.findall(r"PARROT → '([^']*)'", case) for case in output.split("\n\n") if case]

    assert spoken == [
        ["the capital of France is", "Paris"],
        [
            "I would like",
            "I would like to order a",
            "I would like to order a large pizza with",
            "I would like to order a large pizza with mushrooms",
        ],
        ["what time is it", "what time is it"],
        ["Paris"],
    ]
