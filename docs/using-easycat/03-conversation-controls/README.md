# Chapter 3 — Shape the Conversation

> How the bot decides that you have started, finished, or interrupted, what each mistake
> sounds like, and which setting to turn.

You phone a restaurant bot: "I'd like a table for…" You look at your calendar.
"…Friday."

If the bot waits half a second and then answers, it says "For how many people?" into the
middle of your sentence. You have to start again. If it waits two seconds to be safe, it
never does that, and every answer in the whole call begins with two seconds of nothing.

Every setting for the end of a turn moves you between those two mistakes: **cutting
people off** and **dead air**. Better evidence helps, for example a model that hears
that "a table for…" is unfinished. No setting removes the trade-off, so the aim of this
chapter is to know which mistake you are hearing and which way to push.

## Prerequisites

- Python 3.11+, a microphone, and headphones.
- `uv sync --extra quickstart --group dev` from the repository root. Add
  `--extra rnnoise` if you want to run the `clean` profile with real noise reduction.
- `OPENAI_API_KEY`. Check it with `uv run easycat doctor`, or
  `uv run easycat doctor --env-file .env` if it lives in `.env`; in that case also
  add `--env-file .env` after `uv run` in the commands below.
- In a script, `uv run easycat doctor --json` or
  `uv run easycat doctor --env-file .env --json` prints the same checks as JSON.
- Live runs send audio and transcripts to OpenAI and may cost money.

The `timeline` command needs no key and no microphone.

## What happens in a pause

Start with the numbers:

```bash
uv run python docs/using-easycat/03-conversation-controls/main.py timeline
```

```text
Milliseconds from VAD's "speech stopped" to the end of the turn.
(0.9) and so on: how finished a stand-in smart-turn model says you sound.

profile       finished (0.9)      unsure (0.45)   unfinished (0.1)  ends in "." (0.1)
balanced                  30                530                530                530
vad-only                 700                700                700                250
fast                      30                 30                430                430
clean                     30                 30                530                530
raw                      700                700                700                200
```

Each row is one of this chapter's five profiles. Each column is the same kind of pause.
The table comes from EasyCat's real turn manager; only the smart-turn model is a
stand-in that always takes 30 ms.

There are two ways to decide that you have finished, and the rows show both.

**Without smart turn** (`vad-only`, `raw`), EasyCat only has a clock. Voice activity
detection (VAD) reports that you went quiet, and the clock runs for
`end_of_turn_silence_ms`. If the transcript arrives and ends in `.`, `!`, or `?`, the
shorter `punctuated_end_of_turn_silence_ms` is used, because a finished sentence is a
good hint. That is the 250 and the 200 in the last column.

**With smart turn** (`balanced`, `fast`, `clean`), a small model on your own machine
listens to the last few seconds and scores how finished they sound. A score above the
threshold ends the turn at once: 30 ms instead of 500. A lower score does not hold the
turn open for as long as you like. It starts the ordinary clock, and punctuation no
longer shortens it.

So VAD answers "did the sound stop?", and smart turn answers "did that sound finished?"
You always need the first, and the second makes it cheaper to be patient.

`SmartTurnConfig(threshold=...)` moves the threshold. At the default 0.5 the model has to be
more than 50 percent sure that you are done. At 0.3, as in `fast`, 30 percent is enough,
which is why `fast` answers in the "unsure" column and `balanced` waits.

Two things are missing from the table, and both add to what a caller feels. VAD needs
about 0.1 seconds to report that you stopped. And the real model is slower than 30 ms:
on a small cloud machine without a graphics card, one check took between about 30 and
200 ms.

## Try the profiles

```bash
uv run python docs/using-easycat/03-conversation-controls/main.py balanced
uv run python docs/using-easycat/03-conversation-controls/main.py vad-only
uv run python docs/using-easycat/03-conversation-controls/main.py fast
uv run python docs/using-easycat/03-conversation-controls/main.py clean
uv run python docs/using-easycat/03-conversation-controls/main.py raw
```

With the key in a project `.env`:

```bash
uv run --env-file .env python docs/using-easycat/03-conversation-controls/main.py fast
```

| Profile | Smart turn | Silence clock | Echo cancellation | Noise reduction | Use it to hear |
|---|---|---|---|---|---|
| `balanced` | on | 500 ms | on | off | EasyCat's defaults for a local microphone |
| `vad-only` | off | 700 ms | on | off | what a plain clock feels like |
| `fast` | on, threshold 0.3 | 400 ms | on | off | a bot that is eager to answer |
| `clean` | on, threshold 0.4 | 500 ms | on | on | whether cleaning helps in your room |
| `raw` | off | 700 ms | off | off | an untouched microphone. Wear headphones |

All of them are settings of the same `VoiceApp`:

