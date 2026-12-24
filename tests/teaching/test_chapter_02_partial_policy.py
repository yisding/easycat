"""Keep Chapter 2's lesson about when to trust a transcript precise and executable."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from tests.teaching import _script_runner as script_runner

ROOT = Path(__file__).resolve().parents[2]
PROBE = ROOT / "docs" / "teaching" / "02-transcribe" / "partial_policy_probe.py"


def test_only_the_end_of_the_turn_yields_one_whole_request() -> None:
    completed = script_runner.run(
        [sys.executable, str(PROBE)],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    result = json.loads(completed.stdout)

    assert result == {
        "caption_on_screen": [
            "1000 ms: [set a timer for fifteen]",
            "2000 ms: [set a timer for fifty minutes]",
            "2500 ms: Set a timer for fifty minutes",
            "3600 ms: Set a timer for fifty minutes [and call it past her]",
            "4200 ms: Set a timer for fifty minutes and call it pasta.",
        ],
        "agent_requests_if_you_act_on_every_partial": [
            "1000 ms: set a timer for fifteen",
            "2000 ms: set a timer for fifty minutes",
            "3600 ms: and call it past her",
        ],
        "agent_requests_if_you_act_on_every_final": [
            "2500 ms: Set a timer for fifty minutes",
            "4200 ms: and call it pasta.",
        ],
        "agent_requests_if_you_act_at_end_of_turn": [
            "4800 ms: Set a timer for fifty minutes and call it pasta.",
        ],
    }
