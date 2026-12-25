"""What the bot does when a machine answers a call that it placed.

:class:`VoicemailResponder` carries out ``OutboundCallConfig.on_voicemail``. The call
state machine decides who answered, and this module acts on it:

1. The bot stops talking, and what the machine says no longer reaches the agent.
2. A :class:`~easycat.telephony.config.LeaveMessage` waits for the end of the greeting
   and is spoken. ``"hang_up"`` skips this step.
3. The call ends.

A person can still pick up while the message is recorded, and some phones let them listen
first. With ``OutboundCallConfig.voicemail_pickup_window_s`` the state machine looks out for
that. Then the rest is called off and the agent takes over.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Literal, Protocol

from easycat._internal.task_scope import BackgroundTaskScope
from easycat.events import (
    CallStateChanged,
    EventBus,
    EventSubscription,
    STTFinal,
    STTPartial,
    VADStartSpeaking,
    VADStopSpeaking,
    VoicemailDetected,
)
from easycat.telephony.call_state import OutboundCallState
from easycat.telephony.config import LeaveMessage

logger = logging.getLogger(__name__)

_ANSWER = "answer to a voicemail"

# The phone provider reports the end of a greeting after about a second of silence. When
# it reports nothing, a silence this long is taken for the end.
_QUIET_LINE_S = 3.0

# An open line costs money, so no step may take forever.
_LONGEST_SILENCING_S = 3.0
_LONGEST_MESSAGE_S = 90.0

# A phone line plays the last word a little later than EasyCat reckons.
_LAST_WORD_S = 1.0


class CallLine(Protocol):
    """What the responder needs from the session and the phone provider."""

    def hold_agent(self) -> None: ...
    def release_agent(self) -> None: ...
    async def silence_bot(self) -> None: ...
    async def cut_off_message(self) -> None: ...
    async def say(self, text: str) -> None: ...
    async def hang_up(self, call_sid: str, reason: str) -> None: ...


class VoicemailResponder:
    """Hangs up on an answering machine, or leaves it a message first."""

    def __init__(
        self,
        event_bus: EventBus,
        response: Literal["hang_up"] | LeaveMessage,
        *,
        line: CallLine,
        max_greeting_s: float,
    ) -> None:
        self._event_bus = event_bus
        self._response = response
        self._line = line
        self._max_greeting_s = max_greeting_s
        self._subscriptions: list[EventSubscription] = []
        self._tasks = BackgroundTaskScope(name="voicemail")
        self._hanging_up = False

        # What is heard on the line, to notice the end of the greeting.
        self._greeting_over_on: str | None = None
        self._machine_is_speaking = False
        self._last_heard = 0.0
        self._line_changed = asyncio.Event()

    def start(self) -> None:
        if self._subscriptions:
            return
        subscribe = self._event_bus.subscribe
        self._subscriptions = [
            subscribe(CallStateChanged, self._on_state_changed),
            subscribe(VoicemailDetected, self._on_provider_report),
            subscribe(VADStartSpeaking, self._on_speech),
            subscribe(VADStopSpeaking, self._on_speech),
            subscribe(STTPartial, self._on_speech),
            subscribe(STTFinal, self._on_speech),
        ]

    def stop(self) -> None:
        for subscription in self._subscriptions:
            subscription.unsubscribe()
        self._subscriptions = []
        self._call_off()

    # ── Who answered ─────────────────────────────────────────────

    async def _on_state_changed(self, event: CallStateChanged) -> None:
        if event.new == OutboundCallState.VOICEMAIL:
            self._line.hold_agent()
            # A task of its own, so that whoever reported the machine does not wait for
            # the message to be spoken.
            self._tasks.create_task(_ANSWER, self._respond(event.call_sid), replace=True)
        elif event.old == OutboundCallState.VOICEMAIL:
            self._call_off()
            if event.new == OutboundCallState.HUMAN:
                await self._line.cut_off_message()

    def _call_off(self) -> None:
        """Let the agent talk again, and stop what is left to do for the machine."""
        self._line.release_agent()
        if not self._hanging_up:
            # This leaves a step alone that is itself the cause, such as an app that
            # stops the session because the message could not be spoken.
            self._tasks.cancel(_ANSWER)

    async def _respond(self, call_sid: str) -> None:
        try:
            await self._silence_bot()
            if isinstance(self._response, LeaveMessage):
                await self._wait_for_end_of_greeting(call_sid)
                logger.info("Voicemail: leaving a message")
                async with asyncio.timeout(_LONGEST_MESSAGE_S):
                    await self._line.say(self._response.text)
                await asyncio.sleep(_LAST_WORD_S)
        except Exception:
            logger.exception("Voicemail: hanging up without having left the message")
        if not self._subscriptions:
            return  # The session has stopped in the meantime, and that ended the call.
        self._hanging_up = True
        try:
            logger.info("Voicemail: hanging up")
            await self._line.hang_up(call_sid, "voicemail")
        finally:
            self._hanging_up = False

    async def _silence_bot(self) -> None:
        try:
            async with asyncio.timeout(_LONGEST_SILENCING_S):
                await self._line.silence_bot()
        except TimeoutError:
            logger.warning("Voicemail: the agent did not stop in time, so the bot goes on")

    # ── The end of the greeting ──────────────────────────────────

    def _on_provider_report(self, event: VoicemailDetected) -> None:
        if event.greeting_ended:
            self._greeting_over_on = event.call_sid
            self._line_changed.set()

    def _on_speech(
        self, event: VADStartSpeaking | VADStopSpeaking | STTPartial | STTFinal
    ) -> None:
        if isinstance(event, VADStartSpeaking | VADStopSpeaking):
            self._machine_is_speaking = isinstance(event, VADStartSpeaking)
        self._last_heard = time.monotonic()
        self._line_changed.set()

    async def _wait_for_end_of_greeting(self, call_sid: str) -> None:
        """Wait until the provider reports the end, or until the line has gone quiet."""
        started = time.monotonic()
        give_up_at = started + self._max_greeting_s
        while self._greeting_over_on != call_sid:
            quiet_at = max(started, self._last_heard) + _QUIET_LINE_S
            wake_at = give_up_at if self._machine_is_speaking else min(quiet_at, give_up_at)
            wait_s = wake_at - time.monotonic()
            if wait_s <= 0:
                return
            self._line_changed.clear()
            try:
                await asyncio.wait_for(self._line_changed.wait(), wait_s)
            except TimeoutError:
                pass


__all__ = ["CallLine", "VoicemailResponder"]
