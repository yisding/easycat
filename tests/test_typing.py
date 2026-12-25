"""What an editor and a type checker see of EasyCat, in a program that uses it."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

# A type checker reads every installed SDK the first time, which can take half a minute.
pytestmark = pytest.mark.timeout(190)

CORRECT = """
from easycat import (
    DebugConfig, Session, SessionActions, SessionManager, SmartTurnConfig,
    TelephonyConfig, TimeoutConfig, TurnMode, TurnTakingConfig, VADConfig, VoiceApp,
    __version__, require_env,
)
from easycat.events import AgentFinal, STTFinal
from easycat.server import BrowserServerConfig, TwilioServerConfig
from easycat.stt import DeepgramSTT, DeepgramSTTConfig
from easycat.testing import ScriptedSTT, ScriptedTTS, ScriptedVAD, run_text_turn, scripted_session
from easycat.transports import LocalTransportConfig, WebSocketTransport
from easycat.tts import OpenAITTSConfig, create_tts


class Echo:
    async def run(self, text: str) -> str:
        return text


VoiceApp(Echo())
VoiceApp(Echo, stt=DeepgramSTTConfig(api_key="key"), tts=create_tts("openai"), vad="silero")
VoiceApp(Echo, stt=ScriptedSTT, tts=ScriptedTTS, vad=lambda: ScriptedVAD())
VoiceApp(Echo, stt=lambda: DeepgramSTT(DeepgramSTTConfig(api_key="key")), noise_reduction=True)
app = VoiceApp(
    Echo,
    stt="deepgram/nova-3",
    tts=OpenAITTSConfig(voice="alloy"),
    vad=VADConfig(backend="silero"),
    turn_taking=TurnTakingConfig(mode=TurnMode.PUSH_TO_TALK),
    smart_turn=SmartTurnConfig(enabled=True),
    timeouts=TimeoutConfig(),
    on_agent_failure=lambda error: f"Sorry: {error}",
    session_actions=SessionActions,
    telephony=TelephonyConfig(),
    debug=DebugConfig(level="full"),
)


def greet(app: VoiceApp, transport: object) -> VoiceApp:
    return app.replace(greeting=f"Hi from {__version__}!")


async def listen(app: VoiceApp, transport: WebSocketTransport) -> Session:
    session = app.session(transport)
    session.on(STTFinal, lambda event: print(event.text))
    return session


app.run()
app.run("browser", port=9000, per_session=greet)
app.run(BrowserServerConfig(port=9000), per_session=listen)
app.run(TwilioServerConfig(twilio_auth_token=require_env("TWILIO_AUTH_TOKEN")))
app.run(LocalTransportConfig(), feedback="off")


async def main() -> None:
    async with app.session("text") as chat:
        answer: str = await chat.send_text("hi")
    async with scripted_session(app) as call:
        call.on(AgentFinal, lambda event: print(event.text))
    sessions = SessionManager()
    await sessions.run(app.session())
    app.check("twilio").raise_for_problems()
    turn = await run_text_turn(app, "hi")
    print(answer, turn.response)
"""

#: Each of these lines has one mistake.
MISTAKES = """
VoiceApp()
VoiceApp(Echo, greting="Hi")
VoiceApp(Echo, greeting=3)
VoiceApp(Echo, stt=3)
VoiceApp(Echo, tts=None)
VoiceApp(Echo, vad=False)
VoiceApp(Echo, turn_taking="push-to-talk")
VoiceApp(Echo, debug="loud")
app.greeting = "Hi"
app.run("browsers")
app.run("browser", feedback="loud")
app.run("browser", per_session=lambda app, transport: 3)
app.session("browser")
app.sessions()
from easycat import VoiceAp
from easycat.agents import AgentRuner
from easycat.server import BrowserServer
from easycat.stt import DeepgramSST
from easycat.telephony import TwiloServerConfig
from easycat.testing import ScriptedVad
from easycat.transports import LocalTransprt
from easycat.tts import OpenAITTTS
"""


@pytest.fixture(scope="module")
def workdir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A directory outside this repository, whose mypy cache the tests share."""
    pytest.importorskip("mypy")
    return tmp_path_factory.mktemp("bot")


def _errors(program: str, workdir: Path) -> str:
    """Check ``program`` as strictly as mypy can."""
    (workdir / "bot.py").write_text(program, encoding="utf-8")
    command = [sys.executable, "-m", "mypy", "--strict", "--no-error-summary", "bot.py"]
    return subprocess.run(command, cwd=workdir, capture_output=True, text=True, check=False).stdout


def test_a_correct_program_passes_strict_type_checking(workdir: Path) -> None:
    assert _errors(CORRECT, workdir) == ""


def test_a_type_checker_finds_each_mistake(workdir: Path) -> None:
    errors = _errors(CORRECT + MISTAKES, workdir)

    first = CORRECT.count("\n") + 1
    missed = [
        line
        for number, line in enumerate(MISTAKES.splitlines(), first)
        if line and f"bot.py:{number}: error" not in errors
    ]
    assert missed == []
