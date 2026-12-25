# Chapter 2 — Pick Providers and Voices

> Choose who listens and who speaks, know what a bad choice sounds like, and measure
> instead of guessing.

EasyCat's defaults use OpenAI for both speech to text (STT) and text to speech (TTS).
Changing one is a single string. Knowing *which* to choose is the harder part, because
the two fail in different ways:

- **A poor STT choice looks like a stupid agent.** The agent answers the question it was
  given. If STT heard "fifty" for "fifteen", the answer is wrong, and the transcript is
  the only place you can see why.
- **A poor TTS choice sounds slow or strange.** The words are right, but the first sound
  comes late, or a price is read out as a string of digits.

This chapter keeps `local` mode and one agent, and changes only the speech providers.

## Prerequisites

- Python 3.11+ and the app from [chapter 0](../00-first-voice-app/).
- `uv sync --extra quickstart --extra deepgram --extra elevenlabs --group dev` from the
  repository root.
- `OPENAI_API_KEY` for the agent and for OpenAI speech. Check it with
  `uv run easycat doctor`, or `uv run easycat doctor --env-file .env` if it lives in
  `.env`; in that case also add `--env-file .env` after `uv run` below.
- `DEEPGRAM_API_KEY` for the `deepgram-stt` and `elevenlabs-voice` profiles:
  `uv run easycat doctor --provider deepgram`.
- `ELEVENLABS_API_KEY` for the `elevenlabs-voice` profile:
  `uv run easycat doctor --provider elevenlabs`.
- In a script, `uv run easycat doctor --json` or
  `uv run easycat doctor --env-file .env --json` prints the same checks as JSON.
- Live runs send audio and text to those providers and may cost money.

The `list` command needs no key.

## Run it

```bash
uv run python docs/using-easycat/02-providers-and-voices/main.py list
uv run python docs/using-easycat/02-providers-and-voices/main.py openai --voice alloy
uv run python docs/using-easycat/02-providers-and-voices/main.py deepgram-stt --voice nova
uv run python docs/using-easycat/02-providers-and-voices/main.py elevenlabs-voice
```

With keys in `.env`:

```bash
uv run --env-file .env python docs/using-easycat/02-providers-and-voices/main.py deepgram-stt
```

Each profile moves one thing, so you know what you are hearing:

| Profile | Listens | Speaks | Compared with the row above |
|---|---|---|---|
| `openai` | `openai-realtime` | OpenAI, `--voice` is a name | |
| `deepgram-stt` | `deepgram/nova-2` | OpenAI, `--voice` is a name | only the STT changed |
| `elevenlabs-voice` | `deepgram/nova-2` | ElevenLabs Flash, `--voice` is a voice ID | only the TTS changed |

Add `--partials` to see the STT change its mind while you talk. Your words will differ;
the pattern looks like this:

```text
   ... I need to
   ... I need to wreck a nice
   ... I need to recognize speech
You: I need to recognize speech.
```

Each `...` line is a *partial*, the STT's best guess so far. It can change when more
sound arrives, so it is fine for a caption and wrong for a decision. The `You:` line is
a *final*, and only finals reach the agent.
[How speech recognition works](../../teaching/02-transcribe/) is a chapter in the
scratch ladder.

## Choosing an STT

Two differences matter before accuracy does.

| `stt=` | When the text arrives | Who decides you have finished |
|---|---|---|
| `openai-realtime` (default) | while you talk | EasyCat |
| `deepgram/nova-2` | while you talk | EasyCat |
| `openai` | after your turn has ended: the whole recording is uploaded then | EasyCat |
| `deepgram/flux` | while you talk | **the provider** |
| `elevenlabs` | while you talk | **the provider** |
| `cartesia` | while you talk | **the provider** for English (`ink-2`); EasyCat for other languages (`ink-whisper`) |

**When the text arrives.** A streaming STT works during your sentence, so little is left
to do when you stop. An uploading STT starts when EasyCat has decided that you are
finished, and its whole running time comes on top of that wait, in every turn.

