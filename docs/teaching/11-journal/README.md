# Chapter 11 — The Journal as Mental Model

<!-- BEGIN auto:navigation -->
**Progress: 12 of 16** · [← Chapter 10 — Cleaning the Signal](../10-cleaning-signal/) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Exercises](./EXERCISES.md) · [Chapter 12 — Evals + the Latency Budget →](../12-evals-and-latency/)
<!-- END auto:navigation -->

> Learn to open the record of a conversation you never heard and say what went wrong in it, when,
> and which part of the system to look at.

<!-- BEGIN auto:spaced-retrieval -->
<details markdown="1">
<summary>Warm-up from Chapter 9 — Interruption / Barge-in (optional, one minute)</summary>

Answer from memory, then run the check:

A model writes a recipe of six sentences. The voice makes sound five times faster than it
plays, and the program holds back while two seconds are waiting. You interrupt after four
seconds of sound. How much was written, how much was sent, and how much did you hear?

```bash
uv run python docs/teaching/09-interruption/heard_probe.py
```

</details>
<!-- END auto:spaced-retrieval -->

## One turn, as a list of facts

A caller tells you the bot was strange this morning. It ignored her once, and later it left a long
silence. You cannot hear the call again, and with the next caller everything will be fine. Printing
more text does not help either, because you would have to know in advance what to print.

EasyCat writes down every fact as it happens: the VAD heard a voice, a transcript arrived, the turn
ended, the agent was asked, a piece of sound was made. That ordered list is the **journal**. Here is
one spoken question from start to finish, read back from the journal of a real EasyCat session. Small
stand-ins play the microphone, the STT, the agent and the voice, and each takes about as long as a
real one. Times are in milliseconds from the moment the VAD reported silence.

```text
 -963 ms  vad_start_speaking
 -963 ms  turn_state_changed           idle -> user_speaking (vad_speech_start)
 -962 ms  turn_started
    0 ms  turn_state_changed           user_speaking -> user_paused (vad_silence)
    0 ms  vad_stop_speaking
    0 ms  stt_segment_commit_requested transcribe what you have so far
  201 ms  stt_final                    'what time is it'
  501 ms  turn_state_changed           user_paused -> processing (silence_timeout)
  501 ms  turn_ended
  502 ms  agent_request_started
  853 ms  agent_delta                  'It '
  954 ms  tts_payload_prepared         'It is ten past three. '
  955 ms  turn_state_changed           processing -> bot_speaking (bot_started)
  955 ms  bot_started_speaking
  976 ms  agent_final                  'It is ten past three. '
 1075 ms  tts_audio                    20 ms of audio
 2333 ms  turn_state_changed           bot_speaking -> idle (bot_done)
 2333 ms  bot_stopped_speaking
 2337 ms  turn_total_latency_ms        574, turn_ended to first_tts_audio
```

Read it from the top.

- **0 ms.** The user goes quiet. The state becomes `user_paused`, which is not the same as finished.
  EasyCat asks for a transcript straight away, in case this pause turns out to be the end.
- **201 ms.** The words are here. Nothing visible happens for the next 300 ms.
- **501 ms.** The silence has now lasted 500 ms, EasyCat decides the user is done, and only then asks
  the agent. The reason in brackets, `silence_timeout`, says which rule made that decision.
- **853 ms.** The agent produces its first word, about 350 ms after it was asked.
- **954 ms.** The first sentence is complete, so there is something to speak.
- **1075 ms.** The voice delivers its first 20 ms of sound.
- **2333 ms.** The reply has been heard to the end. The voice was done with *making* it long before
  that, but 1.2 seconds of sound take 1.2 seconds to play. Until here the state is `bot_speaking`, so
  a user who starts talking counts as interrupting ([chapter 9](../09-interruption/)).

So the 1,075 ms between silence and sound are 501 of waiting, 352 of thinking, 101 of writing out a
sentence and 121 of making sound. If someone calls this bot slow, you know where to look, and you know
that almost half of the delay is a setting and not a slow model.

The last line is easy to misread. `turn_total_latency_ms` says 574, because it starts counting at
`turn_ended` and leaves the waiting out.

<!-- BEGIN auto:offline-checkpoint -->
> **Try it now, no microphone or API key needed.**
>
> **Predict:** The transcript is ready about 200 ms after the user goes quiet, and the agent is
> asked about 300 ms later. What is EasyCat doing in between, and which record says so?
>
> ```bash
> uv run python docs/teaching/11-journal/real_turn.py
> ```
>
> **Look for:** `stt_final` near 200 ms, then `turn_state_changed` from user_paused to processing
> near 500 ms, with `silence_timeout` as its reason.
>
> **Then explain:** Name the largest part of the time before the first `tts_audio`, and what
> would go wrong more often if you shortened it.
<!-- END auto:offline-checkpoint -->

