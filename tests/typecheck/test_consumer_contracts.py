"""Cold downstream type contracts, checked together in one mypy process."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from easycat.cli.scaffold._schema import InitConfig
from easycat.cli.scaffold.init import _render_text, _substitutions

_MYPY_TIMEOUT_S = 90


def _write_invalid_consumers(tmp_path: Path) -> dict[Path, set[int]]:
    consumers = {
        tmp_path / "invalid_session_events.py": (
            """\
from easycat import Session
from easycat.events import AgentFinal, STTFinal

def wrong_event(event: AgentFinal) -> None:
    pass

def register(session: Session) -> None:
    session.on(STTFinal, wrong_event)
    session.on(STTFinal, lambda event: print(event.does_not_exist))
""",
            {8, 9},
        ),
        tmp_path / "invalid_voice_app.py": (
            """\
from easycat import VoiceApp
from easycat.server import BrowserServerConfig

VoiceApp(agnet=object())
VoiceApp(object(), port=8080)
VoiceApp(object(), turn_taking="vad")
app = VoiceApp(object())
app.run(BrowserServerConfig(prot=9000))
app.run("nonsense")
app.run("browser", feedback="loud")
app.session("browser")
app.greeting = "Hi!"

async def wrong_async_place() -> None:
    await app.serve("phone")
""",
            {4, 5, 6, 8, 9, 10, 11, 12, 15},
        ),
        tmp_path / "invalid_easyconfig_presets.py": (
            """\
from easycat.config import EasyConfig

EasyConfig.mic(agnet=object())
EasyConfig.browser(debug="verbose")
EasyConfig.phone(handler_error_policy="ignore")
EasyConfig.mic(journal_capacity="10000")
EasyConfig.browser(journal_retention="forever")
EasyConfig.phone(enable_echo_cancellation="yes")
EasyConfig.mic(smart_turn_sensitivity="high")
EasyConfig.browser(turn_taking="vad")
EasyConfig.phone(caller_id_exposure="public")
EasyConfig.mic(record_to=123)
EasyConfig.browser(transport=123)
EasyConfig.phone(mcp_servers="stdio://tool")
""",
            set(range(3, 15)),
        ),
    }
    for path, (source, _) in consumers.items():
        path.write_text(source, encoding="utf-8")
    return {path: lines for path, (_, lines) in consumers.items()}


def _render_twilio_scaffold(tmp_path: Path) -> tuple[Path, ...]:
    # agent.py must keep its real name beside server.py: the server does
    # `from agent import make_agent`, and mypy's ignore_missing_imports would
    # silently degrade make_agent to Any if that import could not resolve.
    template_dir = Path("src/easycat/cli/scaffold/templates/twilio-phone")
    mapping = _substitutions(InitConfig(template="twilio-phone"), project_name="demo")
    rendered: list[Path] = []
    for name in ("agent.py", "server.py"):
        target = tmp_path / name
        source = (template_dir / name).read_text(encoding="utf-8")
        target.write_text(_render_text(source, mapping), encoding="utf-8")
        rendered.append(target)
    return tuple(rendered)


@pytest.mark.slow
@pytest.mark.timeout(_MYPY_TIMEOUT_S + 10)
def test_downstream_consumer_type_contracts(tmp_path: Path) -> None:
    """Prove every valid and invalid consumer shape with one cold mypy graph."""
    invalid_consumers = _write_invalid_consumers(tmp_path)
    valid_consumers = (
        Path("tests/typecheck/agent_bridge_consumer.py"),
        Path("tests/typecheck/easyconfig_preset_consumer.py"),
        Path("tests/typecheck/session_event_consumer.py"),
        Path("tests/typecheck/voice_app_consumer.py"),
        Path("tests/typecheck/websocket_runtime_consumer.py"),
        Path("examples/twilio_app.py"),
        *_render_twilio_scaffold(tmp_path),
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--no-incremental",
            "--show-error-codes",
            *(str(path) for path in valid_consumers),
            *(str(path) for path in invalid_consumers),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=_MYPY_TIMEOUT_S,
    )

    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    diagnostics = [line for line in output.splitlines() if ": error:" in line]
    unexpected = [
        line
        for line in diagnostics
        if not any(line.startswith(f"{path}:") for path in invalid_consumers)
    ]
    assert unexpected == [], output

    for path, expected_lines in invalid_consumers.items():
        reported_lines = {
            int(line.removeprefix(f"{path}:").split(":", 1)[0])
            for line in diagnostics
            if line.startswith(f"{path}:")
        }
        assert reported_lines == expected_lines, output

    assert 'incompatible type "Callable[[AgentFinal], None]"' in output
    assert 'expected "Callable[[STTFinal]' in output
    assert '"STTFinal" has no attribute "does_not_exist"' in output
    assert 'Unexpected keyword argument "agnet"' in output
    assert 'Unexpected keyword argument "prot" for "BrowserServerConfig"' in output
    assert 'Argument 1 to "run"' in output
    assert 'Argument 1 to "serve"' in output
    assert 'Argument 1 to "session"' in output
    assert 'Argument "debug" to "browser"' in output
    assert 'Argument "caller_id_exposure" to "phone"' in output