**Who decides you have finished.** Some providers judge the end of your turn themselves,
called *native endpointing*. EasyCat then leaves the decision to them, which has two
effects you should know about:

- EasyCat's silence settings, such as `end_of_turn_silence_ms`
  ([chapter 3](../03-conversation-controls/)), do nothing. How long a pause survives is up
  to the provider. `ElevenLabsSTTConfig` has a field for it,
  `vad_silence_threshold_secs`; the Deepgram and Cartesia configs have none.
- EasyCat's voice activity detection (VAD) has one job left: while the bot thinks or
  speaks, it listens for you talking over it. You can interrupt as usual, as long as a
  VAD is installed. The `quickstart` extra includes one. Without any, EasyCat logs a
  warning when the session is created, and the bot cannot be interrupted.

Smart turn is off with these providers, and switching it on changes who decides. With
`smart_turn=True`, EasyCat ends the turns again and ignores the provider's judgement. That
lets you compare the two. Test the combination with your provider before you depend on it.

After that, compare candidates on your own callers' speech: their language and accent,
your product names, spelled-out codes, numbers, and phone audio if you take calls. A
provider's published accuracy comes from someone else's recordings.

## Choosing a TTS

| `tts=` | How you pick the voice | Other controls |
|---|---|---|
| `openai` (default) | `voice="nova"` | `speed` |
| `elevenlabs` | `voice="…"` (a voice ID) | `stability`, `similarity_boost` |
| `cartesia` | `voice="…"` (a voice ID) | `speed`, `volume`, `emotion` |
| `deepgram` | the model name is the voice: `deepgram/aura-asteria-en` | |

Listen for three things, in this order:

