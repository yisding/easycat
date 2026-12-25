# VoiceApp

`VoiceApp` describes a voice bot. Making one needs no key and no network, and one app can serve any number of
callers. Each caller gets a [session](session.md) of their own.

```python
from easycat import VoiceApp

app = VoiceApp(agent, stt="deepgram/nova-3", greeting="Hi! How can I help?")
app.run("browser")
```

Words, options and provider names are checked. A typo gets an answer that lists the right ones.

## Where it runs

`app.run(where)` takes a word, and the settings of that place after it:

| Word | What people get | Install | Settings |
|---|---|---|---|
| `"local"` (default) | your microphone and speakers | `quickstart` | `LocalTransportConfig` |
| `"text"` | a chat in the terminal, without audio | an agent extra | |
| `"browser"` | a web page that talks to the bot, on port 8080 | `browser` | `BrowserServerConfig` |
| `"websocket"` | a server for a client of your own, on port 8765 | | `WebSocketServerConfig` |
| `"webtransport"` | the same over HTTP/3, on port 4433 | `webtransport` | `WebTransportServerConfig` |
| `"twilio"`, `"telnyx"` | a [phone number](telephony.md) | `twilio`, `telnyx` | `TwilioServerConfig`, `TelnyxServerConfig` |

`app.run("browser", port=9000)` is short for `app.run(BrowserServerConfig(port=9000))`. The server settings are in
`easycat.server` and `LocalTransportConfig` is in `easycat.transports`. Every server takes `host`, `port`,
`serve_token` and `max_sessions`. [Production servers](../deployment/production-servers.md) has the rest.

| Method | What it does |
|---|---|
| `app.run(where, ...)` | Runs until the conversation is over, or until Ctrl+C. |
| `await app.serve(where, stop=event, ...)` | The same in an event loop that is already running. It handles no signals and prints no banner. Set the `asyncio.Event` to end it. |
| `app.session(where)` | Makes one [session](session.md) that has not started, for `"local"`, `"text"` or a transport of yours. |
| `app.check(where, ...)` | Says what is missing to run there, and opens nothing. `print()` it, or use `.ok`, `.problems` and `.warnings`. |
| `app.replace(stt="openai")` | A copy with some settings changed. |

`run` and `serve` also take:

- `per_session=function` — runs once for each caller, before the conversation, as `function(app, transport)`.
  Return `app.replace(...)` to change the bot for this caller, or make the session with
  `app.session(transport)`, subscribe to its events, and return it. It may be `async`.
- `feedback="off"` — do not print what is said. The default prints it when you are watching a terminal.
- `dev=True` — open the [debugger](../observability.md) in a browser. `EASYCAT_DEV=1` does the same.

## Settings

Only `agent` is required.

