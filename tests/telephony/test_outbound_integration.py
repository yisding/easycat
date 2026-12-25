"""End-to-end integration tests for outbound calling features.

Tests full call flows combining state machine, screening, voicemail, IVR,
and DTMF — verifying that all helpers work together without interference.
"""

from __future__ import annotations

import asyncio
import base64
import math
import struct
from typing import Any
from unittest.mock import MagicMock

import pytest

from easycat.events import (
    AudioIn,
    CallAnswered,
    CallEnded,
    EventBus,
    STTFinal,
    VoicemailDetected,
)
from easycat.telephony.call_state import (
    CallStateChanged,
    OutboundCallState,
    OutboundCallStateMachine,
)
from easycat.telephony.ivr import IVRAction, IVRActionType, IVRNavigator
from easycat.telephony.outbound import OutboundCallManagerState
from tests.telephony._dtmf_decoder import decode_dtmf
from tests.telephony._twilio_socket import CALL_START, TwilioSocket
from tests.telephony.test_outbound import _make_bare_manager


def _generate_tone(frequency: float, duration_s: float, sample_rate: int = 16000) -> bytes:
    num_samples = int(sample_rate * duration_s)
    samples = [
        int(16000 * math.sin(2 * math.pi * frequency * i / sample_rate))
        for i in range(num_samples)
    ]
    return struct.pack(f"<{len(samples)}h", *samples)


# ── Full Flows ────────────────────────────────────────────────────


# ── Screening Edge Cases ──────────────────────────────────────────


# ── Webhook Timing Edge Cases ─────────────────────────────────────


# ── Voicemail Edge Cases ──────────────────────────────────────────


# ── Bot-to-Bot Detection ─────────────────────────────────────────


class TestBotToBotDetection:
    @pytest.mark.asyncio
    async def test_max_call_duration_terminates_call(self) -> None:
        bus = EventBus()
        changes: list[CallStateChanged] = []
        bus.subscribe(CallStateChanged, changes.append)
        manager = _make_bare_manager(
            _event_bus=bus,
            _owned_call_sids={"CA1"},
        )
        manager._client = MagicMock()
        call_resource = MagicMock()
        manager._client.calls.return_value = call_resource
        sm = OutboundCallStateMachine(
            bus,
            classification_timeout_s=60,
            max_call_duration_s=0.05,
        )
        sm.start()
        manager.start()
        sm.set_max_duration_hangup(manager.hangup_call)
        try:
            await bus.emit(CallAnswered(call_sid="CA1"))
            await bus.emit(VoicemailDetected(result="human"))
            assert sm.state == OutboundCallState.HUMAN
            await asyncio.sleep(0.3)
            assert sm.state == OutboundCallState.ENDED
            manager._client.calls.assert_called_once_with("CA1")
            call_resource.update.assert_called_once_with(status="completed")
            assert manager.state == OutboundCallManagerState.IDLE
            assert manager.active_call_sid is None
        finally:
            manager.stop()
            sm.stop()


# ── In-band IVR on a live Twilio stream (regression for PR #1347) ─────────


def _inbound_media(sequence: int) -> dict[str, Any]:
    payload = base64.b64encode(b"\xff" * 160).decode("ascii")
    return {
        "event": "media",
        "sequenceNumber": str(sequence),
        "streamSid": "MZ1",
        "media": {"track": "inbound", "chunk": str(sequence), "payload": payload},
    }


async def _wait_for(predicate: Any, timeout_s: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.005)


def _stop_helpers(helpers: list[object]) -> None:
    for helper in reversed(helpers):
        stop = getattr(helper, "stop", None)
        if stop is not None:
            stop()


def transport_is_live(session: Any) -> bool:
    transport = session.transport
    return bool(session.is_running and transport.stream_sid == "MZ1" and transport.call_sid)


