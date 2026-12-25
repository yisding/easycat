"""What ``easycat explain`` can tell you besides the error codes."""

from __future__ import annotations

import textwrap
from dataclasses import dataclass

from easycat.cli._docs import docs_page

#: What each command adds to its JSON. Error output has other fields.
JSON_FIELDS: dict[str, tuple[str, ...]] = {
    "init NAME": (
        *("path", "template", "files", "easycat_source", "easycat_git", "easycat_git_rev"),
        *("git", "next_step_commands"),
    ),
    "init --list-templates": ("templates",),
    "doctor": ("target", "where", "checks"),
    "explain": ("codes", "topics"),
    "explain CODE": ("code", "headline", "cause", "fix", "example", "related"),
    "explain TOPIC": ("topic", "headline", "body"),
    "list": ("folder", "recordings"),
    "show PATH": (
        *("path", "format_version", "session_id", "records", "turn_count", "duration_ms"),
        *("tool_calls", "errors", "error_type", "failing_turn_id", "conversation", "turns"),
        *("issues", "annotations", "provider_versions", "artifact_count"),
        "journal_dropped_records",
    ),
    "latency PATH": ("path", "turns", "percentiles"),
    "diff BEFORE AFTER": ("a", "b", "turns", "summary"),
    "grep PATH --query TEXT": (
        *("path", "query", "total", "scan_truncated", "scan_limit", "matches"),
    ),
    "replay PATH": (
        *("path", "frames", "stages", "from_sequence", "to_sequence", "stage_filter"),
    ),
    "export PATH": (
        *("output_path", "source_path", "format_version", "redaction", "summary", "manifest"),
        *("artifacts", "files"),
    ),
    "promote PATH TURN_ID --out FILE": (
        *("path", "turn_id", "out", "records", "artifact_count", "test"),
    ),
}


def _json_fields() -> str:
    lines = []
    for command, fields in JSON_FIELDS.items():
        lines.append(f"easycat {command} --json")
        lines += textwrap.wrap(
            ", ".join(fields), 92, initial_indent="    ", subsequent_indent="    "
        )
    return "\n".join(lines)


@dataclass(frozen=True)
class Topic:
    """One page of ``easycat explain``."""

    headline: str
    body: str


TOPICS: dict[str, Topic] = {
    "troubleshooting": Topic(
        "A call went wrong: where to look",
        f"""\
Look at the recording of the call. 'easycat list' shows what there is, and PATH below stands for
one of them. No recording? Give your VoiceApp debug="full" and call again.

Start here
    easycat show PATH               what was said, and how long each step took
    easycat show PATH --issues      the problems that EasyCat found

The bot did not hear the caller, or heard something else
    easycat grep PATH --query stt_final         every transcript that arrived

The bot talked over the caller, or stopped too early
    easycat grep PATH --query interruption      when it was interrupted
    easycat show PATH                           'barge-in' is how long it took to stop

The bot was slow
    easycat latency PATH            which step took the time
    {docs_page("latency.md")}

The answer was wrong
    easycat show PATH                                what it heard, and what it said
    easycat promote PATH TURN_ID --out turn.zip      keep that turn, with a test
    {docs_page("testing-and-evals.md")}

The bot does not start
    easycat doctor bot.py WHERE     what this bot still needs to run there
    easycat explain CODE            what the EASYCAT_Exxx in the message means

It crashed
    easycat grep PATH --query . --regex --errors     every error of the call
    EASYCAT_DEBUG=1 easycat ...                      adds the traceback to an error of a command
""",
    ),
    "exit-codes": Topic(
        "What the exit code of a command means",
        """\
0     It worked.
1     It failed: a check of 'easycat doctor', a provider, your bot.
2     The command line is wrong: an unknown option, file, template or provider.
3     A key, or another environment variable that the bot needs, is missing.
4     An optional package is missing, or the JSON of 'easycat init --config' is wrong.
5     A recording is missing, broken, or from another version of EasyCat.
6     'easycat promote' wrote a turn that does not load.
101   The target exists. Use --force to write anyway.
130   You pressed Ctrl+C.
""",
    ),
    "init-schema": Topic(
        "The JSON of 'easycat init --config'",
        """\
`easycat init NAME --config JSON` takes every choice at once, for a program:

    {
      "schema_version": 1,                 // required
      "template": "openai-agents",         // required, a name from the list below
      "agent_name": "Support",
      "agent_instructions": "You ...",
      "stt": "deepgram/flux",              // a provider, or provider/model
      "tts": "elevenlabs",
      "mcp_servers": ["https://..."],      // stdio://, sse://, http:// or https://
      "easycat_source": "../easycat",      // a checkout on this computer
      "easycat_git": "https://...",        // or a Git repository
      "easycat_git_rev": "v0.1.0"          // and a branch, tag or commit in it
    }

Leave out what the template should choose. A key that is not in this list is an error
(EASYCAT_E102), so a typo does not go unnoticed. The provider and text-chat templates choose
their own `stt`, `tts` and `mcp_servers`.

`easycat init --list-templates --json` lists the templates. For each one it says where the bot
runs (`where`), which environment variables it needs (`required_env`), which files you get
(`files`) and which commands come next (`next_step_commands`).
""",
    ),
    "json-schema": Topic(
        "What a command prints with --json",
        f"""\
One JSON object on stdout. Messages for people go to stderr.

    {{"schema_version": 1, "command": "show", "status": "ok", ...}}

`schema_version` changes when a program that reads the output has to change. If `status` is
"error", the object has `message` and `exit_code`. It can have `code` (EASYCAT_Exxx), `fix` and
`context` too, and the path that it is about. 'easycat doctor' has "error" and its usual fields
if a check failed.

`easycat tail --json` prints one record on each line instead. `demo`, `serve` and `debug` have
no --json.

{_json_fields()}

Each of `checks` has `name`, `status` (ok, fail or skip), `detail`, `requirement` and `probe`,
which says what the check touched: static (only settings), import, filesystem, network or
hardware. A failure adds `code` and `fix`, and `field` is the environment variable.

Each of `turns` has `turn_id`, `wall_ms`, `interruption_count`, `milestones` in milliseconds, and
`spans` with `stage`, `offset_ms`, `duration_ms` and `record_count`.
{docs_page("latency.md")}
""",
    ),
}
