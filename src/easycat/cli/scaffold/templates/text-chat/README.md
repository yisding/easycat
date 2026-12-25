# $PROJECT_NAME

An agent on the OpenAI Agents SDK that you chat with in the terminal. Use it to work on what the
agent says; it needs no microphone and no speech provider.

## Run it

```bash
uv sync
cp .env.example .env            # then put your OPENAI_API_KEY in it
uv run easycat doctor           # says what is still missing
uv run easycat serve agent.py text
```

Type a message and press Enter. Ctrl+D or Ctrl+C ends the chat.

## Change it

- **What it says and does:** the instructions of `agent` in `agent.py`.
- **Give it a voice:** the same app runs in the browser.

  ```bash
  uv add 'easycat[browser,silero-vad,aec]'
  uv run easycat serve agent.py browser
  ```

## See what happened

`VoiceApp(agent, debug="full")` keeps a recording of each conversation in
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
