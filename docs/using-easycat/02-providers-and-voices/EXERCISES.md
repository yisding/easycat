# Chapter 2 Exercises

Exercise 1 needs no key. For the others, write three sentences on paper and say exactly
the same ones each time, or you will compare your own performance instead of the
providers.

## 1. Break a name on purpose

```bash
OPENAI_API_KEY=x DEEPGRAM_API_KEY=x uv run python - <<'PY'
from agents import Agent
from easycat import VoiceApp

agent = Agent(name="guide", instructions="Be brief.")
print(VoiceApp(agent, stt="deepgram/nova-99").check())
print(VoiceApp(agent, stt="deepgrm/nova-2").check())
PY
```

Nothing connects to a provider here, so `x` is enough of a key. Why does EasyCat accept
the first `stt` and refuse the second?

## 2. Give STT something hard

Run `openai --partials` and `deepgram-stt --partials`. Say each of these twice to both:

- your surname, spelled and unspelled;
- "fifteen, not fifty";
- a postcode or an order number;
- one name from your own product.

Count the finals that would have sent your agent the wrong way. Did any partial say
something the final took back?

## 3. Change only the voice

Run `openai --voice alloy`, then `openai --voice nova`, then `elevenlabs-voice`. Have
each one read out a date, a price, and a phone number. Which voice would you choose for
a two-minute call, and which reads numbers best? They may not be the same one.

## 4. Settle an argument with numbers

Record ten turns with `openai --record runs` and ten with `deepgram-stt --record runs`.
Run `uv run easycat latency` on both files. Before you look, predict which columns can
differ, given that the agent and the voice are the same.

## Self-check

- Exercise 1: provider names are EasyCat's own list. Model names belong to the provider,
  so only the provider can reject one, once a call has started.
- Exercise 2: one wrong word matters if it is the word the agent acts on. A transcript
  can be 95 percent right and still useless.
- Exercise 4: `vad->stt` measures the STT and may differ. `stt->req` may move too,
  because the time EasyCat waits is counted from the pause and not from the transcript.
  `req->token` and `token->tts` should differ only by chance, unless the two transcripts
  said different things.