## What is in a record

One line above looks like this in the journal:

```python
{
    "sequence": 19,
    "session_id": "session-99387d751693",
    "turn_id": "turn-0001-dd138c40",
    "kind": "event",
    "name": "stt_final",
    "data": {"text": "what time is it"},
    "timing": {"wall_ns": ..., "mono_ns": ..., "cpu_ns": ...},
}
```

| Field | Use it to |
|---|---|
| `sequence` | put things in order. "The next record after 19" has one answer, even when two records share a millisecond |
| `turn_id` | pull one exchange out of a long call |
| `name`, `data` | say what happened, and with which values |
| `timing` | measure how long something took |

A log line is a sentence that somebody wrote for a human reader. A record is a fact with fields, so you
can ask it questions: how long from `turn_ended` to the first `agent_delta`, in every turn, today
compared with yesterday? You could not get that out of prose without guessing at its wording.

There are three clocks. `wall_ns` is the time of day, `mono_ns` is a stopwatch, and `cpu_ns` counts how
long the process was actually computing. When a computer corrects its time of day, the wall clock jumps
and the stopwatch does not, so use `mono_ns` for a duration. (`easycat latency` and the other commands
below compare wall times. That is fine unless the clock was corrected during the call.)

**Some facts belong to the call and not to a turn.** The list of providers is written once, before
anyone speaks. A dropped network connection does not know whose turn it is. Even the first
`vad_start_speaking` comes before its turn exists. Such records have `turn_id: None`, so a search for
one turn does not show them. Look for them separately before you conclude that nothing else happened.

## From what you heard to what to read

| What someone noticed | Read first | What it tells you |
|---|---|---|
| A long silence before the reply | `vad_stop_speaking`, `stt_final`, `turn_ended`, the first `agent_delta`, the first `tts_audio` | the widest gap names the slow part |
| The bot ignored me | `vad_start_speaking`, then `stt_final` | no start: the voice never arrived or was too quiet. A start and an empty final: no words were recognised |
| The bot cut me off | `stt_final`, then the reason on `user_paused -> processing` | half a sentence plus `silence_timeout` means the wait was too short ([chapter 8](../08-smart-turn/)) |
| The bot stopped by itself | `interruption`, then the next turn's `stt_final` | the user's words: a real barge-in. Nothing: a cough or a door. The bot's own words: echo ([chapter 10](../10-cleaning-signal/)) |
| The bot kept talking over me | `vad_start_speaking`, then `interruption` | no start: the VAD did not hear the user. An `interruption` right after the start: EasyCat stopped, and the caller's phone or browser went on playing what it already had |
| The voice broke up | the times between `tts_audio` records, `ws_reconnect_*`, `audio_queue_drop` | which side stopped delivering |
| The answer was wrong | `stt_final`, `tool_call_started`, `tool_call_result`, `agent_final` | misheard, wrong tool, wrong data, or wrong answer |

## Prerequisites

- No API keys needed, and no microphone. The bugs come from saved recordings, and `real_turn.py` runs a
  real session with a scripted caller, recognizer and voice.
- If you come from an earlier chapter, install nothing. In a fresh checkout, `uv sync --group dev` is
  enough. (After chapter 10 that command would remove the audio packages again, because `uv sync`
  removes every extra you do not name.)
