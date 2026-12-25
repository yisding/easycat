# $PROJECT_NAME

A phone agent on the OpenAI Agents SDK that answers calls to a Twilio number.

## Run it

```bash
uv sync
cp .env.example .env            # then put your keys in it
uv run easycat doctor           # says what is still missing
uv run easycat serve agent.py twilio
```

## Connect a phone number

EasyCat listens on two ports, and Twilio has to reach both. On your own machine a tunnel such as ngrok or
cloudflared gives each one a public address.

| Port | Twilio uses it for | Where its public address goes |
|---|---|---|
| 8000 | the webhook of a call | the voice webhook of your number in the Twilio console: `https://.../twiml` |
| 8766 | the sound of the call | `TWILIO_STREAM_URL` in `.env`: `wss://...` |

Then call the number, and ask the agent to take a message to see it use its tool.

EasyCat checks the signature of each webhook and gives each call a token that works once, so only Twilio
gets in. If the check fails behind a proxy, Twilio signed another address than the one EasyCat sees. Set
`TWILIO_PUBLIC_TWIML_URL` to the webhook address as Twilio knows it. `TRUST_PROXY_HEADERS=true` is the
other way: use it only if your proxy overwrites the `X-Forwarded-*` headers.

The tokens are kept in memory, so run one process, or send the webhook and the sound of a call to the
same one.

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
