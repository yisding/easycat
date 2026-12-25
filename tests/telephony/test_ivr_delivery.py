"""How the keys of a phone menu are pressed: over the provider's API, or as tones."""

from __future__ import annotations

import asyncio
import gc
import inspect
import logging
import math
import typing
import weakref
from collections.abc import Awaitable
from typing import Any
from unittest.mock import MagicMock

import pytest

from easycat.audio.dtmf_tones import DTMFToneConfig, DTMFTonePlayback
from easycat.events import EventBus, STTFinal
from easycat.session.media_output import SessionMediaOutput
from easycat.telephony.ivr import (
    DTMFDelivery,
    InBandDTMFDelivery,
    IVRAction,
    IVRActionType,
    IVRDTMFSender,
    IVRNavigator,
)


class TestIVRDTMFDelivery:
    async def test_dtmf_sent_via_rest_api_not_websocket(self) -> None:
        mock_client = MagicMock()
        delivery = DTMFDelivery(
            twilio_client=mock_client, call_sid="CA123", inter_digit_delay=False
        )
        result = await delivery.send_dtmf("1")
        assert result is True
        mock_client.calls("CA123").update.assert_called_once()
        twiml_arg = mock_client.calls("CA123").update.call_args.kwargs["twiml"]
        assert '<Play digits="1"/>' in twiml_arg

    async def test_dtmf_inter_digit_delay(self) -> None:
        mock_client = MagicMock()
        delivery = DTMFDelivery(
            twilio_client=mock_client, call_sid="CA123", inter_digit_delay=True
        )
        result = await delivery.send_dtmf("123")
        assert result is True
        twiml_arg = mock_client.calls("CA123").update.call_args.kwargs["twiml"]
        assert '<Play digits="1W2W3"/>' in twiml_arg

    async def test_dtmf_rejects_invalid_characters(self) -> None:
        """Digits containing non-DTMF characters are rejected to prevent TwiML injection."""
        mock_client = MagicMock()
        delivery = DTMFDelivery(
            twilio_client=mock_client, call_sid="CA123", inter_digit_delay=False
        )
        result = await delivery.send_dtmf('1"/><Say>hacked</Say><Play digits="2')
        assert result is False
        mock_client.calls("CA123").update.assert_not_called()

    async def test_dtmf_rejects_empty_digits(self) -> None:
        mock_client = MagicMock()
        delivery = DTMFDelivery(
            twilio_client=mock_client, call_sid="CA123", inter_digit_delay=False
        )
        result = await delivery.send_dtmf("")
        assert result is False
        mock_client.calls("CA123").update.assert_not_called()

    async def test_dtmf_accepts_valid_characters(self) -> None:
        mock_client = MagicMock()
        delivery = DTMFDelivery(
            twilio_client=mock_client, call_sid="CA123", inter_digit_delay=False
        )
        result = await delivery.send_dtmf("*#0123456789wW")
        assert result is True

    async def test_dtmf_delivery_failure_fallback(self) -> None:
        bus = EventBus()
        actions: list[IVRAction] = []
        bus.subscribe(IVRAction, actions.append)

        mock_client = MagicMock()
        mock_client.calls("CA123").update.side_effect = RuntimeError("network error")

        delivery = DTMFDelivery(
            twilio_client=mock_client, call_sid="CA123", inter_digit_delay=False
        )

        async def mock_agent(ctx: dict) -> dict:
            return {"action": "dtmf", "digits": "1"}

        nav = IVRNavigator(bus, agent_callback=mock_agent, dtmf_delivery=delivery)
        nav.start()
        nav.activate()
        try:
            await bus.emit(STTFinal(text="Press 1 for sales"))
            # DTMF delivery failed → should have fallback SPEAK action.
            speak_actions = [a for a in actions if a.type == IVRActionType.SPEAK]
            assert len(speak_actions) >= 1
        finally:
            nav.stop()


