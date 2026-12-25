"""When the bot speaks first: at the start of a session, or when a call is answered."""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from unittest.mock import AsyncMock

import pytest

from easycat.config import EasyConfig, create_session
from easycat.events import CallAnswered
from easycat.session import Session
from easycat.telephony.config import OutboundCallConfig, TelephonyConfig
from easycat.testing.scripted import ScriptedAgent
from tests._fakes import FakeSTT, FakeTransport, FakeTTS, FakeVAD

GREETING = "Hello! How can I help?"


class _Listening(FakeTransport):
    """A connection whose caller stays on the line."""

    async def receive_audio(self):  # type: ignore[no-untyped-def]
        await asyncio.Event().wait()
        yield  # pragma: no cover


class _Phone(_Listening):
    reports_call_answered = True


class _Server(_Listening):
    """A transport that starts before its client is there."""

    def __init__(self) -> None:
        super().__init__()
        self.client_connected = asyncio.Event()

    async def wait_for_client(self) -> None:
        await self.client_connected.wait()


def _session(transport: Any, **settings: Any) -> Session:
    session = create_session(
        EasyConfig(
            agent=ScriptedAgent(),
            transport=transport,
            stt=FakeSTT(),
            tts=FakeTTS(),
            vad=FakeVAD(),
            greeting=GREETING,
            **settings,
        )
    )
    session.synthesize_bypass = AsyncMock()  # type: ignore[method-assign]
    return session


async def _let_tasks_run() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def test_the_bot_greets_when_the_session_starts() -> None:
    session = _session(_Listening())
    async with session:
        await _let_tasks_run()

    session.synthesize_bypass.assert_awaited_once_with(GREETING)


async def test_it_waits_until_a_client_is_connected() -> None:
    transport = _Server()
    session = _session(transport)
    async with session:
        await _let_tasks_run()
        session.synthesize_bypass.assert_not_awaited()

        transport.client_connected.set()
        await _let_tasks_run()

    session.synthesize_bypass.assert_awaited_once_with(GREETING)


OUTBOUND = TelephonyConfig(
    enable_outbound_call_manager=True,
    outbound=OutboundCallConfig(from_number="+15550100"),
)


@pytest.mark.parametrize(
    ("transport", "telephony"),
    [(_Phone, None), (_Listening, OUTBOUND)],
    ids=["a phone transport", "a bot that dials out"],
)
async def test_on_a_phone_it_waits_until_the_call_is_answered(
    transport: type[FakeTransport], telephony: TelephonyConfig | None
) -> None:
    session = _session(transport(), telephony=telephony)
    async with session:
        await _let_tasks_run()
        session.synthesize_bypass.assert_not_awaited()

        await session.event_bus.emit(CallAnswered(call_sid="CA1"))
        await _let_tasks_run()

    session.synthesize_bypass.assert_awaited_once_with(GREETING)


async def test_an_answered_call_does_not_repeat_the_greeting() -> None:
    session = _session(_Listening())
    async with session:
        await _let_tasks_run()
        await session.event_bus.emit(CallAnswered(call_sid="CA1"))
        await _let_tasks_run()

    session.synthesize_bypass.assert_awaited_once_with(GREETING)


async def test_a_greeting_that_fails_is_logged(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _session(_Listening())
    monkeypatch.setattr(logging.getLogger("easycat"), "propagate", True)
    session.synthesize_bypass.side_effect = RuntimeError("no voice")
    async with session:
        await _let_tasks_run()

    assert "The greeting could not be spoken" in caplog.text