| Setting | Default | What it is |
|---|---|---|
| `agent` | | The part that answers: an agent of the OpenAI Agents SDK, PydanticAI, LangChain, LangGraph or LlamaIndex, a [bridge](../extending/agent-bridge.md#the-bridges-that-easycat-has) from `easycat.agents`, or an object of yours with `async def run(self, text)` or `on_user_turn`. |
| `stt` | `"openai-realtime"` | Speech to text. Also `"openai"`, `"deepgram"`, `"elevenlabs"` and `"cartesia"`, with a model after a slash if you like. |
| `tts` | `"openai"` | Text to speech. Also `"deepgram"`, `"elevenlabs"` and `"cartesia"`. |
| `vad` | the best one installed | Notices that the caller speaks. `VADConfig` has `backend`, `min_speech_duration_ms`, `min_silence_duration_ms` and `sensitivity`. |
| `noise_reduction` | `False` | `True`, or a `NoiseReducerConfig`. Without the `rnnoise` extra, `True` changes nothing and logs a warning. |
| `echo_cancellation` | `None` | `None` cancels echo on `"local"` and `"browser"`, if the `aec` extra is installed. `True`, `False` or an `EchoCancellationConfig` decides it yourself. |
| `greeting` | `None` | What the bot says first. On a phone, it waits until the call is answered. |
| `turn_taking` | `TurnTakingConfig()` | When a turn ends, with `end_of_turn_silence_ms`, `punctuated_end_of_turn_silence_ms`, `pre_roll_ms`, and `mode=TurnMode.PUSH_TO_TALK`. |
| `smart_turn` | `None` | Judge from the voice whether a pause ends the turn. `None` does that on `"local"` only. `SmartTurnConfig(threshold=0.4)` ends turns more easily than the usual 0.5. |
| `timeouts` | `TimeoutConfig()` | `stt_timeout` 10 s, `agent_timeout` 30 s with its tool calls, `tts_first_byte_timeout` 5 s. |
| `strip_markdown` | `False` | Take Markdown out of the answer, so that the bot does not read asterisks aloud. |
| `output_processors` | `()` | Change the text before it is spoken. `easycat.text` has pauses and pronunciations. |
| `on_agent_failure` | `None` | What to say when the agent fails: a sentence, or a function that gets the exception. Otherwise the bot is silent. |
| `mcp_servers` | `()` | Addresses of [MCP servers](#mcp-servers) whose tools the agent may use. |
| `agent_runner` | `None` | `AgentRunnerConfig` from `easycat.agents`: a `timeout` for the agent alone, and `preemptive_generation`, which starts an agent with `run(text)` before the turn has surely ended, and cancels it if the caller goes on. Use it only if a cancelled run does no harm. |
| `session_actions` | `None` | `SessionActions`, the class itself, lets tools [end or transfer the call](../using-easycat/05-agent-bridges/README.md#give-the-tools-the-session-actions). |
| `action_executors` | `()` | Carry out actions that you defined yourself. All callers of a server use the same objects, so make one that keeps the state of a call in `per_session`. |
| `telephony` | `None` | `TelephonyConfig`: key presses, calls that the bot places, a do-not-call list. See [Phone calls](telephony.md). |
| `debug` | `"light"` | What to record of each conversation: `"off"`, `"light"` in memory, `"full"` on disk, or a [`DebugConfig`](#debugconfig). |
| `record_to` | `None` | Write a debug bundle of each conversation to this directory when it ends. |
| `warmup` | `True` | Connect to the providers before the conversation, so that the first answer is fast. |

`stt`, `tts`, `vad`, `noise_reduction` and `echo_cancellation` take a name, a config such as
`ElevenLabsTTSConfig(voice="...")` from `easycat.tts`, or a provider that you built. A name or config without a key
reads `OPENAI_API_KEY`, `DEEPGRAM_API_KEY`, `ELEVENLABS_API_KEY` or `CARTESIA_API_KEY`. Chapter 2 of the tutorial
[compares the providers](../using-easycat/02-providers-and-voices/README.md), and the
[extending guides](../extending/README.md) show how to add your own.

### One bot, many callers

A server makes the parts of each conversation from names, configs, classes and functions. An object that remembers
one conversation cannot be shared, so EasyCat refuses it when the server starts, and tells you what to pass
instead. That is usually the class, or a function that makes the object:

```python
app = VoiceApp(ReceptionDesk, session_actions=SessionActions)  # both are made once per caller
```

An agent object of the frameworks named above is fine. EasyCat keeps its history outside it.

### DebugConfig

`debug="full"` is short for `debug=DebugConfig(level="full")`. The other settings are:

| Setting | Default | What it is |
|---|---|---|
| `level` | `"light"` | `"off"`, `"light"` or `"full"`. |
| `data_dir` | `EASYCAT_DATA_DIR`, or `.easycat` | Where recordings go. |
| `journal_capacity` | 10,000 | How many records `"light"` keeps. The oldest go first. |
| `redaction` | `"secrets"` | `"pii"` also removes what was said, prompts, phone numbers, addresses and home paths. |
| `retention` | `"archive"` | What happens to old `"full"` recordings [beyond the limits](../observability.md#files-and-space). `"delete"` deletes them. |
| `capture_audio` | `True` | `False` keeps the words and no sound. A function is asked for every piece of audio, for callers who may say no. |
| `capture_aec_reference` | `False` | Also record what the echo canceller hears from the bot. `EASYCAT_CAPTURE_AEC_REFERENCE` wins over it. |
| `emergency_export` | `False` | Try to write a bundle when the program dies. `EASYCAT_EMERGENCY_EXPORT=1` turns it on too. |
| `slow_handler_threshold_s` | 0.005 | Warn about an event handler that blocks for longer. `None` never warns. |
| `handler_error_policy` | `"continue"` | `"raise"` lets the error of an event handler reach the code that sent the event. |

## MCP servers

`mcp_servers=["https://tools.example.com/mcp"]` gives the agent the tools of an MCP server, on top of any that it
has already. The list is the same for the whole session.

| Address | Connection |
|---|---|
| `stdio://npx -y my-server --root /data` | Runs the command and talks to it over stdin and stdout. Shell quoting works. Pipes and variables do not. |
| `https://tools.example.com/mcp`, `http://...` | Streamable HTTP. |
| `sse://localhost:4000/sse` | The older HTTP and SSE transport. It uses HTTP for this machine and HTTPS for others; write `sse://http://tools:4000/sse` for plain HTTP elsewhere. PydanticAI wants the `http://` or `https://` address of the SSE endpoint instead. |

Agents of the OpenAI Agents SDK and PydanticAI use the list. A workflow of your own finds it in
`recorder.context.mcp_servers`, if its `on_user_turn` takes a `recorder`. LangChain, LangGraph, LlamaIndex and
remote agents ignore it: give those their tools in the framework. So does a `PydanticAIBridge` with `toolsets=`.

With the OpenAI Agents SDK, EasyCat connects when a voice session starts, or in the first turn of a text session, and
closes the servers when the session stops. A `stdio` command therefore runs once per session. A turn waits for a
server that is still connecting, within `agent_timeout`. If it does not connect, the turn fails with a
`BridgeConfigurationError` that names it, and the next turn tries again. A server that stops later is not opened
again in that session. After a handoff, the new agent has only its own servers until the next turn.

An address has no room for headers, variables or filters. When a server needs them, or when many sessions should
share one connection, build the framework's own server object and put it on the agent. You then connect and close it:

```python
from agents import Agent
from agents.mcp import MCPServerStreamableHttp

from easycat import VoiceApp


async def main() -> None:
    headers = {"Authorization": f"Bearer {token}"}
    async with MCPServerStreamableHttp(params={"url": url, "headers": headers}) as orders:
        await VoiceApp(Agent(name="Support", mcp_servers=[orders])).serve("browser")
```

## Imports

`from easycat import ...` has the app, its settings, and little else:

- `VoiceApp`
- `Session`
- `SessionManager`
- `SessionActions`
- `TurnTakingConfig`
- `TurnMode`
- `VADConfig`
- `SmartTurnConfig`
- `TimeoutConfig`
- `TelephonyConfig`
- `DebugConfig`
- `AudioChunk`
- `AudioFormat`
- `RunBundle`
- `EasyCatError`
- `require_env`

Everything else comes from the module that owns it:

| Module | What it has |
|---|---|
| `easycat.events` | Every [event](events.md), such as `STTFinal` and `AgentFinal`. |
| `easycat.stt`, `easycat.tts`, `easycat.vad` | The provider configs, `create_stt` and its like, and the functions that register a provider of yours. |
| `easycat.audio` | `PCM16_MONO_16K` and other formats, `NoiseReducerConfig`, `EchoCancellationConfig`. |
| `easycat.text` | The output processors. |
| `easycat.agents` | The bridges to the agent frameworks, and `AgentRunnerConfig`. |
| `easycat.server` | The server settings, and what a server of your own needs. |
| `easycat.transports` | The connections, such as `WebSocketTransport` and `TwilioConnectionTransport`. |
| `easycat.telephony` | Outbound calls, key tones, voicemail and phone menus. |
| `easycat.providers` | The protocols that a provider of yours implements. |
| `easycat.recipes` | `speak` and `transcribe_file`, for one call without a conversation. |
| `easycat.testing` | Scripted callers, checks and contract suites. See [Testing](../testing-and-evals.md). |
| `easycat.journal`, `easycat.bundles` | Reading what a session recorded. |
| `easycat.errors` | `EasyConfigError`, for a wrong setting, and the [error codes](error-codes.md). |

Everything that EasyCat itself reports is an `EasyCatError`. A name that starts with an underscore can change at any
time.
