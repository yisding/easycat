# Chapter 1 Exercises

Exercises 1 and 4 need no key.

## 1. Predict the table

Before you run it, write down for each mode who removes the bot's echo and whether smart
turn is on. Then check:

```bash
uv run python docs/using-easycat/01-runtime-modes/main.py inspect
```

For each row you got wrong, say what a caller would notice.

## 2. Same agent, two places

Run `local`, then `browser`. In each, ask "What time is it in Tokyo?" and then say "I
was wondering if…" and trail off. For which of the two sentences do you expect the modes
to differ?

## 3. Sound like a phone

Say these to the bot in `local` mode and read the `You:` line each time: "fifteen, not
fifty", a surname, and "F six S". Now think of the same words with everything above
3,400 Hz removed. Which one would you never accept without reading it back?

## 4. Meet the guard

```bash
uv run python - <<'PY'
from agents import Agent
from easycat import VoiceApp

app = VoiceApp(agent=Agent(name="guide", instructions="Be brief."), host="0.0.0.0")
app.run("browser")
PY
```

Read the error. It names an unsafe option that would silence it. Leave that alone: what
could a stranger do with an open voice server?

## Self-check

- Exercise 2: the complete question. `local` should usually answer it sooner, because
  smart turn can hear that it is finished. Browser mode waits 0.5 seconds, or 0.2 if the
  transcript arrives with a question mark. When you trail off, both modes wait about
  half a second.
- Exercise 3: anything where one letter or digit changes the meaning. "Fifteen" and
  "fifty" differ mostly in stress and one consonant.
- Exercise 4: they could hold conversations at your expense, and use every tool your
  agent has.
- `browser`, `websocket`, `twilio`, and `telnyx` each start a fresh session per
  connection. Only `local` has a single one.