class TestSenderAsyncContract:
    async def test_navigator_names_a_non_awaitable_send_dtmf_with_retry(self) -> None:
        class _SyncSender:
            def send_dtmf_with_retry(self, digits: str, *, should_continue: Any = None) -> bool:
                return True

            async def send_speech(self, text: str) -> bool:
                return True

        bus = EventBus(handler_error_policy="raise")

        async def press_one(ctx: dict) -> dict:
            return {"action": "dtmf", "digits": "1"}

        nav = IVRNavigator(bus, agent_callback=press_one, dtmf_delivery=_SyncSender())
        nav.start()
        nav.activate()
        try:
            with pytest.raises(TypeError, match=r"send_dtmf_with_retry\(\) must be async"):
                await bus.emit(STTFinal(text="Press 1 for sales"))
        finally:
            nav.stop()

    async def test_a_wrapper_returning_a_coroutine_still_works(self) -> None:
        sent: list[str] = []

        class _WrappedSender:
            def send_dtmf_with_retry(self, digits: str, *, should_continue: Any = None) -> Any:
                async def run() -> bool:
                    sent.append(digits)
                    return True

                return run()

            async def send_speech(self, text: str) -> bool:
                return True

        bus = EventBus(handler_error_policy="raise")
        actions: list[IVRAction] = []
        bus.subscribe(IVRAction, actions.append)

        async def press_one(ctx: dict) -> dict:
            return {"action": "dtmf", "digits": "1"}

        nav = IVRNavigator(bus, agent_callback=press_one, dtmf_delivery=_WrappedSender())
        nav.start()
        nav.activate()
        try:
            await bus.emit(STTFinal(text="Press 1 for sales"))
        finally:
            nav.stop()

        assert sent == ["1"]
        assert not [a for a in actions if a.type == IVRActionType.SPEAK]


class _FakeMediaOutput:
    """Stand-in for ``SessionMediaOutput`` recording tone and speech calls."""

    def __init__(self, outcome: str | None = "played", *, error: Exception | None = None) -> None:
        self._outcome = outcome
        self._error = error
        self.tone_calls: list[tuple[str, dict[str, Any]]] = []
        self.speech: list[str] = []
        self.speech_error: Exception | None = None

    async def play_dtmf_tones(self, digits: str, **kwargs: Any) -> DTMFTonePlayback:
        self.tone_calls.append((digits, kwargs))
        if self._error is not None:
            raise self._error
        done: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        if self._outcome is not None:
            done.set_result(self._outcome)
        return DTMFTonePlayback(key_count=len(digits), duration_ms=1, mark_name=None, _done=done)

    async def synthesize_bypass(self, text: str) -> None:
        if self.speech_error is not None:
            raise self.speech_error
        self.speech.append(text)


def _bound(output: _FakeMediaOutput, **kwargs: Any) -> InBandDTMFDelivery:
    delivery = InBandDTMFDelivery(**kwargs)
    delivery.bind_output(output)  # type: ignore[arg-type]
    return delivery


