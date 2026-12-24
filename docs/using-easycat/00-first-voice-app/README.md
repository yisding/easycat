# Chapter 0 — Your First VoiceApp

> Give an agent a voice in a few lines, talk to it, and find out where the pause before
> its answer comes from.

You already know how to build an agent that reads text and writes text. To make it
answer out loud, something has to listen to a microphone, notice when you start and stop
talking, turn your speech into text, turn the reply into speech, and stop when you
interrupt. `VoiceApp` puts all of that around your agent.

## Prerequisites

- Python 3.11+, a microphone, and headphones.
- `uv sync --extra quickstart --group dev` from the repository root.
- `OPENAI_API_KEY`, used for speech recognition, the agent, and the voice. Check the key
  and the microphone with `uv run easycat doctor`. If the key lives in `.env`, use
  `uv run easycat doctor --env-file .env`, and add `--env-file .env` after `uv run` in
  the command below.
- In a script, `uv run easycat doctor --json` or
  `uv run easycat doctor --env-file .env --json` prints the same checks as JSON.
- Live runs send your voice and the transcript to OpenAI and may cost money. Use nothing
  you would not want to share.

## Run it

```bash
uv run python docs/using-easycat/00-first-voice-app/main.py
```

With a project `.env`:

```bash
uv run --env-file .env python docs/using-easycat/00-first-voice-app/main.py
```

Say "What can you help me with?" The terminal follows along (each line also has a small
icon in front):

```text
Listening…
You: What can you help me with?
Assistant: I can answer questions, explain ideas, or just chat. What's on your mind?
Your turn — you can speak now.
```

Ask something else. Then ask for a long story, and talk over it: a moment later the voice
stops and the terminal says `Interruption detected.` Press <kbd>Ctrl</kbd>+<kbd>C</kbd>
to finish.

You may have noticed a pause of a second or so before each answer. The rest of this
chapter is about what happens in it.

## What just happened: one turn

| Moment | What EasyCat does | Default |
|---|---|---|
| You start talking | Waits until it is sure this is speech and not a click or a cough, then opens your turn and prints `Listening…` | 250 ms of speech |
| Your first syllable | Was spoken while EasyCat was still making sure, so it is replayed from a short rolling buffer, the *pre-roll* | last 450 ms |
| You keep talking | Speech to text (STT) transcribes as you go | OpenAI Realtime |
| You stop | Voice activity detection (VAD) reports silence | about 0.1 s |
| Have you finished? | *Smart turn*, a small model on your own machine, listens to how your last words sounded. If they sound finished, your turn ends now. If not, EasyCat waits a little longer in case you go on | up to 0.5 s more |
| The agent thinks | It receives the transcript and starts to write | depends on the model |
| The bot speaks | Text to speech (TTS) gets the first clause as soon as it exists and starts to talk while the agent writes the rest | OpenAI TTS |

Deciding that you have finished has a name, *endpointing*. It is the row to remember.
Silence alone cannot tell "I'm done" from "let me think", so every voice app has to
guess, and a guess can be wrong in two ways: too early cuts you off, too late feels
slow.

## Where the pause comes from

Add up the rows between your last sound and the bot's first one:

| Part of the pause | When you finish cleanly: "What time is it?" | When you trail off: "I was thinking about…" |
|---|---|---|
| Notice the silence | about 0.1 s | about 0.1 s |
| Decide you have finished | one quick check by smart turn | the same check, then 0.5 s more |
| First words from the agent | same | same |
| First audio from TTS | same | same |

So the bot answers half a second later when you trail off, although no server got
slower. The last two rows depend on the providers you use;
[chapter 2](../02-providers-and-voices/) shows how to measure them, and
[Why was that turn slow?](../../latency.md) lists every wait in detail.

The length of the answer is missing from the table on purpose. The bot starts to speak
when the first clause is ready, so a ten-sentence answer starts about as quickly as a
one-sentence answer.

## The whole app

```python
agent = Agent(
    name="feature-guide",
    instructions="Answer in one or two friendly sentences.",
)
app = VoiceApp(agent=agent)
app.run("local")
```

- `Agent(...)` is a normal OpenAI Agents SDK agent. EasyCat recognizes it and connects
  to it.
- `VoiceApp(agent=agent)` is the voice product. With no other arguments it uses OpenAI
  for both STT and TTS, and reads the key from `OPENAI_API_KEY`.
- `app.run("local")` says where the audio is: this computer's microphone and speakers.
  [Chapter 1](../01-runtime-modes/) moves the same app to a browser and to a phone.

This gives you a simple rule for where a change belongs. *What the bot says*
(instructions, model, tools) belongs to your agent. *How the conversation sounds and
flows* (where it runs, providers, voice, timing) belongs to EasyCat.

Look at the instruction in the example: "one or two friendly sentences". That line does
a lot of work. At a normal speaking rate, a 200-word chat answer takes over a minute to
say, and a listener cannot skim it.

## Make one change

Change the agent's `instructions` in `main.py`: ask for a different personality, or for
every answer to end with a question. Run it again. What the bot says changes, and
nothing about the audio does.

## If it misbehaves

| What you see or hear | Likely reason | Try |
|---|---|---|
| It answers itself, or stops as soon as it starts | The microphone hears the speakers | Headphones. [Chapter 3](../03-conversation-controls/) explains echo cancellation |
| `Listening…` never appears | No microphone, or no permission to use it | `uv run easycat doctor`, then your system's microphone settings |
| It cuts you off in mid-sentence | You paused for longer than it waits | [Chapter 3](../03-conversation-controls/) |
| You talk over it, and it goes on for a moment | It waits for 250 ms of speech here too, so that a cough does not stop it | [Chapter 3](../03-conversation-controls/) |

EasyCat also keeps a *journal* of the session: events, transcripts, and audio. By
default it lives in memory and is gone when the program exits.
[Chapter 7](../07-observability/) shows how to save and read one.

Continue with [the exercises](./EXERCISES.md).

## What you should be able to answer now

> You ask a question and the bot takes a second to answer. Name two things that happen
> in that second and are not the language model.

Any two of: noticing the silence, deciding whether you have finished, making the first
audio.

> You ask for a ten-sentence answer. Why does the bot not wait until all ten are
> written?

The first clause is enough to start speaking. The rest is written while you listen.

> You want the bot to be more formal, and to run in a browser. Which object do you
> change for each?

The agent's instructions for the first. `VoiceApp`'s mode for the second.

## What's next

[Chapter 1](../01-runtime-modes/) keeps this app and changes where it runs: your
machine, a browser, a WebSocket, or a phone call. The words stay the same. What the
caller hears does not.
