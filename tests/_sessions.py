"""Apps and sessions for tests. They are the real ones, with fakes instead of paid providers."""

from __future__ import annotations

from typing import Any

from easycat import Session, VoiceApp
from tests._fakes import FakeSTT, FakeTransport, FakeTTS, FakeVAD


class EchoAgent:
    """The simplest agent that EasyCat runs. It answers with what it heard."""

    async def run(self, text: str) -> str:
        return f"You said {text}"


def make_app(agent: Any = EchoAgent, **app_fields: Any) -> VoiceApp:
    """Describe a bot that needs no key, SDK or network. Each session gets its own fakes."""
    return VoiceApp(agent, **{"stt": FakeSTT, "tts": FakeTTS, "vad": FakeVAD, **app_fields})


def make_session(transport: Any = None, **app_fields: Any) -> Session:
    """Make one conversation over ``transport``, or over a fake one that nobody talks on."""
    return make_app(**app_fields).session(transport or FakeTransport())


def make_text_session(agent: Any = EchoAgent, **app_fields: Any) -> Session:
    """Make one conversation without audio: ``await session.send_text("Hello")``."""
    return VoiceApp(agent, **app_fields).session("text")