1. **Time to first audio.** The caller waits for it on every single turn. A more
   beautiful voice that starts half a second later can make a worse conversation.
   Published figures leave out your own network: ElevenLabs lists its Flash model at
   [about 100 ms](https://elevenlabs.io/docs/models) on the server.
2. **How it reads what is not a word.** Dates, prices, phone numbers, and names. This
   differs a lot between models: ElevenLabs warns that its Flash model may read
   "$1,000,000" as
   ["one thousand thousand dollars"](https://elevenlabs.io/docs/best-practices/prompting/normalization).
   [Chapter 4](../04-tools-actions/) shows how to fix the text before it is spoken.
3. **The voice**, on a sentence your bot will really say.

[How speech synthesis works](../../teaching/03-parrot-naive/) explains why the first
sound can come so early.

## Shortcut specs: provider, then model

```python
VoiceApp(agent, stt="deepgram/nova-2", tts="openai")
```

The part before `/` names a provider. The part after it names a model, and you can leave
it out to get EasyCat's default for that provider. EasyCat checks the name and reads the
key from the provider's environment variable. A typo gets a useful answer:

```text
Unknown provider 'deepgrm'. Available: cartesia, deepgram, elevenlabs, openai, openai-realtime.
Did you mean 'deepgram'?
```

It cannot check the model name, because providers add and retire models on their own
schedule. Use a model you have tested.

STT and TTS have separate registries. You can take each from a different company, and a
name in one list does not have to be in the other.

## Typed configs: provider-specific controls

A string has room for a provider and a model. For a voice, a language, or a speed, use
the provider's config class:

```python
from easycat.tts.openai import OpenAITTSConfig

tts = OpenAITTSConfig(api_key=require_env("OPENAI_API_KEY"), voice="nova")
app = VoiceApp(agent, stt="deepgram/nova-2", tts=tts)
```

Typed configs take precedence over environment variables. EasyCat reads the variable only
if you leave `api_key` out. The common fields have the same name in every config: `api_key`,
`model`, `language`, `voice`. Only the value differs. ElevenLabs and Cartesia expect a voice
ID where OpenAI expects a name:

```python
ElevenLabsTTSConfig(
    api_key=require_env("ELEVENLABS_API_KEY"),
    model="eleven_flash_v2_5",
    voice="EXAVITQu4vr4xnSDxMaL",
)
```

## Discover before you configure

`list` prints the result of `available_stt_providers()` and `available_tts_providers()`,
including providers added by plugins:

```text
STT providers: cartesia, deepgram, elevenlabs, openai, openai-realtime
TTS providers: cartesia, deepgram, elevenlabs, openai
```

`uv run easycat doctor --provider NAME` then tells you whether that provider's package,
key, and network connection are ready. It cannot tell you whether the provider is good
or fast.

## Measure the wait

Your ear notices that something is slow. A recording tells you which part. `--record`
saves one, named `session-….zip`, when you stop with <kbd>Ctrl</kbd>+<kbd>C</kbd>:

```bash
uv run python docs/using-easycat/02-providers-and-voices/main.py deepgram-stt --record runs
uv run easycat latency runs/SESSION.zip
```

In your own app that is one field: `EasyConfig.mic(..., record_to="runs")`. Here is the
report for a scripted session, where the agent and the voice were stand-ins that answer
almost at once:

```text
 turn                vad->stt  stt->req  req->token  token->tts  vad->tts
 turn-0001-2b96b61b       1.0     200.1         6.0        28.1     235.2
```

| Column | The wait it measures (ms) | If it is large |
|---|---|---|
| `vad->stt` | from "speech stopped" to the final transcript | the STT is slow. With an uploading STT, this column also holds the wait in the next row |
| `stt->req` | transcript ready, but EasyCat is still giving you time to go on | [chapter 3](../03-conversation-controls/) |
| `req->token` | the agent's first words | a smaller model, a shorter prompt, or a slow tool |
| `token->tts` | from those words to the first audio | the TTS provider |
| `vad->tts` | all of the above | |

What the caller feels is a little more than the last column. Add about 0.1 seconds for
noticing the silence, plus playback and any network. Compare several turns: a single
fast one proves nothing.

## Specs are reusable; live providers are not

Strings and config objects are descriptions. EasyCat builds a new connection from them
for each session, so one `VoiceApp` can hold them for every caller. The objects that
`create_stt(...)` and `create_tts(...)` return are the live connections themselves,
each carrying one caller's audio. Pass a function that makes one, such as
`tts=lambda: create_tts(config)`, and EasyCat calls it for every caller
([chapter 1](../01-runtime-modes/)).

## Audio alignment stays automatic

Raw audio does not say how fast it should be played. If a provider makes 24,000 samples
per second and the speaker plays 16,000, the voice comes out slow and deep. The other
way round it sounds like a cartoon chipmunk. EasyCat asks each TTS for the rate its
transport needs, so you can swap providers without thinking about it. If you ever hear
either effect, look for audio you convert or play yourself, or for
`auto_align_tts_output_to_transport=False`.

Continue with [the exercises](./EXERCISES.md).

## What you should be able to answer now

> The bot confidently answers questions nobody asked. Where do you look first?

At the `You:` lines. If the transcript is wrong, the agent answered it correctly.

> With `stt="deepgram/flux"`, who decides that the caller has finished? And who notices
> when the caller talks over the bot?

Flux decides the first, so EasyCat's silence settings have no effect unless you turn smart
turn on. EasyCat's own VAD notices the second.

> Two TTS providers sound equally good. One takes 300 ms longer to start. How much does
> that cost in a call with 20 answers?

300 ms of extra silence, 20 times. The caller hears a bot that hesitates before every
answer. Inside an answer they usually notice nothing, because the next sentence is made
while the current one is playing.

> `stt->req` is 500 ms and every other column is small. Will a faster model help?

No. EasyCat already has the transcript and is waiting to see if you go on. That is an
endpointing setting.

## What's next

[Chapter 3](../03-conversation-controls/) is about that last question: how EasyCat
decides that you started, finished, or interrupted, and what each mistake sounds like.
