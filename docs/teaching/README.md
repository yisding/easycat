# Teaching: Voice Pipelines from Scratch

A 16-chapter ladder that builds a voice agent from nothing: first the numbers that come out of a
microphone, at the end a bot that listens, answers, uses tools and stops when you talk over it. Each
chapter adds one part, shows what goes wrong without it, and then shows how EasyCat does the same job
for real.

You need to know Python and have seen `async`/`await`. You do not need to know anything about audio.

> **Start here:** read [How a voice agent works](./how-voice-agents-work.md), one page that follows a
> single question from your mouth to the bot's reply. Then open
> [`00-hello-audio/`](./00-hello-audio/).

To see a real session take two turns, one of them interrupted, without a microphone or an API key:

```bash
uv sync --group dev
uv run python docs/teaching/one_turn.py
```

If you would rather build an app first and learn the mechanism later, take the
[feature ladder](../using-easycat/).

## Choose a starting point

| You have | Start with | Why |
|---|---|---|
| No mic or API keys | [How a voice agent works](./how-voice-agents-work.md), then the [offline checkpoints](#hardware-free-checkpoint-spine), [`10-cleaning-signal`](./10-cleaning-signal/), [`11-journal`](./11-journal/) or [`12-evals-and-latency`](./12-evals-and-latency/) | Every chapter has one experiment that needs neither. Chapter 10 replays checked-in recordings, and chapters 11 and 12 read checked-in bundles. Chapter 12's `llm_judge.py` is the only optional live-key script among them. |
| A mic and speakers, but no API keys | [`00-hello-audio`](./00-hello-audio/), then [`01-echo`](./01-echo/) | Record, play and echo your own voice without provider calls. |
| `OPENAI_API_KEY` | [`02-transcribe`](./02-transcribe/) | Watch text change its mind as you speak, and save your first `RunBundle`. |
| `OPENAI_API_KEY` and `DEEPGRAM_API_KEY` | [`03-parrot-naive`](./03-parrot-naive/) through [`10-cleaning-signal`](./10-cleaning-signal/) | Build the talking part: turn-taking, the agent, streaming, tools, interruption, echo. |
| Provider or transport comparison work | [`13-swap-providers-and-transports`](./13-swap-providers-and-transports/) | Compare provider mixes and Local/WebRTC/Twilio transports, and learn which change moves which number. |
| Production or custom-agent work | [`14-bring-your-own-agent`](./14-bring-your-own-agent/) or [`15-operate-in-production`](./15-operate-in-production/) | What a voice runtime needs from an agent, and how to run many calls with `SessionManager`. |

## The ladder

### Build — assemble the pipeline

| # | Folder | The question it answers |
|---|---|---|
| 0 | [`00-hello-audio`](./00-hello-audio/) | What is sound once it is inside a program? |
| 1 | [`01-echo`](./01-echo/) | How does audio get from the mic to Python and back without gaps? |
| 2 | [`02-transcribe`](./02-transcribe/) | How does sound become text while someone is still talking? |
| 3 | [`03-parrot-naive`](./03-parrot-naive/) | Why can't a silence timer tell that you have finished? |
| 4 | [`04-vad-preroll`](./04-vad-preroll/) | How does a program notice that someone started or stopped speaking? |
| 5 | [`05-blocking-agent`](./05-blocking-agent/) | When the bot goes quiet after you speak, where does the time go? |
| 6 | [`06-streaming-agent`](./06-streaming-agent/) | How can the bot start speaking before it knows how its answer ends? |
| 7 | [`07-tools`](./07-tools/) | What should the caller hear while the bot looks something up? |
| 8 | [`08-smart-turn`](./08-smart-turn/) | How can the bot answer quickly without cutting people off? |
| 9 | [`09-interruption`](./09-interruption/) | What has to happen when the user talks over the bot? |

### Operate — the demo-to-production gap

| # | Folder | The question it answers |
|---|---|---|
| 10 | [`10-cleaning-signal`](./10-cleaning-signal/) | How does the bot stop hearing itself? |
| 11 | [`11-journal`](./11-journal/) | What actually happened in that turn? |
| 12 | [`12-evals-and-latency`](./12-evals-and-latency/) | Is the bot good, and would you notice if it got worse? |

### Generalise — the Protocol payoff

| # | Folder | The question it answers |
|---|---|---|
| 13 | [`13-swap-providers-and-transports`](./13-swap-providers-and-transports/) | What changes when you replace a provider or a transport? |
| 14 | [`14-bring-your-own-agent`](./14-bring-your-own-agent/) | What does a voice runtime need from your agent? |

### Ship — from demo to production

| # | Folder | The question it answers |
|---|---|---|
| 15 | [`15-operate-in-production`](./15-operate-in-production/) | What is different when many people are on the line at once? |

## How a chapter works

A chapter opens with a problem you can hear, explains the idea, and then shows the code. Chapters 3 to
10 grow one bot: each starts from a copy of an earlier chapter's script, so every folder runs by
itself. (Chapters 7 and 8 both start from the bot of chapter 6, and chapter 9 leaves their additions
out again to keep its scripts short.) The full difference is folded away at the end of the page. Some
folders also hold a deliberately wrong version, because hearing the failure is the quickest way to
understand the fix.

Each chapter also has:

- **A checkpoint.** A small experiment without microphone or keys. Predict the result, run it, and
  explain what you saw.
- **How EasyCat does it.** What the real implementation adds to the toy, and which failure each
  addition prevents.
- **Exercises and a self-check** in `EXERCISES.md`. Hints are folded; try first, then open one at a
  time.
- **A warm-up** from two chapters back, from chapter 2 on. Recalling something after a break makes it
  stick. It takes a minute.

The [progress worksheet](./PROGRESS.md) collects all of this on one page. Copy it if you like to keep
track; nothing depends on it.

From chapter 2 on, the scripts save a `RunBundle` under `runs/` in their own folder (ignored by git).
It is a recording of what happened, and chapter 11 teaches you to read it. Bundles are ZIP archives
and they are not signed, so only open ones you made or got from someone you trust. They can contain
transcripts and audio.

## Prerequisites

- Python 3.11 or later, and commands run from the repository root.
- Chapters 0 and 1 need only a small install:

  ```bash
  uv sync --extra local --group dev
  uv run python docs/teaching/00-hello-audio/main.py
  ```

- From chapter 2 on, use `uv sync --extra quickstart --group dev`. It brings microphone and speaker
  access, the OpenAI providers and Agents SDK, the VAD runtime and echo cancellation. Chapters 3 to 10
  add `--extra deepgram`, and chapter 10 also `--extra rnnoise`. Chapter 13's optional
  provider and transport mixes add `--extra elevenlabs`, `--extra webrtc` or `--extra telephony`.
  `uv sync` removes extras you leave out, so name all the ones you still want.
- API keys, set as environment variables:
  - `OPENAI_API_KEY`: speech to text, agent and voice.
  - `DEEPGRAM_API_KEY`: streaming speech to text in chapters 3 to 10, and optional in 2 and 13.
  - `ELEVENLABS_API_KEY`: optional, for one provider mix in chapter 13.
- Then check the setup with `uv run easycat doctor`. If your keys live in a `.env` file, run
  `uv run easycat doctor --env-file .env`, and add `--env-file .env` after `uv run` in the chapter
  commands too. Add `--json` for output a script can read: `uv run easycat doctor --json` or
  `uv run easycat doctor --env-file .env --json`.
- Live chapters call paid services and may incur charges, so review your billing and usage limits. They
  send your audio and text to those services: use non-sensitive test content and read the provider
  data-handling policies first.
- Headphones. Until chapter 10 nothing removes the bot's voice from the microphone.

Each chapter repeats what it needs.

## Hardware-free checkpoint spine

One experiment per chapter runs without a microphone, a speaker or a key. List them, with the
question to answer before each one:

```bash
uv run python docs/teaching/offline_spine.py
uv run python docs/teaching/offline_spine.py --json
```

Write down your prediction first. If the result surprises you, the difference between the two is what
there is to learn. After a break, rerun the ones you have already done, for example up to chapter 5:

```bash
uv run python docs/teaching/offline_spine.py --run --through 5 --jobs 4 --show-evidence
```

To check that all 16 work on your machine:

```bash
uv run python docs/teaching/offline_spine.py --run --jobs 4
uv run python docs/teaching/offline_spine.py --run --jobs 4 --json
```

They need only `uv sync --group dev`. The `Setup:` line that the list prints for each one is for the
whole chapter, microphone scripts included, so you can ignore it here.

The runner removes every `*_API_KEY` variable from the scripts it starts, so nothing can call a provider
by accident, and a full run leaves the checkout unchanged.

## Changing a chapter

The chapters are part of the test suite. After editing one:

```bash
uv run easycat validate quick
uv run easycat validate quick --json
uv run easycat validate report .easycat/validation/latest.json
uv run easycat validate report .easycat/validation/latest.json --json
```

`uv run easycat docs` lists every documentation page. `uv run easycat docs --audience learners` keeps
only the learning ones, and `uv run easycat docs --audience learners --json` prints that list for
scripts.

Coding agent? Use the root [AGENTS.md](../../AGENTS.md) for repository coding rules,
[llms.txt](../../llms.txt) for machine-readable docs route discovery, and
`uv run easycat explain json-schema` for the JSON output format.
