# $PROJECT_NAME

A package that adds a voice activity detector to EasyCat, and an app to try it with. `custom_vad.py` works as it is,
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

- Put your detector in `EnergyVAD.process`, and its settings in `EnergyVADConfig`.
- `VADProviderContractSuite` in `tests/test_custom_vad.py` checks what EasyCat needs from a voice activity detector.
  Keep it green.
- `register()` gives the class its name. The entry point in `pyproject.toml` calls it, so
  `VoiceApp(agent, vad="energy")` works in every app that installs this package. Change the name in both.

The guide is <https://yisding.github.io/easycat/extending/vad/>.

## More

- [EasyCat's documentation](https://yisding.github.io/easycat/) has every setting and provider.
- `AGENTS.md` is for the coding agent that helps you here.
- EasyCat is not on PyPI yet, so `[tool.uv.sources]` in `pyproject.toml` says where it comes from.
  On another machine a path does not work: use a Git address, as `easycat init --easycat-git URL`
  writes it.
