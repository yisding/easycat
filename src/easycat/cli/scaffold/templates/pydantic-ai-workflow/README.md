# $PROJECT_NAME

A voice workflow: it sends each turn to one of two PydanticAI agents. It listens to your microphone
and answers through your speaker.

## Run it

```bash
uv sync
cp .env.example .env            # then put your OPENAI_API_KEY in it
uv run easycat doctor           # says what is still missing
uv run easycat serve agent.py local
```

Speak, then pause. Ask about an invoice, then about your audio setup, and two different agents answer.
Ctrl+C stops it. With `text` in place of `local` it is a chat in the terminal, with no microphone.

## Change it

- **Who answers:** `pick_specialist` in `tools.py`, a plain function that you can test.
- **What they say:** the agents in `SupportWorkflow` in `agent.py`. Any class with
  `async def on_user_turn(self, text)` works. `VoiceApp` gets the class, so each conversation has a
  workflow of its own.
- **How it hears and speaks:** `VoiceApp(SupportWorkflow, stt="deepgram/flux", tts="elevenlabs")`. Put
  the key of each provider in `.env`; `doctor` names the variable.

## See what happened

`VoiceApp(SupportWorkflow, debug="full")` keeps a recording of each conversation in
`.easycat/journals/`. Then:

```bash
uv run easycat list             # the recordings
uv run easycat show PATH        # what was said, and how long each step took
uv run easycat debug PATH       # the same in the browser
```

A recording holds what people said. `.gitignore` keeps it out of git; `easycat export` makes a copy
without the words.

## More

- `uv run pytest` runs the tests in `tests/`. They need no key, network or microphone.
- [EasyCat's documentation](https://yisding.github.io/easycat/) has every setting and provider.
- `AGENTS.md` is for the coding agent that helps you here.
- EasyCat is not on PyPI yet, so `[tool.uv.sources]` in `pyproject.toml` says where it comes from.
  On another machine a path does not work: use a Git address, as `easycat init --easycat-git URL`
  writes it.
