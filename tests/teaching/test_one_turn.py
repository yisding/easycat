"""Keep the primer page and its one-turn demonstration telling the same story."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TEACHING = ROOT / "docs" / "teaching"
SCRIPT = TEACHING / "one_turn.py"
PRIMER = TEACHING / "how-voice-agents-work.md"


def _run_one_turn() -> str:
    environment = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")}
    completed = subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout


def test_one_turn_shows_a_turn_and_an_interruption_in_order() -> None:
    """The script asserts its own details; here we pin the order a reader is shown."""
    output = _run_one_turn()
    first, _, rest = output.partition("Give me the whole week.")

    def in_order(text: str, *names: str) -> None:
        positions = [text.find(name) for name in names]
        assert -1 not in positions, dict(zip(names, positions, strict=True))
        assert positions == sorted(positions), dict(zip(names, positions, strict=True))

    in_order(
        first,
        "user starts talking",
        "TurnStarted",
        "user goes quiet",
        "STTFinal",
        "TurnEnded",
        "AgentDelta",
        "TTSAudio",
        "AudioOut",
        "AgentFinal",
        "BotStoppedSpeaking",
    )
    interrupted = rest.partition("Just tomorrow, please.")[2]
    # EasyCat starts the new turn while it cleans up the old one, so these two race.
    for event in ("TurnStarted", "Interruption"):
        in_order(interrupted, "VADStartSpeaking", "speaker cleared", event)
    # The whole answer existed as sound by then: only playback was left to interrupt.
    assert "140 frames made" in interrupted

    remembered = output.partition("What the agent remembers")[2]
    assert re.search(r"bot\s+Monday will be sunny and warm\. Tuesday.*\.\.\.", remembered)
    assert "picnic" not in remembered

    # Every line the primer quotes from the timeline is one the script prints.
    printed = {line[16:49].strip() for line in output.splitlines()}
    printed.add("next for TTS")  # the primer's short form of a journal line
    quoted = re.findall(r"^ +\d+  (\S+(?: \S+)*)(?:  |$)", PRIMER.read_text("utf-8"), re.MULTILINE)
    assert len(quoted) > 20
    assert set(quoted) <= printed


def test_primer_quotes_names_the_script_really_prints() -> None:
    primer = PRIMER.read_text(encoding="utf-8")
    source = SCRIPT.read_text(encoding="utf-8")

    assert "uv run python docs/teaching/one_turn.py" in primer
    assert "uv run python docs/teaching/one_turn.py" in source
    for sentence in (
        "What's the weather like?",
        "It is sunny today, ",
        "Monday will be sunny and warm. ",
        "Just tomorrow, please.",
    ):
        assert sentence.strip() in primer
        assert sentence.strip() in source


def test_primer_module_map_points_at_files_that_exist() -> None:
    primer = PRIMER.read_text(encoding="utf-8")
    section = primer.split("## Where EasyCat fits", 1)[1].split("\n## ", 1)[0]
    modules = re.findall(r"\| `([\w/]+\.py)` \|", section)

    assert len(modules) >= 5
    missing = [name for name in modules if not (ROOT / "src" / "easycat" / name).is_file()]
    assert not missing