```python
from easycat import TurnTakingConfig, VoiceApp
from easycat.smart_turn import SmartTurnConfig

app = VoiceApp(
    agent,
    smart_turn=SmartTurnConfig(threshold=0.3),
    turn_taking=TurnTakingConfig(end_of_turn_silence_ms=400),
)
app.run("local")
```

They are starting points. Your room, your language, and your callers decide what is
right.

## Starting: is that speech?

A click is not a turn, so VAD waits until it has heard 250 ms of speech before it says
"speech started". By then your first syllable is already in the past. EasyCat keeps the
most recent 450 ms of audio at all times, the *pre-roll*, and gives it to speech to text
first:

```text
sound      . . . . . . . |What time is it?
                         ^ you start
VAD                           ^ 250 ms later: "speech started"
pre-roll             |<------>| the last 450 ms go to STT first, so "Wh" is in there
```

The two numbers belong together. If you make VAD stricter, the pre-roll has to reach
further back. Keep `pre_roll_ms` at least 150 ms above `min_speech_duration_ms`; EasyCat
logs a warning when it is not:

```python
VoiceApp(
    agent,
    vad=VADConfig(min_speech_duration_ms=400),
    turn_taking=TurnTakingConfig(pre_roll_ms=600),
)
```

[Voice activity detection](../../teaching/04-vad-preroll/) in the scratch ladder builds
both parts by hand.

## Finishing: how long a pause survives

You can pause for less time than the clock suggests. VAD needs a little over 0.1 seconds to
notice that you have stopped, and only then does the 0.5 second clock start. When you go on
speaking, VAD needs 0.25 seconds to be sure of it, and the clock keeps running meanwhile. So
with smart turn off, the longest pause that stays inside one turn is 0.1 + 0.5 - 0.25
seconds, about a third of a second. After a transcript that ends in a full stop the clock is
0.2 seconds, and almost nothing is left.

That is short. People pause for longer than that to find a word. When they do, EasyCat
sends the first half of the sentence to the agent, the bot starts to answer it, and the
second half interrupts that answer as a new turn. Two ways out:

- **Use smart turn**, so that a finished sentence is fast and you can afford a longer
  clock for the rest.
- **Raise the clock** when callers read out numbers or addresses, where long pauses are
  normal: `end_of_turn_silence_ms=1000` or more.

Setting everything to zero makes an impressive demo with short, rehearsed questions, and
cuts off everybody else. [Smart turn](../../teaching/08-smart-turn/) in the scratch
ladder measures the trade-off.

## Interrupting

When the caller speaks over the bot, called *barge-in*, EasyCat has to stop more than
the speaker. The agent may still be writing, sentences may be waiting for a voice, and
finished audio may be waiting to be played.

Interruption cancels work, and how much there is to cancel depends on when you speak:

| You start to speak while | What EasyCat cancels |
|---|---|
| the agent is thinking | The answer it was preparing. "Wait, I meant…" works |
| the bot speaks and the rest of the answer is still being made | The agent, the sentences waiting for a voice, and the unplayed audio |
| the whole answer has been made and is still being played | The unplayed audio |

Audio is made faster than it is played, so a short answer reaches the last row early. In
all three cases EasyCat emits an `Interruption` event. Once the answer has been heard to
its end, it emits `BotStoppedSpeaking`, and what you say next is an ordinary new turn.

The voice does not stop the moment you open your mouth. VAD first needs its 250 ms of
speech, as it does at the start of any turn. Audio that has already left for a phone
network or a client has to be thrown away over there, and EasyCat sends a `clear` message
to ask for it.

After an interruption, EasyCat also corrects the agent's memory. The agent may have
written ten sentences of which you heard two. If its history keeps all ten, it will
later refer to things you never heard. EasyCat estimates from playback how far you got
and shortens the stored answer. [Interruption](../../teaching/09-interruption/) shows
how.

Barge-in works the same way when the STT provider decides that you have finished
([chapter 2](../02-providers-and-voices/)), and during the `greeting=` of a phone call
([chapter 10](../10-telephony/)).

