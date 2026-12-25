# EasyCat

EasyCat gives your agent a voice. You bring an agent, and EasyCat listens to the caller, decides when they have
finished, speaks the answer, and stops when they interrupt. The same bot runs on your laptop, in a web page and on a
phone number.

```python
from agents import Agent

from easycat import VoiceApp

app = VoiceApp(Agent(name="Assistant", instructions="Answer in one or two short sentences."))

if __name__ == "__main__":
    app.run()
```

It works with agents of the OpenAI Agents SDK, PydanticAI, LangChain, LangGraph and LlamaIndex, and with any Python
class that has `async def run(self, text)`. OpenAI does the listening and speaking until you choose Deepgram,
ElevenLabs or Cartesia.

## Try it without a key

You need [uv](https://docs.astral.sh/uv/), which also installs Python for you. EasyCat is not on PyPI yet, so start
from the repository:

```bash
git clone https://github.com/yisding/easycat.git
cd easycat
uv sync --group dev
uv run easycat demo
```

```text
Running one scripted turn through the full audio pipeline — no API keys.
you (scripted): Hello, EasyCat!
bot: You said: Hello, EasyCat! That was one scripted turn — no API keys.

Recorded in .easycat/recordings/demo-session-....zip
See where the time went: easycat show .easycat/recordings/demo-session-....zip
```

## Talk to your bot

Install the parts for a voice bot, and save the program above as `bot.py`:

```bash
uv sync --extra quickstart --group dev
export OPENAI_API_KEY=...
uv run easycat doctor
```

`doctor` says what is still missing. From here on, OpenAI charges you for what you use. Start by typing to the bot,
because that needs no microphone:

```bash
uv run easycat serve bot.py text
```

**On your laptop.** Put on headphones, and say hello. On Linux and macOS, install
[PortAudio](docs/install.md#portaudio) first.

```bash
uv run easycat serve bot.py local
```

**In a web page.** This serves a page with a Start button at <http://localhost:8080>:

```bash
uv sync --extra quickstart --extra browser --group dev
uv run easycat serve bot.py browser
```

**On a phone number.** [Phone calls](docs/reference/telephony.md) takes you through the console of Twilio or Telnyx:

```bash
uv sync --extra quickstart --extra twilio --group dev
uv run easycat serve bot.py twilio
```

In your program, the same word goes into `app.run("browser")`. `print(app.check("twilio"))` lists what a place needs.

## Change how it behaves

Everything about the bot is a setting of the app:

```python
from easycat import TurnTakingConfig, VoiceApp

app = VoiceApp(
    agent,
    greeting="Hi! How can I help?",
    stt="deepgram/nova-3",
    tts="elevenlabs",
    turn_taking=TurnTakingConfig(end_of_turn_silence_ms=700),
    debug="full",  # record each conversation, for `easycat list` and `easycat show`
)
```

`uv run easycat init my-agent` starts a project of your own, with tests that need no key.

## Where to go next

- [Use EasyCat feature by feature](docs/using-easycat/README.md): a course that starts from this bot. It also explains
  the [words](docs/using-easycat/README.md#words-you-will-meet), such as VAD and barge-in.
- [From symptom to setting](docs/using-easycat/03-conversation-controls/README.md#from-symptom-to-setting): it cuts
  people off, it answers late, it hears itself.
- [VoiceApp](docs/reference/voice-app.md): every setting, and every place where a bot can run.
- [Voice pipelines from scratch](docs/teaching/README.md): how all of this works inside.
- [All documentation](docs/README.md), [examples](examples/README.md), and [how to
  contribute](CONTRIBUTING.md).

EasyCat has the [BSD 2-Clause license](LICENSE). Report a security problem as [SECURITY.md](SECURITY.md) says.
