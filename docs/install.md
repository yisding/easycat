# Installation

The [README](../README.md) has the shortest way to a talking bot. This page is for the rest: an application of your
own, a smaller install, and each optional part.

## In this repository

[uv](https://docs.astral.sh/uv/) installs Python and everything else:

```bash
uv sync --group dev          # enough for `uv run easycat demo`, which needs no key
uv sync --extra quickstart --group dev
```

`uv sync` installs exactly what you name and removes the rest. To add a part, name the others again:
`uv sync --extra quickstart --extra browser --group dev`.

The `quickstart` extra is everything for a bot on your laptop: sound, the OpenAI providers, the OpenAI Agents SDK,
voice detection, smart turn and echo cancellation.

### PortAudio

The microphone and speakers need the PortAudio library on Linux and macOS:

```bash
sudo apt-get install -y libportaudio2   # Debian and Ubuntu
brew install portaudio                  # macOS
```

### Keys

Copy `.env.example` to `.env` and fill in the keys that you need. `easycat doctor` and `easycat serve` read that file
from the current directory. Your own scripts get it from uv: `uv run --env-file .env python bot.py`.

```bash
test -e .env || cp .env.example .env
uv run easycat doctor
```

`doctor` looks for the extras, the keys, the sound card and the network. A row about the network does not say that a
key is right. Only a real request can tell.

## In an application of your own

EasyCat is not on PyPI yet. `easycat init` makes a project that installs it from Git, with a bot and tests:

```bash
uv run easycat init my-agent --easycat-git https://github.com/yisding/easycat.git --easycat-git-rev <commit-sha>
```

Without `--easycat-git`, the project uses the checkout that you ran the command from, so it installs on your machine
only. `uv run easycat init --list-templates` shows what else it can make.

To add EasyCat to a project that exists, put this into its `pyproject.toml`, with the commit that you want:

```toml
[project]
dependencies = ["easycat[quickstart]"]

[tool.uv.sources]
easycat = { git = "https://github.com/yisding/easycat.git", rev = "<commit-sha>" }
```

Python 3.11 to 3.15 work. The library behind the voice detection, onnxruntime, has no package for Python 3.15 yet, so
use 3.14 or older for `quickstart`, `silero-vad`, `smart-turn`, `ten-vad`, `funasr-vad` and `all`. For a new project:
`uv init --python 3.13`.

## Every extra

A voice bot needs four things: a place to run, the speech providers, an agent framework, and voice detection.
`quickstart` has one of each. On a server you can leave out the sound card:

```bash
uv sync --extra openai --extra openai-agents --extra silero-vad --extra twilio --group dev
```

| Extra | What it adds |
|---|---|
| `quickstart` | `local`, `openai`, `openai-agents`, `silero-vad`, `smart-turn` and `aec` together |
| **Places** | A WebSocket server needs none of them. |
| `local` | the microphone and speakers of this machine, with [PortAudio](#portaudio) |
| `browser` | a web page over WebRTC |
| `webtransport` | a web page over HTTP/3 |
| `twilio`, `telnyx` | [phone calls](reference/telephony.md) |
| **Speech** | Deepgram, ElevenLabs and Cartesia need no extra, only their key. |
| `openai` | OpenAI speech to text and text to speech |
| **Agents** | An agent class of your own needs none of them. |
| `openai-agents` | the OpenAI Agents SDK |
| `pydantic-ai`, `pydantic-ai-v2` | PydanticAI 1 or 2. Choose one. |
| `langchain`, `langchain-v0` | LangChain 1 or 0.3, with `langchain-openai`. Choose one. |
| `langgraph` | LangGraph. Not together with `langchain-v0`. |
| `llama-agents` | LlamaIndex Workflows and LlamaAgents |
| **Hearing** | Every bot needs one voice detector, unless its [speech-to-text provider ends the turns](using-easycat/02-providers-and-voices/README.md#choosing-an-stt). |
| `silero-vad` | voice detection with a model that comes with EasyCat |
| `funasr-vad`, `ten-vad` | other detectors. TEN VAD has a [license](https://github.com/TEN-framework/ten-vad) with conditions, so `all` leaves it out. |
| `smart-turn` | judges from the voice whether a pause ends the turn |
| `aec` | echo cancellation, for people without headphones |
| `rnnoise` | noise reduction |
| **Tools** | |
| `debugger` | the [debugger](observability.md) in your browser |
| `all` | everything except `ten-vad`, `langchain-v0` and the two for PydanticAI |

In a project of your own, `uv add "easycat[quickstart,browser]"` does the same as `uv sync --extra` here.