EasyCat cannot tell an interruption from agreement. People say "mm-hm" and "right" while
they listen: in one study,
[73 percent of overlaps](https://pmc.ncbi.nlm.nih.gov/articles/PMC4464110/) involved
that kind of small response. If one lasts 250 ms, the bot stops, and it does not pick up
again by itself. A larger `min_speech_duration_ms` lets more of them pass, and makes the
bot slower to stop when somebody means it.

## Hearing clearly

The microphone hears three things: you, the room, and the bot. Two optional filters
remove the last two.

```text
microphone -> echo cancellation -> noise reduction -> VAD -> STT
                    ^
                    |
        copy of what the speaker plays
```

- **Echo cancellation (AEC)** removes the bot's own voice. Without it, a bot on
  loudspeaker hears itself, takes that for you, and interrupts itself. AEC works by
  comparing the microphone with a copy of what the speaker is playing, the *reference
  signal*. It is on for `local` and `browser`. For a WebSocket it is off, and your
  client has to do it ([chapter 1](../01-runtime-modes/)).
- **Noise reduction (NR)** lowers fans, traffic, and other steady sound. It is off by
  default. STT gets the cleaned audio too, and cleaning can blur speech, so you may win
  fewer false starts and lose some accuracy. Compare transcripts before you keep it.

AEC comes first because it needs the echo to still look like the copy it holds. Noise
reduction reshapes the sound, and after that the two no longer match.
[Cleaning the signal](../../teaching/10-cleaning-signal/) lets you hear both filters,
and the wrong order.

## Push-to-talk: let the user decide

You can avoid guessing by giving people a button. With `TurnMode.PUSH_TO_TALK`, your
application calls `session.start_turn()` and `session.end_turn()` when the button goes
down and up, and pauses mean nothing.

```bash
uv run python docs/using-easycat/03-conversation-controls/push_to_talk.py
```

Press Enter to start, speak, and press Enter again to finish. `app.run("local")` lets the
Enter key call those two methods. In an app of your own, make the session with
`app.session()` and call them when your button moves. Smart turn is off in the script,
since the button already says when you are done.

It works well in loud places, for radio-style tools, and for people who need a long time
to finish a sentence. The price is one more thing to learn and hold.

## From symptom to setting

| You hear | Likely reason | Try |
|---|---|---|
| It answers in the middle of my sentence | the clock is too short, or smart turn too eager | raise `end_of_turn_silence_ms`, or the smart-turn `threshold` |
| It is slow after every sentence | the clock runs out every time | turn smart turn on. First check with `easycat latency` ([chapter 2](../02-providers-and-voices/)) that this is the slow part |
| It stops by itself, or answers itself | it hears its own voice | echo cancellation, or headphones |
| It stops when I cough or say "uh-huh" | 250 ms of any speech-like sound counts | raise `min_speech_duration_ms`, and `pre_roll_ms` with it |
| A quick "stop" does not stop it | the word is over before VAD has heard 250 ms of speech | lower `min_speech_duration_ms`, and accept more false stops |
| It misses my first word | the pre-roll is too short | `pre_roll_ms` at least 150 above `min_speech_duration_ms` |
| It talks on however long I speak | your client ignores `clear`, or no VAD is installed and the STT ends the turns | [chapter 1](../01-runtime-modes/) for the client; a warning in the log for the VAD |
| The silence settings do nothing | the STT provider decides when turns end | see the table in [chapter 2](../02-providers-and-voices/); `smart_turn=True` gives the decision back to EasyCat |

Change one setting at a time, and test it with sentences that contain a pause.

## Pin your backends before you ship

`noise_reduction=True` means "use the best one you can find". If none is
installed, EasyCat logs a warning and passes the audio through unchanged, so your bot
runs with noise reduction switched on and doing nothing. VAD also takes the first
backend it finds (Silero, FunASR, then TEN), which may differ between your laptop
and your server. Name what you tested, and a missing package becomes an error at
startup:

```python
from easycat.audio.noise_reduction import NoiseReducerConfig

VoiceApp(
    agent,
    vad=VADConfig(backend="silero"),
    noise_reduction=NoiseReducerConfig(backend="rnnoise", fallback_policy="error"),
)
```

Silero comes with the `quickstart` extra, and RNNoise with `--extra rnnoise`. The
[install guide](../../install.md) lists the rest, and the
[EasyConfig reference](../../reference/easyconfig.md) lists every field.

In the source, `session/turn_manager.py` makes the decisions in this chapter, `smart_turn/` runs
the model, and `session/_session.py` stops everything after an interruption.

Continue with [the exercises](./EXERCISES.md).

## What you should be able to answer now

> The bot answers in 30 ms after some sentences and 530 ms after others. What is
> different?

Smart turn's score. It was sure about the first kind. For the second it fell back to the
500 ms clock.

> You raise `min_speech_duration_ms` to 600 so that coughs stop interrupting. What
> breaks, and what else must you change?

The beginning of every sentence is clipped, because the pre-roll still reaches back only
450 ms. Raise it to at least 750. The bot also takes 0.6 seconds to notice a real
interruption.

> A caller says "stop" and the bot finishes its sentence anyway. Name two reasons.

The word was shorter than the 250 ms that VAD wants to hear, so EasyCat took it for a
cough. Or EasyCat did stop, and the client ignored `clear` and played the audio it
already had.

> Why would smart turn let you set a *longer* silence clock?

Finished sentences no longer wait for the clock, so only unfinished ones pay for it.

## What's next

[Chapter 4](../04-tools-actions/) gives the agent something to do: look things up, end
the call, and pronounce names. It also creates a new kind of silence, while a tool runs.