- [Chapters 0-10](../) if you are following the ladder. Arriving from the
  [starting-point table](../README.md#choose-a-starting-point), chapter 2 and
  [How a voice agent works](../how-voice-agents-work.md) are enough.

## Run it

This chapter comes with three recorded sessions. Each has one planted fault. `investigate.py` prints a
recording one record per line, with the time since the recording began:

```bash
uv run python docs/teaching/11-journal/investigate.py \
    docs/teaching/11-journal/bundles/bug_01_empty_final.bundle
```

`uv run python docs/teaching/11-journal/main.py` opens that same first recording. Narrow the list with
`--turn ID`, `--name stt_final`, `--name 'ws_*'` or `--sequence 9`. An empty result can also mean a
typing error, so the script then lists the names and turns that do exist.

The files hold what EasyCat would have journaled if each fault had really happened, in its own record
names and shortened a little. All of `easycat`'s commands can read them.

## Three investigations

Write down a one-sentence explanation for each before you open [`solutions.md`](./solutions.md).

### 1. "It ignored my first question" (guided)

The caller asked something, got nothing, asked again, and got an answer. The recording has two turns.
Here is the first, shortened:

```text
 #  2    2000 ms  -                  vad_start_speaking
 #  5    3100 ms  ch11-bug01-turn-1  turn_state_changed             {'from': 'user_speaking', 'to': 'user_paused', 'reason': 'vad_silence'}
 #  7    3100 ms  ch11-bug01-turn-1  stt_segment_commit_requested   {'segment_index': 1, 'transcript_text': '', 'pending_commit_bytes': 0}
 # 10    3280 ms  ch11-bug01-turn-1  stt_final                      {'text': ''}
 # 12    3600 ms  ch11-bug01-turn-1  turn_ended
```

The VAD heard a voice for 1.1 seconds. The transcript is empty, and EasyCat does not send an empty
question to an agent, so no `agent_request_started` follows. That explains the silence. It does not
explain the empty transcript.

When one turn works and another does not, compare them. Print the same record from both:

```bash
uv run python docs/teaching/11-journal/investigate.py \
    docs/teaching/11-journal/bundles/bug_01_empty_final.bundle \
    --name stt_segment_commit_requested
```

`pending_commit_bytes` is how much audio the recogniser was holding when EasyCat asked for the
transcript. In the second turn it is 49,600. The audio is 16,000 samples a second at two bytes each,
which is 32 bytes per millisecond, so 49,600 bytes are 1,550 ms: the 1,100 ms between start and stop,
plus the 450 ms of pre-roll from before the start.

What should the number have been in turn 1? What does the real number tell you about where the audio
got lost, and why is "the caller spoke unclearly" no longer a possible explanation?

### 2. "I thought the line had dropped" (half guided)

The caller says: *I asked about Rome. It said "Good question" and then nothing at all. I was about to
hang up when it carried on.*

Start with the usual report:

```bash
uv run easycat latency docs/teaching/11-journal/bundles/bug_02_tts_stutter.bundle
```

```text
 turn               vad->stt  stt->req  req->token  token->tts  vad->tts
 ch11-bug02-turn-1     180.0      21.0       449.0       150.0     800.0
```

First sound after 800 ms is a good turn. Every column here ends at the *first* audio, and the caller is
complaining about the middle.

1. Print the sound with `--name tts_audio` and find the longest wait between two records.
2. The first five pieces are 200 ms each. They arrived within 160 ms but take a full second to play.
   Work out when the speaker ran dry, and so how long the silence was for the *caller*. It is shorter
   than the wait you just found.
3. Find out what happened during that wait. Ask with `--turn ch11-bug02-turn-1`, then add
   `--include-session-context`, which keeps the records that belong to no turn.

Step 2 is worth remembering for real calls. Voices are made faster than they play, so there is
usually some sound in reserve:

```text
made     |=====|. . . . . . . . . . . . . . . . . . .|========
played   |===============|      nothing to play      |========
         4.1 s           5.1 s                       7.8 s
```

A provider can stall and nobody hears it, as long as the stall is shorter than the sound that is
already waiting.

### 3. "It keeps interrupting itself" (yours)

The user says: *I ask for the time. It says two or three words, stops, says something else, stops
again. I didn't say anything after my first question.*

The recording is `bug_03_ghost_interruption.bundle`. Find

- the record that made EasyCat stop the first reply,
- what the recogniser heard in the turn that follows, and where you have seen those words before,
- one line in the very first record that explains it.

### Compare with EasyCat's own check

`easycat inspect` looks for known problems:

```bash
uv run easycat inspect docs/teaching/11-journal/bundles/bug_01_empty_final.bundle --issues
```

```text
Issues — 0 error, 1 warning, 0 info
 severity  code             turn               seq  title
 warning   empty_stt_final  ch11-bug01-turn-1   10  Empty transcript committed
```

It points at the right record and leaves the cause to you. Run it on the other two as well: it
reports nothing for either. It warns about a silence inside a reply only when that lasts longer than
three seconds, and the one in the second recording is shorter. In the third, the bot stops when somebody
speaks, which is what it is supposed to do. The check takes a second, so run it before you start
reading, and start reading even if it finds nothing.

## How EasyCat does it

**Names.** The scripts in chapters 2 to 10 wrote their own small journals with their own names. A real
session uses these:

| In the lessons | In EasyCat |
|---|---|
| `vad.start`, `vad.stop` | `vad_start_speaking`, `vad_stop_speaking` |
| `stt.partial`, `stt.final` | `stt_partial`, `stt_final` |
| `turn.started`, `turn.ended` | `turn_started`, `turn_ended`, and `turn_state_changed` with a reason |
| `turn.endpoint_commit` | `turn_state_changed` from `user_paused` to `processing` |
| `agent.first_token`, `agent.done` | the first `agent_delta`, `agent_final` |
| `agent.sentence` | `tts_payload_prepared` |
| `tts.first_audio` | the first `tts_audio` |
| `stage.agent.execute` | `stage_start` and `stage_complete` with `stage: agent` |
| `stage.tts.execute` | `tts_payload_prepared`, then one `tts_audio` for each piece of sound |
| `turn.gap` (transcript to first audio) | no single record. `easycat latency` works it out from the times. `turn_total_latency_ms` is close, and starts at `turn_ended` |
| `tool.call.started`, `tool.call.result` | `tool_call_started`, `tool_call_result`. Arguments come separately, in pieces: `tool_call_delta` |
| `interruption.start` | `interruption` |
| `interruption.estimate` | `assistant_interruption_notified`, field `text_spoken` |
| `audio.config` | `provider_versions` |

The [journal record reference](../../reference/journal-records.md) lists all of them with their fields.
Most are written in `src/easycat/session/_journal_sink.py`, which subscribes to the event bus and
writes one record for each event.

**How much is kept.** `VoiceApp(agent, debug="light")` is the default. It keeps the last 10,000 records in
memory, and they are gone when the process ends unless you export them. `debug="full"` writes to a
SQLite file under `.easycat/journals/`, keeps the audio too, and adds a `stage_start` and
`stage_complete` pair for every stage. In light mode only the agent gets such a pair, so do not
conclude from a missing pair that the voice never ran.

**Getting one.** While a session runs, and after it has stopped, `session.journal.read()` returns the
records. `session.export_debug_bundle("call.bundle")` writes a **bundle**, one file with the journal and
whatever belongs to it. `VoiceApp(agent, record_to="runs")` does that at the end of every session. Your own
facts can go in the same list with `session.record("app.order_placed", data={"order": 17})`.

A loaded bundle and a running session answer the same questions in slightly different forms:

```python
from easycat.testing import load_bundle

bundle = load_bundle("call.bundle")  # a RunBundle; records are dictionaries
bundle.filter_by_turn(turn_id)[0]["name"]

session.journal.filter_by_turn(turn_id)[0].name  # a JournalView; records are objects
```

**It holds what people said.** Passwords and keys are removed before a record is written. Transcripts,
tool results and, in full mode, voices are not. Treat a bundle like a recording of the call, share it
only where you could share the recording, and open only bundles from people you trust.
[Seeing what happened](../../using-easycat/07-observability/) covers redaction, replay and the browser
debugger.

**What else exists.** Log messages tell a developer at a terminal what is going on. The event bus lets
your application react while the call is running. OpenTelemetry counts and times things across thousands
of calls ([chapter 15](../15-operate-in-production/)). The journal is the one to open when the question
is "what happened in *this* call".

## Try breaking it

`real_turn.py` can also produce a bad turn. Near the top, change one number or one sentence:

- `LLM_FIRST_TOKEN_S = 3.0`
- `USER_SAYS = ""`
- `USER_SAYS = "What time is it?"`, with the question mark

Predict what will move in the listing before you run it. The empty sentence takes ten seconds, because
the script waits for a reply that never comes. After the question mark, compare the time of the first
`tts_audio` with `turn_total_latency_ms`: the user waits 300 ms less, and that metric does not notice.

Save a bundle and see whether EasyCat's check agrees with you:

```bash
uv run python docs/teaching/11-journal/real_turn.py --save .easycat/real_turn.bundle
uv run easycat inspect .easycat/real_turn.bundle --issues
```

<!-- BEGIN auto:practice-handoff -->
## Practice

Work through [the exercises](./EXERCISES.md), then answer the self-check at the end
of that page without looking back here.
<!-- END auto:practice-handoff -->

## What's next

You can now explain one turn. [Chapter 12 — Evals + the Latency Budget](../12-evals-and-latency/) asks the
next question: over many turns, is the bot any good, and is it getting worse?

## What changed in the code

- **Removed:** the voice pipeline. This chapter only reads.
- **Added:** `real_turn.py` runs one turn through a real EasyCat session with stand-ins at the edges and
  prints its journal.
- **Added:** `investigate.py` prints and filters the records of any bundle, and
  `session_context_probe.py` answers question 3 of the second investigation as JSON.
- **Added:** `generate_bundles.py` builds the three recordings in `bundles/`. To try your own fault,
  change it and write to an ignored folder:
  `uv run python docs/teaching/11-journal/generate_bundles.py --output-root .easycat/teaching/11-journal`.
  Maintainers who want to replace the checked-in recordings omit `--output-root`.