class TestInBandDTMFDelivery:
    def test_both_senders_satisfy_the_protocol(self) -> None:
        assert isinstance(DTMFDelivery(), IVRDTMFSender)
        assert isinstance(InBandDTMFDelivery(), IVRDTMFSender)

    @pytest.mark.parametrize("method", ["send_dtmf_with_retry", "send_speech"])
    def test_protocol_methods_declare_any_awaitable(self, method: str) -> None:
        """A sender may return an ``asyncio.Future`` instead of being ``async def``."""
        declared = getattr(IVRDTMFSender, method)
        assert not inspect.iscoroutinefunction(declared)
        assert typing.get_type_hints(declared)["return"] == Awaitable[bool]

    @pytest.mark.parametrize(
        ("kwargs", "error"),
        [
            ({"tone_config": {"tone_ms": 80}}, TypeError),
            ({"inter_digit_delay_ms": 1.5}, TypeError),
            ({"inter_digit_delay_ms": True}, TypeError),
            ({"inter_digit_delay_ms": -1}, ValueError),
            ({"wait_for_playback": "yes"}, TypeError),
            ({"ack_timeout_margin_s": 0}, ValueError),
            ({"ack_timeout_margin_s": math.nan}, ValueError),
        ],
    )
    def test_constructor_validation(self, kwargs: dict[str, Any], error: type[Exception]) -> None:
        with pytest.raises(error):
            InBandDTMFDelivery(**kwargs)

    def test_clone_copies_settings_but_not_the_binding(self) -> None:
        tones = DTMFToneConfig(tone_ms=60)
        original = _bound(
            _FakeMediaOutput(outcome=None),
            tone_config=tones,
            inter_digit_delay_ms=200,
            wait_for_playback=True,
            ack_timeout_margin_s=2.5,
        )

        copy = original.clone()

        assert copy is not original
        assert original.bound is True
        assert copy.bound is False
        assert copy._tone_config is tones
        assert copy._inter_digit_delay_ms == 200
        assert copy._wait_for_playback is True
        assert copy._ack_timeout_margin_s == 2.5

    async def test_clone_keeps_a_subclass_and_its_overrides(self) -> None:
        class _StarRejectingDelivery(InBandDTMFDelivery):
            def __init__(self, *, blocked: str, **kwargs: Any) -> None:
                super().__init__(**kwargs)
                self.blocked = blocked

            async def send_dtmf_with_retry(
                self, digits: str, *, should_continue: Any = None
            ) -> bool:
                if self.blocked in digits:
                    return False
                return await super().send_dtmf_with_retry(digits, should_continue=should_continue)

        template = _StarRejectingDelivery(blocked="*", inter_digit_delay_ms=200)
        template.bind_output(_FakeMediaOutput())  # type: ignore[arg-type]

        copy = template.clone()

        assert type(copy) is _StarRejectingDelivery
        assert copy.blocked == "*" and copy._inter_digit_delay_ms == 200
        assert copy.bound is False and template.bound is True
        output = _FakeMediaOutput()
        copy.bind_output(output)  # type: ignore[arg-type]
        assert await copy.send_dtmf_with_retry("*1") is False
        assert await copy.send_dtmf_with_retry("1") is True
        assert [digits for digits, _ in output.tone_calls] == ["1"]

    async def test_accepted_tones_return_true_without_waiting(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        waits: list[float | None] = []

        async def spy_wait(self: DTMFTonePlayback, timeout: float | None = None) -> str:
            waits.append(timeout)
            return "played"

        monkeypatch.setattr(DTMFTonePlayback, "wait", spy_wait)
        tones = DTMFToneConfig(tone_ms=60)
        output = _FakeMediaOutput(outcome=None)
        delivery = _bound(output, tone_config=tones, inter_digit_delay_ms=200)

        assert await delivery.send_dtmf("1#") is True
        assert output.tone_calls == [
            ("1#", {"inter_digit_delay_ms": 200, "tone_config": tones, "should_continue": None}),
        ]
        assert waits == [], "the default sender must not wait for playback"

    @pytest.mark.parametrize(
        ("outcome", "expected"),
        [("played", True), ("estimated", True), ("timeout", True), ("disconnected", False)],
    )
    async def test_waiting_maps_playback_outcomes(self, outcome: str, expected: bool) -> None:
        delivery = _bound(_FakeMediaOutput(outcome), wait_for_playback=True)

        assert await delivery.send_dtmf("2") is expected

    async def test_unconfirmed_wait_counts_as_sent(self) -> None:
        delivery = _bound(
            _FakeMediaOutput(outcome=None), wait_for_playback=True, ack_timeout_margin_s=0.01
        )

        assert await delivery.send_dtmf("3") is True

    async def test_output_errors_return_false_without_logging_digits(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        delivery = _bound(
            _FakeMediaOutput(error=RuntimeError("transport rejected DTMF audio for 4321"))
        )

        with caplog.at_level(logging.WARNING, logger="easycat.telephony.ivr"):
            assert await delivery.send_dtmf("4321") is False

        assert any("RuntimeError" in message for message in caplog.messages)
        assert not any("4321" in message for message in caplog.messages)
        assert "4321" not in caplog.text

    @pytest.mark.parametrize("digits", ['1"/><Say>hacked</Say>', "", "a", "١٢"])
    async def test_invalid_digits_never_reach_the_output(self, digits: str) -> None:
        output = _FakeMediaOutput()
        delivery = _bound(output)

        assert await delivery.send_dtmf(digits) is False
        assert output.tone_calls == []

    async def test_unbound_delivery_returns_false(self) -> None:
        delivery = InBandDTMFDelivery()

        assert delivery.bound is False
        assert await delivery.send_dtmf("1") is False
        assert await delivery.send_speech("one") is False

    async def test_send_speech_uses_session_tts(self) -> None:
        output = _FakeMediaOutput()
        delivery = _bound(output)

        assert await delivery.send_speech("sales") is True
        assert output.speech == ["sales"]

        output.speech_error = RuntimeError("tts down")
        assert await delivery.send_speech("support") is False

    async def test_unbind_stops_delivery(self) -> None:
        output = _FakeMediaOutput()
        delivery = _bound(output)
        delivery.bind_output(None)

        assert await delivery.send_dtmf("1") is False
        assert output.tone_calls == []

    async def test_collected_session_returns_false(self) -> None:
        class _Session:
            async def play_dtmf_tones(self, digits: str, **kwargs: Any) -> DTMFTonePlayback:
                raise AssertionError("collected session must not be reached")

        session = _Session()
        output = SessionMediaOutput(session)  # type: ignore[arg-type]
        delivery = InBandDTMFDelivery()
        delivery.bind_output(output)
        ref = weakref.ref(session)
        del session
        gc.collect()

        assert ref() is None
        assert await delivery.send_dtmf("1") is False
        assert await delivery.send_speech("hello") is False

    @pytest.mark.parametrize(
        "output",
        [
            # The stream ended while the accepted tones were playing.
            _FakeMediaOutput("disconnected"),
            # A later tone frame was rejected after earlier frames were queued.
            _FakeMediaOutput(error=RuntimeError("transport rejected DTMF audio")),
        ],
        ids=["disconnected", "partial-send"],
    )
    async def test_failed_send_is_not_retried_then_speaks(self, output: _FakeMediaOutput) -> None:
        """A failed in-band send may have played a prefix; never resend it."""
        bus = EventBus()
        actions: list[IVRAction] = []
        bus.subscribe(IVRAction, actions.append)
        delivery = _bound(output, wait_for_playback=True)

        async def agent(ctx: dict) -> dict:
            return {"action": "dtmf", "digits": "7"}

        nav = IVRNavigator(bus, agent_callback=agent, dtmf_delivery=delivery)
        nav.start()
        nav.activate()
        try:
            await bus.emit(STTFinal(text="Press 7 for billing"))
        finally:
            nav.stop()

        assert [digits for digits, _ in output.tone_calls] == ["7"]
        speak = [a for a in actions if a.type == IVRActionType.SPEAK]
        assert len(speak) == 1 and speak[0].text == "7"

    async def test_navigator_advances_through_two_menus_in_band(self) -> None:
        bus = EventBus()
        output = _FakeMediaOutput(outcome=None)
        delivery = _bound(output)
        answers = iter(["1", "3"])

        async def agent(ctx: dict) -> dict:
            return {"action": "dtmf", "digits": next(answers)}

        nav = IVRNavigator(bus, agent_callback=agent, dtmf_delivery=delivery)
        nav.start()
        nav.activate()
        try:
            await bus.emit(STTFinal(text="Press 1 for sales"))
            await bus.emit(STTFinal(text="Press 3 for orders"))
        finally:
            nav.stop()

        assert nav.menu_depth == 2
        assert [digits for digits, _ in output.tone_calls] == ["1", "3"]
