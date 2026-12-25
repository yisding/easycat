# $PROJECT_NAME

A package that adds a speech recognizer to EasyCat, and an app to try it with. `custom_stt.py` works as it is,
without a key or a network, so you can replace it step by step.

## Try it

```bash
uv sync
uv run pytest                   # needs nothing else
cp .env.example .env            # then put your OPENAI_API_KEY in it, for the rest of the bot
uv run easycat doctor           # says what is still missing
uv run easycat serve agent.py local
```

## Make it yours

- Replace the parts marked `LIVE TODO` in `custom_stt.py` with calls to your service. Add its key to the
  config, to `register_stt_provider(env_var=...)` and to `.env.example`, and `doctor` checks it too.
- Test the real service in a class marked `integration_live`. `uv run pytest` leaves it out;
  `uv run pytest -m integration_live` runs it.
- `STTProviderContractSuite` in `tests/test_custom_stt.py` checks what EasyCat needs from a speech recognizer.
  Keep it green.
- `register()` gives the class its name. The entry point in `pyproject.toml` calls it, so
  `VoiceApp(agent, stt="scripted")` works in every app that installs this package. Change the name in both.

The guide is <https://yisding.github.io/easycat/extending/stt/>.

## More

- [EasyCat's documentation](https://yisding.github.io/easycat/) has every setting and provider.
- `AGENTS.md` is for the coding agent that helps you here.
- EasyCat is not on PyPI yet, so `[tool.uv.sources]` in `pyproject.toml` says where it comes from.
  On another machine a path does not work: use a Git address, as `easycat init --easycat-git URL`
  writes it.
