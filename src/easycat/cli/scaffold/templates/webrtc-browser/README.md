# $PROJECT_NAME

A voice agent on the OpenAI Agents SDK that people talk to in the browser.

## Run it

```bash
uv sync
cp .env.example .env            # then put your OPENAI_API_KEY in it
uv run easycat doctor           # says what is still missing
uv run easycat serve agent.py browser
```

Open <http://localhost:8080>, allow the microphone and speak. Ask for the time to see the agent use
its tool. Ctrl+C stops it.

## Let others in

- Put a long random `EASYCAT_SERVE_TOKEN` in `.env` and add `--host 0.0.0.0`. EasyCat refuses to
  listen for other machines without a token.
- A browser gives the microphone only to `localhost` and to `https://` pages, so put a proxy with a
  certificate in front.
- Some firewalls block direct audio. A TURN server gets through: see `.env.example`.

## Change it

- **What it says and does:** the instructions and tools of `agent` in `agent.py`. A tool is a plain
  function in `tools.py`, wrapped in `function_tool`.
- **How it hears and speaks:** `VoiceApp(agent, stt="deepgram/flux", tts="elevenlabs")`. Put the key
  of each provider in `.env`; `doctor` names the variable.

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
