"""Static downstream contract for the ways to describe and run a ``VoiceApp``."""

import asyncio
from dataclasses import dataclass
from typing import Any, Literal

from easycat import (
    DebugConfig,
    Session,
    SessionActions,
    SmartTurnConfig,
    TelephonyConfig,
    TimeoutConfig,
    TurnTakingConfig,
    VADConfig,
    VoiceApp,
)
from easycat.agents import AgentRunnerConfig
from easycat.audio import EchoCancellationConfig, NoiseReducerConfig
from easycat.providers import Transport
from easycat.server import (
    BrowserServerConfig,
    TelnyxServerConfig,
    TwilioServerConfig,
    WebSocketServerConfig,
    WebTransportServerConfig,
)
from easycat.stt import DeepgramSTTConfig
from easycat.text import MarkdownStripProcessor
from easycat.transports import LocalTransportConfig
from easycat.tts import ElevenLabsTTSConfig

Place = Literal["local", "text", "browser", "websocket", "webtransport", "twilio", "telnyx"]


@dataclass
class ThirdPartyConfig:
    """A config that an extension registers with EasyCat's provider catalogs."""


def describe(agent: Any) -> list[VoiceApp]:
    every_setting = VoiceApp(
        agent,
        stt=DeepgramSTTConfig(model="nova-2"),
        tts=ElevenLabsTTSConfig(),
        vad=VADConfig(backend="silero"),
        noise_reduction=NoiseReducerConfig(),
        echo_cancellation=EchoCancellationConfig(enabled=True),
        greeting="Hi!",
        turn_taking=TurnTakingConfig(end_of_turn_silence_ms=700),
        smart_turn=SmartTurnConfig(),
        timeouts=TimeoutConfig(agent_timeout=10),
        strip_markdown=True,
        output_processors=[MarkdownStripProcessor()],
        on_agent_failure=lambda error: f"Sorry: {error}",
        mcp_servers=["https://example.test/mcp"],
        agent_runner=AgentRunnerConfig(),
        session_actions=SessionActions,
        telephony=TelephonyConfig(),
        debug=DebugConfig(level="full"),
        record_to="recordings",
        warmup=False,
    )
    by_name = VoiceApp(agent=agent, stt="deepgram/nova-2", tts="openai", vad="silero")
    with_an_extension = VoiceApp(
        agent,
        stt=ThirdPartyConfig(),
        tts=ThirdPartyConfig(),
        vad=ThirdPartyConfig(),
        debug=DebugConfig(capture_audio=lambda: True, handler_error_policy="raise"),
    )
    return [
        every_setting,
        with_an_extension,
        by_name,
        by_name.replace(greeting="Hello!", debug="off"),
    ]


def run_everywhere(app: VoiceApp, place: Place) -> None:
    app.run()
    app.run("local", input_device=1)
    app.run("text")
    app.run("browser", host="0.0.0.0", port=9000, serve_token="secret", dev=True)
    app.run(LocalTransportConfig(input_device=1))
    app.run(BrowserServerConfig(port=9000), feedback="off")
    app.run(WebSocketServerConfig(max_sessions=20))
    app.run(WebTransportServerConfig(certfile="cert.pem", keyfile="key.pem"))
    app.run(TwilioServerConfig(stream_url="wss://example.test/media"))
    app.run(TelnyxServerConfig.from_env(webhook_path="/telnyx"))
    app.run(place)


async def run_in_a_running_loop(app: VoiceApp) -> None:
    def greet_by_name(app: VoiceApp, transport: Transport) -> VoiceApp:
        return app.replace(greeting="Hi Ann!")

    async def watch(app: VoiceApp, transport: Transport) -> Session:
        return app.session(transport)

    stop = asyncio.Event()
    await app.serve("browser", per_session=greet_by_name, stop=stop)
    await app.serve("twilio", per_session=watch)


async def talk(app: VoiceApp, transport: Transport) -> str:
    check = app.check("browser", port=9000)
    if not check.ok:
        check.raise_for_problems()
    await app.session(transport, session_id="call-1").run()
    await app.session("local").run()
    async with app.session("text") as chat:
        return await chat.send_text("Hello!")
