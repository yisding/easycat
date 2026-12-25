# ADR: one object describes a bot, and one verb runs it

Status: accepted.
Date: 2026-12-25.
Decider: the maintainer, by merging the change that contains this file.
Supersedes: nothing. The [peer-set decision](2026-08-03-peer-set-adr.md) still holds.

## Why

EasyCat had grown several ways to do each thing: `EasyConfig` with presets, `TextSessionConfig`, `create_session` and
`create_text_session`, `run`, `arun` and `run_session`, a pair of functions per server, and a second server class next to
them. A newcomer had to choose between them before the first word was spoken, and a contributor had to change all of them.
Nothing was released yet, so nothing had to stay for compatibility.

## Decision

**A user learns one object, one verb and one place for words.**

```python
app = VoiceApp(agent, stt="deepgram/nova-3", greeting="Hi!")
app.run("local")      # or "text", "browser", "websocket", "webtransport", "twilio", "telnyx"
```

1. `VoiceApp` describes a bot and is free: no key, network, device or environment variable is touched until it runs.
2. `run(where)` runs it. `serve` is the same inside an event loop, `session` makes one conversation, and `check` says what
   is missing. `run` and `serve` report everything that is missing at once, before anything opens.
3. Where a bot runs is an argument, so the same bot works on a microphone and on a phone.
4. A setting that belongs to a subject lives in the settings object of that subject: `TurnTakingConfig`, `DebugConfig`,
   `TwilioServerConfig`. What differs per caller comes from a class, a function, or `per_session`.
5. The top level exports 16 names: the app, the session, and the types that a field of the app takes. Everything else is
   imported from the package that owns it.
6. The command line has one name for each command, without groups.

## The package map

| Package | Subject |
|---|---|
| `app.py`, `_launch/` | the description, and what happens behind `run` |
| `session/` | one conversation: decide (`_resolve.py`), build (`_build.py`), run |
| `agents/`, `stt/`, `tts/`, `vad/`, `smart_turn/`, `audio/`, `text/` | the parts, one file per provider |
| `transports/`, `server/`, `telephony/` | ways in, many callers, phones |
| `journal/`, `bundles/`, `debugger/` | writing a recording, reading it, showing it |
| `testing/`, `cli/`, `_internal/` | for users' tests, the command, plumbing |

A package imports only from those below it, and `just lint` checks that. [Architecture](../../docs/architecture.md) has the
order, and the decisions that a change must respect.

## What went, and why

| Removed | Why |
|---|---|
| `EasyConfig`, presets, `TextSessionConfig`, `create_session` and the other factories | `VoiceApp` does all of it |
| `VoiceServer`, `easycat.toml`, the project planner | a second way to run a bot, and to describe one |
| Krisp for voice detection and noise | the package that the code called does not exist on PyPI |
| libSQL journals, and Litestream inside the process | Litestream runs [beside the bot](../../docs/deployment/docker.md#copying-journals-to-object-storage-with-litestream) and needs no code |
| Extras that installed nothing | a provider that needs no package needs no extra |
| Telephony helpers that nothing called | a phone bot is `TelephonyConfig` and a server |
| Aliases, shims, and readers for old file formats | there is no old version |
| Tests of wording, of removed code, and of the same thing twice | they made changes slow and proved nothing |

## What stays on purpose

- Every transport and every agent bridge, with both generations of PydanticAI and LangChain.
- SSML, calls that the bot places, and voicemail.
- Both tutorials and the developer textbook. The tutorials teach users, and the textbook teaches contributors.
- The debugger's echo tab and its annotations.
- The comparison benchmark with LiveKit Agents and Pipecat.

## What it costs

A program written for the old API does not run. A change of a name in `VoiceApp` now touches every page and example, which
is why tests compare the reference tables with the fields and run the examples.

## Look at this again when

- a first release exists: from then on, a removal needs a deprecation;
- a field of `VoiceApp` is used by one transport only: it belongs into that server's settings;
- somebody asks for a second way to do one of the things above.
