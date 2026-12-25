# Chapter 7: See What Happened

Three people write in about your voice agent. One says it was slow. One says it went silent. One says
it answered a question they had not asked. The calls are over, nobody can repeat them for you, and
the text of the conversation, if you kept it, says nothing about time or sound.

EasyCat writes down what happened in every session. In this chapter you record one call for each
complaint, open the recordings, and find the cause of all three.

## Prerequisites

- Complete [chapter 6](../06-session-control/), or know how a `Session` starts and stops.
- If you followed the earlier chapters, you have everything you need. Otherwise run `uv sync --group dev`
  from the repository root. You need no key, microphone or network.
- For the optional browser view, run `uv sync --extra debugger --group dev`. `uv sync` removes every extra
  that you do not name, so to keep the microphone apps of the earlier chapters working, run
  `uv sync --extra quickstart --extra debugger --group dev` instead.
- Recordings of real calls contain what people said and how they sounded. Store and share them the
  way you would store a voicemail.

## Record four calls

```bash
uv run python docs/using-easycat/07-observability/main.py incidents .easycat/tutorial/ch07
```

This takes about 20 seconds. It runs four scripted voice calls through a real session and saves each
as a bundle: `good.bundle`, `slow.bundle`, `silent.bundle` and `wrong.bundle`. The traceback in the
middle belongs to the silent call. Everything lands under `.easycat/`, which git ignores.

## "It was slow"

Start with the summary. It prints what was said, and then a row of waits for each turn. These are the
main columns of that row for the good and the slow call:

```bash
uv run easycat show .easycat/tutorial/ch07/good.bundle
uv run easycat show .easycat/tutorial/ch07/slow.bundle
```

```text
         vad->stt  stt->req  req->token  token->tts  vad->tts
 good       504.1       0.5       401.4       175.2    1081.2
 slow       504.7       0.9      2802.5       156.4    3464.4
```

Read a row from left to right as one wait passed from stage to stage. The caller stops talking, the
transcript settles, the agent is asked, its first word appears, the first sound is made. `vad->tts`
covers the whole of it, and it is close to what the caller feels. In the slow call one column has
grown, and it is the agent's.

| Column | The wait between | If it is large, look at |
|---|---|---|
| `vad->stt` | the caller going quiet and the transcript settling | a slow STT service, or the end-of-turn wait |
| `stt->req` | the transcript and the request to the agent | the end-of-turn wait, when the STT settles early |
| `req->token` | the request and the agent's first word | the model, a long prompt, or a tool that runs first |
| `token->tts` | the first word and the first sound | the TTS service, or a long first sentence |
| `vad->tts` | all of the above | |
| `barge-in` | the caller interrupting and the bot going quiet | the transport; empty if nobody interrupted |

The end-of-turn wait is the time EasyCat holds back in case the caller continues. Here it is the 500
ms in the first column. Depending on when your STT settles its text, the same wait can show up in the
second. [Chapter 3](../03-conversation-controls/) is where you change it, and
[Why was that turn slow?](../../latency.md) lists the settings that add delay.

For a recording with many turns, ask for percentiles instead of reading rows. The columns are the ones you
have just seen.

```bash
uv run easycat latency .easycat/tutorial/ch07/slow.bundle
```

## "It went silent"

`--issues` adds a list of things that look wrong, most serious first:

```bash
uv run easycat show .easycat/tutorial/ch07/silent.bundle --issues
```

```text
Likely problems: 2 error, 0 warning, 0 info
 severity  code          turn                seq  title
 error     record_error  turn-0001-19a95fb1  228  RuntimeError during framework_error
 error     record_error  turn-0001-19a95fb1  231  RuntimeError during error
```

The agent raised an exception. The table above that list has no words after "Bot", and
the row of waits stops at `stt->req`: the caller was heard and understood, and then nothing was ever spoken. The fix is
`on_agent_failure=` from [chapter 4](../04-tools-actions/), so that the next failure has a voice.

Run the same command on `slow.bundle` and it warns about a `slow_milestone` and adds a note about
`dead_air`. Thresholds are fixed. The agent's first word is flagged after 2.5 seconds, for instance, so
a wait of 2.4 seconds is unpleasant and passes without comment.

## "It answered a different question"

`wrong.bundle` has no issues and its times look like the good call's. Nothing failed. So read what was
said:

```bash
uv run easycat show .easycat/tutorial/ch07/wrong.bundle
```

```text
 turn                     what was said
 turn-0001-22b414c7  You  what are your opening offers
                     Bot  I can help with opening hours. Which day do you need?
```

The caller said "hours". The speech recognizer heard "offers", and the agent gave a sensible reply to
the wrong question. A text transcript alone would have you rewriting the prompt. With `debug="full"`
the bundle also holds the caller's audio. In a real recording you can listen and decide whether the
microphone, the line or the recognizer let you down, and the browser view below plays it. (In this scripted
call you will hear only a hum. Nobody really spoke.)

Your own programs can read a bundle too:

```python
from easycat import RunBundle

for record in RunBundle.load(path).records():
    if record["name"] in ("stt_final", "agent_final"):
        print(record["name"], record["data"]["text"])
```

## Journal and bundle are different forms

The **journal** is the ordered record a session writes while it runs. `session.journal.read()` gives
you its records, during the call and after `stop()`. A **bundle** is a zip file made from the journal,
the settings and any saved audio, so that a call can be moved, compared and opened on another machine.
Make one with `session.export_debug_bundle(path)` after the session stops, or set `record_to="runs"`
and EasyCat saves one at every clean stop.

