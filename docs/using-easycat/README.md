# Teaching: Use EasyCat Feature by Feature

You have an agent that answers in text. This ladder gives it a voice, then teaches you
the settings that decide how it feels to talk to: how long people wait for an answer,
whether they get cut off, and what happens when they interrupt.

Each chapter starts from a working app and adds one capability.

> **Start here:** [`00-first-voice-app/`](./00-first-voice-app/).

## One turn, in time

Everything in this ladder changes some part of this picture. You say something, and the
bot answers:

```text
you  |== Hi, I'd like a table… ===|
app                               |0.1|---- 0.5 ----|---- 0.5 ----|-0.2-|
bot                                                                     |== Of course! For when…
     0 s                          1.5 s                                 2.8 s

     0.1  notice that the sound stopped
     0.5  decide whether you have finished or are only pausing
     0.5  wait for the agent's first words
     0.2  turn those words into the first piece of audio
```

The 1.3 seconds between your last sound and the bot's first sound are the
**voice-to-voice gap**. It is the number people feel. The first two durations are
EasyCat's defaults for a sentence that might go on; a sentence that is clearly finished
gets a shorter wait. The last two are illustrative, because they depend on your model
and your voice provider. For comparison,
[Twilio's launch targets](https://www.twilio.com/en-us/blog/developers/best-practices/guide-core-latency-ai-voice-agents)
for a voice agent (November 2025) allow a median gap of about 1.1 seconds.

Two things in the picture surprise people:

- **Nearly half of this gap is deliberate waiting**, not slow computing. When you stop
  making sound, EasyCat cannot know whether you are done or thinking.
  [Chapter 3](./03-conversation-controls/) is about that wait.
- **Nothing has to be complete before the next step starts.** The transcript forms while
  you are talking, and the bot speaks its first sentence while the agent is still
  writing the second. That is why a long answer can start as soon as a short one, and
  why [chapter 5](./05-agent-bridges/) begins with streaming.

To see where each stage gets its time, and what happens on an interruption, read
[How a voice agent works](../teaching/how-voice-agents-work.md).

## Words you will meet

| Word | Meaning |
|---|---|
| **Turn** | One person's go at speaking, until the other may answer |
| **STT** (speech to text) | Turns the caller's audio into words. A **partial** is a running guess that may still change; a **final** is a finished piece of transcript |
| **TTS** (text to speech) | Turns the agent's words into audio |
| **VAD** (voice activity detection) | Says "speech started" and "speech stopped". It knows that someone is talking, not whether they have finished their thought |
| **Endpointing** | Deciding that the caller's turn is over |
| **Barge-in** | The caller speaks over the bot |
| **AEC** (acoustic echo cancellation) | Removes the bot's own voice from the microphone |
| **Transport** | How audio gets in and out: sound card, browser, WebSocket, phone line |
| **Session** | One conversation with one caller, with its own copy of all of the above |

## Look before you set anything up

Without a key or a microphone, you can watch one scripted turn go through the real
pipeline:

```bash
uv sync --group dev
uv run easycat console --voice-demo
```

```text
Running one scripted turn through the full audio pipeline — no API keys.
you (scripted): Hello, EasyCat!
bot: You said: Hello, EasyCat! That was one scripted turn — no API keys.
  Journal captured 43 records.
```

`uv run python docs/teaching/one_turn.py` goes further. It prints a time next to every
step of a normal turn and of an interrupted one.

## Which ladder do you need?

- **This one** if you want to build with EasyCat: choose providers, tune the
  conversation, add tools, test, and deploy.
- **The [voice-pipeline ladder](../teaching/)** if you want to know how the machinery
  works. It starts with sound as numbers and builds a voice agent by hand.

You can switch at any point. Each chapter here links to the one over there that explains
the mechanism.

## The ladder

| # | Chapter | EasyCat features |
|---|---|---|
| 0 | [`00-first-voice-app`](./00-first-voice-app/) | `VoiceApp`: talk to your agent, and learn where the pause before its answer comes from |
| 1 | [`01-runtime-modes`](./01-runtime-modes/) | Local, browser, WebSocket, and phone modes, and what changes for the listener in each |
| 2 | [`02-providers-and-voices`](./02-providers-and-voices/) | How to choose an STT and a TTS provider, set a voice, and measure the result |
| 3 | [`03-conversation-controls`](./03-conversation-controls/) | VAD, smart turn, interruption, push-to-talk, noise reduction, and AEC, with a table from symptom to setting |
| 4 | [`04-tools-actions`](./04-tools-actions/) | Agent tools, tool events, session actions, pronunciation, and what to say when the agent fails |
| 5 | [`05-agent-bridges`](./05-agent-bridges/) | Streaming agents; OpenAI Agents, PydanticAI, LangChain, LangGraph, LlamaAgents, the Remote Responses API, and custom bridges |
| 6 | [`06-session-control`](./06-session-control/) | `EasyConfig`, `Session`, events, text turns, and lifecycle |
| 7 | [`07-observability`](./07-observability/) | Journals, bundles, inspect, replay, diff, and the debugger |
| 8 | [`08-testing-evals`](./08-testing-evals/) | Offline turns, assertions, evals, and latency budgets |
| 9 | [`09-multi-caller`](./09-multi-caller/) | Per-connection factories, authentication, limits, and supervision |
| 10 | [`10-telephony`](./10-telephony/) | Twilio streams, outbound calls, screening, IVR, and call control |
| 11 | [`11-production-ops`](./11-production-ops/) | Validation, deployment, durability, metrics, and production teardown |

Every chapter folder has a `README.md`, a runnable `main.py`, and exercises. Read them
in order, or jump to the feature you need.

## Prerequisites

- Python 3.11+.
- `uv sync --extra quickstart --group dev` from the repository root. `uv sync` removes
  every extra that you do not name, so when a chapter adds one, name `quickstart` again.
- `OPENAI_API_KEY` for the default OpenAI STT, TTS, and example agent. Check it with
  `uv run easycat doctor`, or `uv run easycat doctor --env-file .env` if it lives in a
  project `.env`.
- A microphone and headphones for chapter 0.
- In a script, `uv run easycat doctor --json` or
  `uv run easycat doctor --env-file .env --json` prints the same checks as JSON.

Then, from the repository root:

```bash
uv run python docs/using-easycat/00-first-voice-app/main.py
```

If the key is in `.env`, add `--env-file .env` after `uv run`:

```bash
uv run --env-file .env python docs/using-easycat/00-first-voice-app/main.py
```

Later chapters list any extra packages and keys they need. Most have a command that runs
without a key or a microphone; live runs send audio to your providers and may cost
money.

`uv run easycat docs --audience learners` lists these routes in the terminal, and
`uv run easycat docs --audience learners --json` prints them for a script.
