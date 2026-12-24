"""Chapter 13's central claim: some provider swaps never reach the caller."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from tests.teaching import _script_runner as script_runner

ROOT = Path(__file__).resolve().parents[2]
PROBE = ROOT / "docs" / "teaching" / "13-swap-providers-and-transports" / "critical_path_probe.py"


def test_critical_path_probe_follows_the_rule_on_a_real_session() -> None:
    completed = script_runner.run(
        [sys.executable, str(PROBE)],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    swaps = json.loads(completed.stdout)["swaps"]

    assert completed.stderr == ""
    assert {name: row["rule_predicts"] for name, row in swaps.items()} == {
        "baseline": 1050,
        "faster STT": 1050,
        "slower STT": 1450,
        "STT that writes punctuation": 850,
        "faster agent": 780,
    }
    # Lower bounds only: a loaded test machine can make every wait longer, never shorter.
    for row in swaps.values():
        assert row["first_audio"] >= row["rule_predicts"] - 10
        assert row["stt_final"] <= row["first_token"] <= row["first_audio"]
    assert swaps["faster STT"]["turn_ended"] >= 490
    assert swaps["slower STT"]["stt_final"] > swaps["slower STT"]["turn_ended"]