class TestInBandIVROnTwilioStream:
    async def _session(
        self,
        agent: Any,
        rest_client: MagicMock,
    ) -> tuple[Any, TwilioSocket, EventBus, IVRNavigator, list[object]]:
        from easycat.session._session import Session
        from easycat.telephony._outbound_helpers import build_outbound_helpers
        from easycat.telephony.config import OutboundCallConfig
        from easycat.telephony.ivr import DTMFDelivery
        from easycat.telephony.outbound import OutboundCallManager
        from easycat.telephony.wiring import TelephonyHelpers, wire_outbound_pipeline
        from easycat.transports.twilio import TwilioConnectionTransport
        from tests.session._session_core_helpers import _full_config

        bus = EventBus()
        ws = TwilioSocket()
        transport = TwilioConnectionTransport(ws, event_bus=bus)  # type: ignore[arg-type]
        session = Session(_full_config(transport=transport, event_bus=bus, enable_vad=False))
        built = build_outbound_helpers(
            bus,
            OutboundCallConfig(
                from_number="+15550000002",
                ivr_agent_callback=agent,
                # A stock REST delivery, as PR #1347-era apps configure it.
                ivr_dtmf_delivery=DTMFDelivery(twilio_client=rest_client, call_sid="CA1"),
            ),
            manager_cls=OutboundCallManager,
        )
        helpers = TelephonyHelpers(
            helpers=list(built.helpers),
            state_machine=built.state_machine,
            screening_detector=built.screening_detector,
            ivr_delivery=built.ivr_delivery,
        )
        wire_outbound_pipeline(session, helpers, bus)
        try:
            for helper in helpers.helpers:
                start = getattr(helper, "start", None)
                if start is not None:
                    start()
            ws.push(CALL_START)
            await session.start()
            await _wait_for(lambda: transport.stream_sid == "MZ1")
        except BaseException:
            # The tests' own teardown only runs once setup returns.
            _stop_helpers(helpers.helpers)
            await session.stop(force=True)
            raise
        navigator = next(h for h in helpers.helpers if isinstance(h, IVRNavigator))
        return session, ws, bus, navigator, helpers.helpers

    async def test_setup_timeout_stops_the_started_session(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import sys

        from easycat.session._session import Session

        started: list[Session] = []
        original_start = Session.start

        async def recording_start(session: Session) -> None:
            started.append(session)
            await original_start(session)

        async def never_live(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("condition not reached in time")

        async def agent(_context: dict[str, object]) -> dict[str, str]:
            return {"action": "wait"}

        monkeypatch.setattr(Session, "start", recording_start)
        monkeypatch.setattr(sys.modules[__name__], "_wait_for", never_live)

        with pytest.raises(AssertionError, match="not reached"):
            await self._session(agent, MagicMock())

        assert len(started) == 1
        assert not started[0].is_running

    async def test_two_menu_levels_on_one_stream_then_human(self) -> None:
        answers = iter(["1", "3"])

        async def agent(_context: dict[str, object]) -> dict[str, str]:
            return {"action": "dtmf", "digits": next(answers)}

        rest_client = MagicMock()
        session, ws, bus, navigator, helpers = await self._session(agent, rest_client)
        ended: list[CallEnded] = []
        ivr_actions: list[IVRAction] = []
        inbound: list[AudioIn] = []
        bus.subscribe(CallEnded, ended.append)
        bus.subscribe(IVRAction, ivr_actions.append)
        bus.subscribe(AudioIn, inbound.append)
        try:
            navigator.activate()
            await bus.emit(STTFinal(text="Press 1 for sales"))
            await _wait_for(lambda: "mark:easycat_dtmf_1" in ws.events())
            await bus.emit(STTFinal(text="Press 3 for orders"))
            await _wait_for(lambda: "mark:easycat_dtmf_2" in ws.events())

            first_end = ws.events().index("mark:easycat_dtmf_1")
            assert decode_dtmf(ws.media_pcm(ws.sent[: first_end + 1])) == "1"
            assert decode_dtmf(ws.media_pcm()) == "13"

            await bus.emit(STTFinal(text="Hi, this is Dana, how can I help?"))

            # Inbound audio still flows on the same stream after both bursts.
            ws.push(_inbound_media(2))
            await _wait_for(lambda: bool(inbound))
        finally:
            _stop_helpers(helpers)
            stopped_events = list(ws.events())
            ended_before_stop = list(ended)
            running_before_stop = transport_is_live(session)
            await session.stop(force=True)

        assert running_before_stop
        assert navigator.menu_depth == 2
        assert any(a.type is IVRActionType.HUMAN_DETECTED for a in ivr_actions)
        assert not any(a.type is IVRActionType.SPEAK for a in ivr_actions)
        rest_client.calls.assert_not_called()
        # No CallEnded until EasyCat itself tears the session down.
        assert ended_before_stop == []
        assert "stop" not in stopped_events and "clear" not in stopped_events
        assert ws.stream_sids() == {"MZ1"}

    async def test_agent_tool_dtmf_then_speech_on_the_same_stream(self) -> None:
        from easycat.session.actions import SendDTMFAction
        from easycat.telephony.session_actions import (
            TwilioSessionActionConfig,
            TwilioSessionActionExecutor,
        )

        async def agent(_context: dict[str, object]) -> dict[str, str]:
            return {"action": "wait"}

        rest_client = MagicMock()
        session, ws, _bus, _navigator, helpers = await self._session(agent, rest_client)
        executor = TwilioSessionActionExecutor(TwilioSessionActionConfig(dtmf_mode="in_band"))
        try:
            result = await executor.execute(
                session, SendDTMFAction(digits="12#", inter_digit_delay_ms=0)
            )
            tone_end = len(ws.sent)
            await session.synthesize_bypass("Thanks, I entered your code.")
            await _wait_for(lambda: len(ws.sent) > tone_end)
            assert transport_is_live(session)
        finally:
            _stop_helpers(helpers)
            await session.stop(force=True)

        assert result.stop_session is False
        assert result.metadata["delivery"] == "in_band"
        assert result.metadata["playback"] == "played"
        assert result.metadata["playback_mark"] == "easycat_dtmf_1"
        assert decode_dtmf(ws.media_pcm(ws.sent[:tone_end])) == "12#"
        assert any(frame["event"] == "media" for frame in ws.sent[tone_end:])
        rest_client.calls.assert_not_called()
        assert ws.stream_sids() == {"MZ1"}
