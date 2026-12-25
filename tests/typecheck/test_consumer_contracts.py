"""What a type checker sees of EasyCat in the programs of its users.

One run of mypy checks them all, because reading the installed SDKs takes most of the time.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from tests.cli._projects import render, write

_MYPY_TIMEOUT_S = 170

#: Programs in which every line that ends with ``# wrong`` has a mistake, and no other line.
WRONG_PROGRAMS = {
    "wrong_events.py": """\
from easycat import Session
from easycat.events import AgentFinal, STTFinal

def on_agent_final(event: AgentFinal) -> None:
    pass

def register(session: Session) -> None:
    session.on(STTFinal, on_agent_final)  # wrong
    session.on(STTFinal, lambda event: print(event.does_not_exist))  # wrong
""",
    "wrong_imports.py": """\
from easycat import VoiceAp  # wrong
from easycat.agents import AgentRuner  # wrong
from easycat.server import BrowserServer  # wrong
from easycat.stt import DeepgramSST  # wrong
from easycat.telephony import TwiloServerConfig  # wrong
from easycat.testing import ScriptedVad  # wrong
from easycat.transports import LocalTransprt  # wrong
from easycat.tts import OpenAITTTS  # wrong
""",
    "wrong_app.py": """\
from easycat import DebugConfig, TelephonyConfig, VoiceApp
from easycat.server import BrowserServerConfig

VoiceApp()  # wrong
VoiceApp(agnet=object())  # wrong
VoiceApp(object(), greeting=3)  # wrong
VoiceApp(object(), stt=3)  # wrong
VoiceApp(object(), tts=None)  # wrong
VoiceApp(object(), vad=False)  # wrong
VoiceApp(object(), port=8080)  # wrong
VoiceApp(object(), turn_taking="push-to-talk")  # wrong
VoiceApp(object(), debug="verbose")  # wrong
VoiceApp(object(), record_to=123)  # wrong
DebugConfig(retention="forever")  # wrong
TelephonyConfig(caller_id_exposure="public")  # wrong
app = VoiceApp(object())
app.run(BrowserServerConfig(prot=9000))  # wrong
app.run("browsers")  # wrong
app.run("browser", feedback="loud")  # wrong
app.run("browser", per_session=lambda app, transport: 3)  # wrong
app.session("browser")  # wrong
app.sessions()  # wrong
app.greeting = "Hi!"  # wrong

async def serve_by_phone() -> None:
    await app.serve("phone")  # wrong
""",
}


@pytest.mark.slow
@pytest.mark.timeout(_MYPY_TIMEOUT_S + 10)
def test_mypy_accepts_correct_programs_and_finds_each_mistake(tmp_path: Path) -> None:
    correct = [
        *sorted(Path("tests/typecheck").glob("*_consumer.py")),
        Path("examples/twilio_app.py"),
        write(tmp_path / "bot", render("twilio-phone")) / "agent.py",
    ]
    mistakes = set()
    for name, program in WRONG_PROGRAMS.items():
        path = tmp_path / name
        path.write_text(program, encoding="utf-8")
        mistakes |= {
            f"{path}:{number}"
            for number, line in enumerate(program.splitlines(), 1)
            if line.endswith("# wrong")
        }

    result = subprocess.run(
        [
            *(sys.executable, "-m", "mypy", "--no-incremental", "--strict"),
            # The decorators of FastAPI, when it is not installed.
            "--allow-untyped-decorators",
            *map(str, correct),
            *(str(tmp_path / name) for name in WRONG_PROGRAMS),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=_MYPY_TIMEOUT_S,
    )

    output = result.stdout + result.stderr
    found = {line.split(": error:")[0] for line in output.splitlines() if ": error:" in line}
    assert found == mistakes, output
    assert 'incompatible type "Callable[[AgentFinal], None]"' in output
    assert 'expected "Callable[[STTFinal]' in output
    assert '"STTFinal" has no attribute "does_not_exist"' in output
    assert 'Unexpected keyword argument "prot" for "BrowserServerConfig"' in output
