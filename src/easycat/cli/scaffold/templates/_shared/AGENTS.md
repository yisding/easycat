# Working on $PROJECT_NAME

A voice bot on [EasyCat](https://yisding.github.io/easycat/). `agent.py` makes the agent and the
`VoiceApp`, which holds every setting. Importing it starts nothing; keep it that way, because the
tests and `easycat` import it. Tools are plain functions, so that a test can call them.

```bash
uv sync                                # install
uv run easycat doctor                  # what is missing: keys, extras, network (--json for a program)
$RUN_COMMAND
uv run pytest                          # offline tests: no key, network or microphone
uv run ruff check .                    # lint; --fix repairs what it can
```

## Testing more

`easycat.testing` has what `tests/test_agent.py` uses, and more:

- `run_text_turn(app, "...")` and `run_text_turns(app, ["...", "..."])` run turns and return a
  `TurnResult` each. They take the app, or an agent such as the scripted one in the tests. With the
  real agent they call its model.
- `run_scripted_audio_turn(app)` runs a spoken turn with scripted speech in place of the providers.
- `assert_turn_completed`, `assert_no_error`, `assert_regex`, `assert_exact_match` and
  `assert_tool_called` check what happened in a turn. They also work on a recording that
  `load_bundle(path)` opened.
- `assert_latency(results, max_ms=...)` limits the time of a turn at a percentile.
- `assert_llm_judge(result, ...)` lets a model judge a reply. It needs an API key, or your own `judge=`.

A scripted agent cannot show which tool the model picks. For that, run a turn with the real agent and
use `assert_tool_called`.

## Rules

- Keep keys in `.env`, which git ignores. Add the name of each new one to `.env.example`.
- `uv run easycat explain CODE` explains an error such as `EASYCAT_E203`.
- `uv run easycat explain json-schema` describes the output of every `--json` option.
