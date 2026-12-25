# Examples

Each file is a complete program that does one thing. Its first lines say how to install what it needs and
how to run it. They all describe a bot with
[`VoiceApp`](../docs/using-easycat/00-first-voice-app/).

New here? Start with [voice_app.py](voice_app.py):

```bash
uv sync --extra quickstart --extra browser --group dev
export OPENAI_API_KEY="..."
uv run easycat doctor
uv run python examples/voice_app.py
```

To keep your keys in a `.env` file instead, put `--env-file .env` after `uv run`. `doctor` reads that file by itself.

| Example | What it shows |
| --- | --- |
| [journal_demo.py](journal_demo.py) | What EasyCat records of a conversation. Needs no key and no microphone. |
| [voice_app.py](voice_app.py) | One bot for a web page, your microphone, a phone number or your own client. |

**Your agent framework.** `voice_app.py` uses the OpenAI Agents SDK.

| Example | What it shows |
| --- | --- |
| [langchain_voice.py](langchain_voice.py) | A LangChain chain with a voice. |
| [langgraph_voice.py](langgraph_voice.py) | A LangGraph agent with tools. One of them ends the call. |

**Your own client or server**

| Example | What it shows |
| --- | --- |
| [ws_server.py](ws_server.py) | A WebSocket server for your own client. The Docker image runs it. [ws_browser_client.html](ws_browser_client.html) is a client in one file. |
| [webrtc_server.py](webrtc_server.py) | A web page on a server of your own. [ec2_webrtc/](ec2_webrtc/) installs it on EC2 with a TURN server. |
| [webtransport_server.py](webtransport_server.py) | Browsers over HTTP/3, with the client [webtransport_browser_client.html](webtransport_browser_client.html). |
| [ws_supervisor_server.py](ws_supervisor_server.py) | A second person who listens to a call, with the client [ws_supervisor_client.html](ws_supervisor_client.html). |

**Phone calls.** `app.run("twilio")` and `app.run("telnyx")` answer calls without any of this code.

| Example | What it shows |
| --- | --- |
| [twilio_app.py](twilio_app.py) | A FastAPI app that answers Twilio calls and places them. |
| [telnyx_app.py](telnyx_app.py) | The same with Telnyx. |

**Your own parts**

| Example | What it shows |
| --- | --- |
| [custom_stt_provider.py](custom_stt_provider.py) | A speech-to-text provider that you write. |
| [custom_transport.py](custom_transport.py) | A transport that you write, to connect the bot to its caller. |

To try another speech provider you need no example: `VoiceApp(agent, stt="deepgram/nova-3", tts="elevenlabs")`.
[Providers and voices](../docs/using-easycat/02-providers-and-voices/) lists them all.

To start a project of your own, run `uv run easycat init my-agent`. It makes a bot with tests.
`uv run easycat init --list-templates` lists what else it can make.

After a change to an example, run `uv run pytest tests/examples`.
