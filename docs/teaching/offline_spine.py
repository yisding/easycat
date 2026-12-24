"""List or run one credential-free checkpoint from every teaching chapter.

List the spine from the repository root::

    uv run python docs/teaching/offline_spine.py
    uv run python docs/teaching/offline_spine.py --json

Run every checkpoint (captured output stays quiet unless one fails)::

    uv run python docs/teaching/offline_spine.py --run --jobs 4
    uv run python docs/teaching/offline_spine.py --run --jobs 4 --json

Replay only the cumulative spine through a completed chapter::

    uv run python docs/teaching/offline_spine.py --run --through 5 --jobs 4 --show-evidence

Any chapter's prerequisite install already covers the spine; from a fresh
checkout, ``uv sync --group dev`` is the minimum. Each listed ``Setup`` line is a
sufficient install, not a required resync: ``uv sync`` removes extras you leave
out, so skip it or append your chapter's extras rather than narrowing an install.

The runner removes every ``*_API_KEY`` variable from child environments and
disables bytecode-cache writes. The selected scripts are designed not to open
audio devices, make provider requests, or leave files in the checkout; run an
individual printed command when you want its full evidence. A checkpoint passes
only when it exits zero, emits one JSON document on stdout, and keeps stderr
empty; intentional failure scenarios belong inside that JSON evidence.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True, slots=True)
class Checkpoint:
    chapter: int
    folder: str
    script: str
    concept: str
    prediction: str
    evidence: str
    reflection: str

    @property
    def path(self) -> Path:
        return Path("docs") / "teaching" / self.folder / self.script

    @property
    def command(self) -> str:
        return f"uv run python {self.path.as_posix()}"

    @property
    def setup_command(self) -> str:
        extra = "local" if self.chapter <= 1 else "quickstart"
        return f"uv sync --extra {extra} --group dev"

    def as_row(self) -> dict[str, object]:
        return {
            **asdict(self),
            "setup_command": self.setup_command,
            "command": self.command,
        }


CHECKPOINTS = (
    Checkpoint(
        0,
        "00-hello-audio",
        "pcm_lab.py",
        "bytes, loudness, and sample rate",
        "You halve the rate of a 6,000 Hz tone, from 16,000 to 8,000 samples a second, by "
        "throwing away every second sample. What do you hear? And how long does one second of "
        "24,000 Hz audio last if you play it as 16,000 Hz?",
        "the tone comes back at 2,000 Hz and just as loud unless it is filtered first; the "
        "mislabelled second lasts 1.5 s",
        "Say why the filter has to come before the skipping, and why no program can tell from the "
        "bytes alone that the rate is wrong",
    ),
    Checkpoint(
        1,
        "01-echo",
        "buffer_probe.py",
        "jitter buffer trade-off",
        "Chunks are 20 ms long, and now and then one arrives up to 48 ms late. How many should "
        "the speaker collect before it starts, so that you never hear a gap? What does that cost?",
        "starting at once gives two gaps and waiting for three chunks gives none, yet both end up "
        "50 ms behind",
        "Say why the run that started at once ends up just as late, and why you would rather wait "
        "before the first word",
    ),
    Checkpoint(
        2,
        "02-transcribe",
        "partial_policy_probe.py",
        "partial, final, end of turn",
        'A caller says "Set a timer for fifty minutes", takes a breath, and adds "and call it '
        'pasta". What is the agent asked to do if you act on every partial? On every final?',
        "acting on partials starts a fifteen-minute timer, acting on finals sends two half "
        "requests, and only the end of the turn gives one whole request",
        "Name one thing you can safely do with a partial, and one that has to wait until the "
        "caller has finished",
    ),
    Checkpoint(
        3,
        "03-parrot-naive",
        "timeout_policy_probe.py",
        "silence-timeout tradeoff",
        "A bot replies when it has heard nothing new for 500 ms. Ten people each take one "
        "ordinary turn. How many get cut off? How long would the bot have to wait before nobody "
        "is, and who pays for that?",
        "500 ms cuts off 5 of 10; 1,500 ms cuts off nobody and makes every single turn wait 1.5 s",
        "Say which of the two mistakes you would rather make on a support line, and why no number "
        "avoids both",
    ),
    Checkpoint(
        4,
        "04-vad-preroll",
        "preroll_probe.py",
        "VAD pre-roll frame order",
        'Someone says "hello". The VAD wants 250 ms of speech before it is sure, and only then '
        "does sound go to STT. Which part of the word gets through? How much of the past must you "
        "keep to save all of it: 250 ms, 300 ms, or more?",
        "without pre-roll only `llloooo` is left, 300 ms still loses the start of the `h`, and "
        "460 ms saves the whole word",
        "Say why the VAD was sure later than 250 ms after the word began, and what that means for "
        "the size of the pre-roll",
    ),
    Checkpoint(
        5,
        "05-blocking-agent",
        "gap_decomposition_probe.py",
        "blocking first-audio gap",
        "End silence and STT take 650 ms. The model starts writing after 400 ms and then writes "
        "50 tokens a second. The voice needs 250 ms to start. If the bot waits for the whole "
        "reply, how long is the silence for a 5-token reply, and for a 150-token one?",
        "1.4 s for 5 tokens and 4.3 s for 150, and only the LLM step grows",
        "Say which part of the LLM step the user has to wait for in any design, and which part "
        "only this bot makes them wait for",
    ),
    Checkpoint(
        6,
        "06-streaming-agent",
        "overlap_probe.py",
        "speaking a reply while it is being written",
        "Four replies are spoken whole and then sentence by sentence: one short sentence, five "
        "sentences, `Sure!` plus a long sentence, and one long sentence. Which of them start "
        "sooner by sentence, and which one has a hole in the middle?",
        "five sentences start 760 ms sooner and `Sure!` starts 480 ms sooner with a 147 ms hole; "
        "the two single sentences gain nothing",
        "Say what has to be true of a reply before streaming can help it, and what the voice was "
        "doing during the hole",
    ),
    Checkpoint(
        7,
        "07-tools",
        "tool_timeline_probe.py",
        "dead air around a tool call",
        "A tool takes 50, 500, 1,500 or 4,000 ms, and the bot says `Let me check.` if it has "
        "waited 300 ms. In which cases does the answer itself come sooner? When is the user "
        "still left in silence for seconds?",
        "the answer never comes sooner, and at 500 ms it comes 87 ms later; the 4,000 ms tool "
        "leaves 3,413 ms of silence after the filler",
        "The 50 ms tool still leaves 1,420 ms of silence. Say where that time goes",
    ),
    Checkpoint(
        8,
        "08-smart-turn",
        "endpoint_wait_probe.py",
        "the two endpointing mistakes",
        "Twelve pauses are judged by silence alone (200, 500 and 800 ms) and by smart-turn. "
        "Which silence length avoids both cutting people off and making them wait? How long "
        "does smart-turn take when it says done, and when it says not done?",
        "no silence length avoids both mistakes; smart-turn takes 240 ms after `done` and "
        "1,040 ms after `not done`",
        "Smart-turn's slow case is slower than plain 800 ms silence. Say why it is still quicker "
        "on average, and when it would not be",
    ),
    Checkpoint(
        9,
        "09-interruption",
        "heard_probe.py",
        "written, sent and heard",
        "A model writes a recipe of six sentences. The voice makes sound five times faster than "
        "it plays, and the program holds back while two seconds are waiting. You interrupt after "
        "four seconds of sound. How much was written, how much was sent, and how much did you "
        "hear?",
        "all six sentences were written and six seconds of sound were sent, but the speaker "
        "stopped inside the first sentence, and the estimate names the same last word",
        "Say what goes wrong in the next turn if the history keeps the written text, and what "
        "still goes wrong if it keeps the sent text",
    ),
    Checkpoint(
        10,
        "10-cleaning-signal",
        "echo_canceller_probe.py",
        "the echo canceller and its reference",
        "An echo canceller is told what the speaker plays, and has to find out by itself that the "
        "sound comes back 30 ms later. How long does it need? What if it is told 20 ms too "
        "early, or half a second too early?",
        "after the first second about 17 dB or more of the echo is gone; 20 ms early still works, "
        "and the canceller learns 50 ms instead of 30; half a second early removes almost nothing",
        "Say why 20 ms does no harm and half a second does, although the canceller is not told "
        "about either",
    ),
    Checkpoint(
        11,
        "11-journal",
        "real_turn.py",
        "reading one turn from its journal",
        "The transcript is ready about 200 ms after the user goes quiet, and the agent is asked "
        "about 300 ms later. What is EasyCat doing in between, and which record says so?",
        "`stt_final` near 200 ms, then `turn_state_changed` from user_paused to processing near "
        "500 ms, with `silence_timeout` as its reason",
        "Name the largest part of the time before the first `tts_audio`, and what would go wrong "
        "more often if you shortened it",
    ),
    Checkpoint(
        12,
        "12-evals-and-latency",
        "where_is_the_wait.py",
        "what the caller waits for and a dashboard does not count",
        "You can take 200 ms off the agent, or 200 ms off the wait at the end of the turn. What "
        "does each do to the dashboard's number, and what does it do for the caller?",
        "the caller gets 200 ms either way (1,201 to 1,001), and the dashboard shows only the "
        "agent's 200 (700 to 500)",
        "Say which of the two changes can make the bot worse in another way, and what you would "
        "count to notice it",
    ),
    Checkpoint(
        13,
        "13-swap-providers-and-transports",
        "critical_path_probe.py",
        "which provider swaps the caller can hear",
        "A bot waits 500 ms to be sure the caller has finished. Its STT delivers the final text "
        "after 300 ms. If you buy an STT that needs only 30 ms, how much sooner does the bot "
        "answer?",
        "`faster STT` starts speaking at the same time as `baseline`, while `faster agent` and "
        "`STT that writes punctuation` start earlier",
        "Say which two waits run side by side, and which waits always add up",
    ),
    Checkpoint(
        14,
        "14-bring-your-own-agent",
        "barge_in_probe.py",
        "generated text versus heard text",
        "The caller interrupts half a second into a seven-sentence forecast. What does each "
        "agent believe it has told the caller?",
        "all four callers heard `Monday is`, but only the two agents with `apply_interruption` "
        "remember exactly that",
        "Describe what the caller would notice on the next question if the history were left "
        "as it is",
    ),
    Checkpoint(
        15,
        "15-operate-in-production",
        "neighbour_stall_probe.py",
        "one blocked event loop, many callers",
        "Caller B's agent waits 1.2 seconds for a database. Under which of the three ways of "
        "writing that wait does caller A's call freeze too?",
        "only `blocking call` leaves caller A without service for more than 1,200 ms, and caller "
        "A's own journal shows the loop lag",
        "Explain why caller A suffers although nothing in caller A's code is slow",
    ),
)


def catalog(
    checkpoints: tuple[Checkpoint, ...] = CHECKPOINTS,
) -> list[dict[str, object]]:
    return [checkpoint.as_row() for checkpoint in checkpoints]


def _select_checkpoints(through: int | None) -> tuple[Checkpoint, ...]:
    if through is None:
        return CHECKPOINTS
    return tuple(checkpoint for checkpoint in CHECKPOINTS if checkpoint.chapter <= through)


def _credential_free_environment() -> dict[str, str]:
    environment = {key: value for key, value in os.environ.items() if not key.endswith("_API_KEY")}
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    return environment


def _run_checkpoint(checkpoint: Checkpoint, *, timeout_s: float) -> dict[str, object]:
    path = REPO_ROOT / checkpoint.path
    try:
        completed = subprocess.run(
            [sys.executable, str(path)],
            cwd=REPO_ROOT,
            env=_credential_free_environment(),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            **checkpoint.as_row(),
            "status": "timeout",
            "returncode": None,
            "detail": f"exceeded {timeout_s:g}s",
            "observed": None,
        }

    detail = ""
    observed: object | None = None
    if completed.returncode:
        lines = [line for line in completed.stderr.splitlines() if line.strip()]
        detail = lines[-1] if lines else "checkpoint exited without stderr"
    elif completed.stderr != "":
        stderr_lines = [line for line in completed.stderr.splitlines() if line.strip()]
        unexpected_output = stderr_lines[-1] if stderr_lines else repr(completed.stderr)
        detail = f"unexpected stderr: {unexpected_output}"
    else:
        try:
            observed = json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            detail = f"stdout is not one JSON document: {exc.msg}"
    return {
        **checkpoint.as_row(),
        "status": "pass" if not detail else "fail",
        "returncode": completed.returncode,
        "detail": detail,
        "observed": observed,
    }


def run_all(
    *,
    jobs: int,
    timeout_s: float,
    checkpoints: tuple[Checkpoint, ...] = CHECKPOINTS,
) -> list[dict[str, object]]:
    with ThreadPoolExecutor(max_workers=jobs) as executor:
        return list(
            executor.map(
                lambda checkpoint: _run_checkpoint(checkpoint, timeout_s=timeout_s),
                checkpoints,
            )
        )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true", help="execute selected checkpoints")
    parser.add_argument(
        "--through",
        type=int,
        metavar="CHAPTER",
        help="limit list or run to chapters 0 through CHAPTER",
    )
    parser.add_argument(
        "--show-evidence",
        action="store_true",
        help="print each observed JSON document in human run mode",
    )
    parser.add_argument("--jobs", type=int, default=1, help="parallel checkpoints (default: 1)")
    parser.add_argument(
        "--timeout-s",
        type=float,
        default=90.0,
        help="per-checkpoint timeout in seconds (default: 90)",
    )
    parser.add_argument("--json", action="store_true", help="emit a parseable report")
    return parser


def _parse_args() -> argparse.Namespace:
    parser = _parser()
    args = parser.parse_args()
    if args.jobs < 1:
        raise SystemExit("--jobs must be at least 1")
    if args.timeout_s <= 0:
        raise SystemExit("--timeout-s must be positive")
    if args.show_evidence and not args.run:
        parser.error("--show-evidence requires --run")
    final_chapter = CHECKPOINTS[-1].chapter
    if args.through is not None and not 0 <= args.through <= final_chapter:
        parser.error(f"--through must be between 0 and {final_chapter}")
    return args


def main() -> None:
    args = _parse_args()
    checkpoints = _select_checkpoints(args.through)

    if not args.run:
        rows = catalog(checkpoints)
        report = {
            "mode": "list",
            "through": args.through,
            "count": len(rows),
            "checkpoints": rows,
        }
        if args.json:
            print(json.dumps(report, indent=2))
            return
        for row in rows:
            print(f"{row['chapter']:>2}  {row['concept']}")
            print(f"    Predict: {row['prediction']}")
            print(f"    Setup: {row['setup_command']}")
            print(f"    Run: {row['command']}")
            print(f"    Look for: {row['evidence']}")
            print(f"    Explain after: {row['reflection']}")
        return

    rows = run_all(jobs=args.jobs, timeout_s=args.timeout_s, checkpoints=checkpoints)
    passed = sum(row["status"] == "pass" for row in rows)
    report = {
        "mode": "run",
        "through": args.through,
        "count": len(rows),
        "passed": passed,
        "failed": len(rows) - passed,
        "checkpoints": rows,
    }
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for row in rows:
            label = str(row["status"]).upper()
            print(f"{label:<7} {row['chapter']:>2}  {row['concept']}")
            print(f"           Predict: {row['prediction']}")
            print(f"           Look for: {row['evidence']}")
            if args.show_evidence and row["observed"] is not None:
                print("           Observed:")
                for line in json.dumps(row["observed"], indent=2, sort_keys=True).splitlines():
                    print(f"             {line}")
            print(f"           Run: {row['command']}")
            if row["detail"]:
                print(f"           {row['detail']}")
            else:
                print(f"           Reflect: {row['reflection']}")
        print(f"{passed}/{len(rows)} checkpoints passed")
    if passed != len(rows):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
