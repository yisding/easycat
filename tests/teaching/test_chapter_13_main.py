"""Chapter 13's script: one bot, and a choice of providers and transports."""

from __future__ import annotations

import asyncio
import shlex
import sys
from pathlib import Path

import pytest

from easycat import VoiceApp
from easycat.events import BotStoppedSpeaking
from easycat.telephony.wiring import create_action_executors
from easycat.testing import ScriptedAgent, scripted_session
from tests.teaching._lessons import TEACHING, load_script, run_printed_command

CHAPTER = TEACHING / "13-swap-providers-and-transports"


async def take_one_call(bot: VoiceApp) -> None:
    session = scripted_session(bot)
    replied = asyncio.Event()
    session.on(BotStoppedSpeaking, lambda _event: replied.set())
    async with session:
        await asyncio.wait_for(replied.wait(), timeout=10)


def test_the_printed_command_measures_the_last_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    chapter = load_script(CHAPTER / "main.py")
    ran: list[tuple[str, str, str]] = []

    def run(bot: VoiceApp, where: str) -> None:
        ran.append((where, bot.stt, bot.tts))
        asyncio.run(take_one_call(bot))

    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(sys, "argv", ["main.py", "--provider-mix", "deepgram-eleven"])
    monkeypatch.setattr(chapter, "build_agent", ScriptedAgent)
    monkeypatch.setattr(chapter, "RUNS_DIR", tmp_path / "runs with spaces")
    monkeypatch.setattr(VoiceApp, "run", run)

    chapter.main()

    assert ran == [("local", "deepgram/nova-2", "elevenlabs")]
    command = shlex.split(capsys.readouterr().out.splitlines()[-1])
    assert command[3] == "latency"
    assert "turn-0001" in run_printed_command(command)


def test_no_call_means_nothing_to_measure(tmp_path: Path) -> None:
    chapter = load_script(CHAPTER / "main.py")

    assert chapter.measurement_command(tmp_path / "never-made") is None


def test_only_a_phone_line_gets_phone_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    chapter = load_script(CHAPTER / "main.py")
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC-test")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "secret")

    telephony = chapter.telephony_config("twilio")
    executors = create_action_executors(telephony)

    assert chapter.telephony_config("local") is None
    assert telephony.twilio_actions.account_sid == "AC-test"
    assert telephony.twilio_actions.auth_token == "secret"
    assert [type(executor).__name__ for executor in executors] == ["TwilioSessionActionExecutor"]


def test_rate_table_matches_the_transports() -> None:
    from easycat.transports._webrtc_audio import WEBRTC_SAMPLE_RATE
    from easycat.transports.local import LocalTransportConfig
    from easycat.transports.twilio import MULAW_8K
    from easycat.transports.webrtc_config import WebRTCTransportConfig

    readme = (CHAPTER / "README.md").read_text(encoding="utf-8")
    khz = "{:g} kHz".format
    local = khz(LocalTransportConfig().audio_format.sample_rate / 1000)
    webrtc = khz(WebRTCTransportConfig().audio_format.sample_rate / 1000)
    phone = khz(MULAW_8K.sample_rate / 1000)

    assert MULAW_8K.encoding == "mulaw"
    wire = khz(WEBRTC_SAMPLE_RATE / 1000)
    assert f"| Rate on the wire | {local} | {wire} | {phone} |" in readme
    assert f"| Rate inside the session | {local} | {webrtc} | 16 kHz in, {phone} out |" in readme