A journal holds three sorts of record: *events* (something happened: `turn_ended`), *spans* (how long
a stage worked), and *metrics* (a single number: `turn_total_latency_ms`). Your own callbacks from
chapter 6 react to a call while it runs. The journal explains it afterwards, and holds far more
detail. [Scratch chapter 11](../../teaching/11-journal/) teaches you to investigate with one.

How much gets written depends on `debug`:

| `debug=` | You keep | You lose | Choose it when |
|---|---|---|---|
| `"light"` (default) | events, errors, transcripts and the latency columns, in memory | audio, the per-stage detail, and everything if the process crashes | everyday use |
| `"full"` | all of it, on disk as it happens | some disk space and work per frame | development, staging, a sample of production calls |
| `"off"` | nothing | any way to answer a complaint, and EasyCat's log messages | you have a stated reason |

The good call makes about 90 records and no audio in `light`, and about 440 records with audio in
`full`. **You cannot listen back to a `light` recording**, so decide before the calls you may need to
hear. `debug="full"` does not open a browser or expose anything by itself.

## Diff two runs

You changed the model. Did the conversation get slower? Record the same questions before and after,
and compare:

```bash
uv run easycat diff .easycat/tutorial/ch07/good.bundle .easycat/tutorial/ch07/slow.bundle
```

The last line names the largest change. `diff` counts turns from 0, so this is the first one:

```text
Worst regression: turn 0 agent_request_to_first_token_ms +2399.9ms
```

`diff` pairs turns by position and also reports whether the words changed. It works without audio
too. This records the same two typed questions against two versions of an agent, and `diff` marks
both transcripts as changed:

```bash
uv run python docs/using-easycat/07-observability/main.py pair .easycat/tutorial/ch07
uv run easycat diff .easycat/tutorial/ch07/baseline.bundle .easycat/tutorial/ch07/candidate.bundle --json
```

One pair of runs is an anecdote. [Chapter 8](../08-testing-evals/) turns the comparison into a test
with enough samples to trust.

## Open the browser debugger locally

```bash
uv run easycat debug .easycat/tutorial/ch07/wrong.bundle --no-open-browser
```

Open the address it prints. You get the same waterfall drawn as bars, the transcript, the raw records
and the captured audio. The page has no login. It listens on `127.0.0.1` only, and should stay there.

While developing, `app.run(dev=True)` or `EASYCAT_DEV=1` runs the same view next to your live app.

## Decide what to record

A caller has not agreed to be recorded just because your framework can do it. You have three controls,
and all of them act before anything is written:

```python
VoiceApp(agent, debug=DebugConfig(level="full", capture_audio=False, redaction="pii"))
```

- **Audio.** `capture_audio=False` keeps the events and transcripts and never stores sound. Pass a
  function instead of `False` to ask your own consent state each time. During a call,
  `session.set_audio_capture_enabled(False)` pauses it.
- **Words.** `redaction="secrets"` (the default) removes credentials and keeps transcripts.
  `redaction="pii"` also removes transcripts, prompts, phone numbers and URLs. That is
  permanent, and you will not be able to diagnose a "wrong answer" complaint from such a record.
- **Nothing at all.** `debug="off"`.

`show` and `debug` print what people said. `grep` and `tail` hide it, so that you can paste their output into a
ticket. All of them leave the file as it is. When someone outside your team needs a recording,
export a copy without the words, and read it before you send it:

```bash
uv run easycat export .easycat/tutorial/ch07/wrong.bundle --output .easycat/tutorial/ch07/context
```

## Replay a recording

Replay reads the records of a recording back in order and counts them. It runs nothing: it does not
call your model, your tools or your speech services, and it plays no sound.

```bash
uv run easycat replay .easycat/tutorial/ch07/baseline.bundle --json
```

A recorded call may contain tool calls, and repeating "refund the order" would be a real refund.
Replay only shows you that the call was made. Add `--turn` or `--stage` to look at one part.

From Python, `RunBundle.load(path).replay()` returns the same records, each with the audio it saved.
`replay_audio()` returns the speech your app made, even the part an interruption cut off, and
`replay_stt_audio()` returns the sound it sent to the recognizer, so you can feed an old call to a new
one.

## Which command do I need?

| Question | Command |
|---|---|
| Which recordings do I have? | `easycat list` |
| What is in this recording, and where did the time go? | `easycat show PATH` |
| Does anything look wrong? | `easycat show PATH --issues` |
| What changed between two runs? | `easycat diff A B` |
| What are P50 and P95 over many turns? | `easycat latency PATH` |
| Where does this word or event occur? | `easycat grep PATH --query offers` |
| What is a running session doing right now? | `easycat tail JOURNAL.sqlite` |
| Can I cut one turn out of a long call? | `easycat promote PATH TURN_ID --out one.zip` |
| Can I look at it in a browser? | `easycat debug PATH` |

Put `uv run` in front when you work from this repository. Most take `--json` for scripts, for example
`uv run easycat show .easycat/tutorial/ch07/baseline.bundle --json`. With `debug="full"` they
also accept the `.sqlite` file a session is writing.

## What you should be able to answer now

> A caller says the bot was slow. Where do I look first?

The per-turn latency table. One column is usually much larger than in a good call, and the column
names the stage.

> The tools report no issues, and the answer was still wrong. What next?

Compare what the recognizer heard with what the agent replied. If the transcript is already wrong,
listen to the audio.

> `grep` shows no words. Can I send that bundle to a colleague?

Treat it as the recording of a person. `grep` hides the words, and the bundle still has them. Send what
`easycat export` makes.

## What's next

Do [the exercises](./EXERCISES.md). Then use what you found:
[chapter 8](../08-testing-evals/) turns calls like these into tests that fail before a caller notices.
