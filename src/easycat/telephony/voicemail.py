"""Work out who or what answered a call: a person, a machine, or no way to tell.

The phone provider sends its own verdict (``parse_twilio_amd_webhook``, and
``telnyx_webhooks`` for Telnyx). ``classify_greeting`` judges the words of the greeting.
``STTAMDFusionClassifier`` weighs the two against each other.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any, Literal

from easycat._internal.task_scope import BackgroundTaskScope
from easycat.events import (
    CallAnswered,
    CallInitiated,
    CallScreening,
    EventBus,
    EventSubscription,
    STTFinal,
    VoicemailDetected,
)

logger = logging.getLogger(__name__)
_POST_SCREENING_TIMER_MEMBER = "post_screening_voicemail_timeout"
_STT_AMD_TIMEOUT_TASK = "stt_amd_timeout"
# Once the greeting is over, its last words are a moment away.
_LAST_WORDS_TIMEOUT_S = 1.5
_CallBoundaryAcceptor = Callable[[str, str], bool]


VoicemailResult = Literal["human", "machine", "unknown"]

# Twilio AnsweredBy values -> EasyCat result mapping
TWILIO_AMD_MAP: dict[str, VoicemailResult] = {
    "human": "human",
    "machine_start": "machine",
    "machine_end_beep": "machine",
    "machine_end_silence": "machine",
    "machine_end_other": "machine",
    "fax": "machine",
    "unknown": "unknown",
}

# Telnyx answering_machine_detection result tokens -> EasyCat result mapping
TELNYX_AMD_MAP: dict[str, VoicemailResult] = {
    "human": "human",
    "human_residence": "human",
    "human_business": "human",
    "machine": "machine",
    "machine_greeting": "machine",
    "machine_beep": "machine",
    "machine_silence": "machine",
    "fax": "machine",
    "fax_detected": "machine",
    "beep": "machine",
    "unknown": "unknown",
}


def parse_twilio_amd_webhook(
    params: dict[str, Any], *, session_id: str | None = None
) -> VoicemailDetected | None:
    """Read Twilio's report on who answered, or return ``None`` when it holds none.

    Twilio posts it as form data to ``AsyncAmdStatusCallback``, with the verdict in
    ``AnsweredBy``. It is not part of the media stream.
    """
    answered_by = params.get("AnsweredBy", "")
    if not isinstance(answered_by, str) or not answered_by:
        return None

    verdict = answered_by.lower()
    call_sid = params.get("CallSid", "")
    return VoicemailDetected(
        result=TWILIO_AMD_MAP.get(verdict, "unknown"),
        # Twilio takes some people for machines, so its verdict is weighed against the
        # words that are heard. A beep is proof.
        source="detector" if verdict == "machine_end_beep" else "",
        call_sid=call_sid if isinstance(call_sid, str) else "",
        greeting_ended=verdict.startswith("machine_end_"),
        session_id=session_id,
    )


# ── STT-based greeting classification ──────────────────────────────

_VOICEMAIL_PHRASES: list[str] = [
    "leave a message",
    "leave me a message",
    "not available right now",
    "not available to take your call",
    "can't come to the phone",
    "cannot come to the phone",
    "you've reached",
    "you have reached",
    "voicemail box",
    "mailbox is full",
    "cannot accept messages",
    "at the tone",
    "after the beep",
    "after the tone",
    "record your message",
    "the person you are trying to reach",
    "the google subscriber",
    "subscriber you are trying to reach",
    "please try again later",
    "press 1 to leave a callback",
    "if you know your party's extension",
]

# A recording never asks these. "She's not available right now, can I take a message?"
_QUESTIONS_TO_A_CALLER: list[str] = [
    "can i help",
    "may i help",
    "can i take a message",
    "would you like to leave a message",
    "do you want to leave a message",
    "who is this",
    "who's calling",
    "who is calling",
]
_RECORDING_WORDS: list[str] = ["tone", "beep", "mailbox", "voicemail", "press "]

_HUMAN_PHRASES: list[str] = [
    "hello?",
    "what's up",
    "who is this",
    "how can i help",
    "speaking",
    "yes?",
    "yeah?",
]

# Smart-formatting STT can emit a typographic apostrophe in contractions
# ("You\u2019ve reached"); fold the variants onto the ASCII apostrophe the
# phrase lists use (gh 1362).
_APOSTROPHE_VARIANTS = str.maketrans(dict.fromkeys("\u2018\u2019\u02bc", "'"))


def classify_greeting(text: str) -> Literal["human", "machine", "unknown"]:
    """Classify a greeting transcript as ``"human"``, ``"machine"``, or ``"unknown"``.

    Uses phrase-matching heuristics on the transcribed greeting text.
    """
    if not text or not text.strip():
        return "unknown"

    lower = text.lower().strip().translate(_APOSTROPHE_VARIANTS)

    # Very short ambiguous greetings.
    if len(lower) <= 3:
        return "unknown"

    if any(question in lower for question in _QUESTIONS_TO_A_CALLER) and not any(
        word in lower for word in _RECORDING_WORDS
    ):
        return "human"

    for phrase in _VOICEMAIL_PHRASES:
        if phrase in lower:
            return "machine"

    # "Hello?" with a question mark or short conversational openers.
    for phrase in _HUMAN_PHRASES:
        if phrase in lower:
            return "human"

    # Double-hello pattern: "Hello? ... Hello?" is human, not machine.
    if lower.count("hello") >= 2 and len(lower) < 40:
        return "human"

    return "unknown"


# ── Post-screening voicemail detection ────────────────────────────


class PostScreeningVoicemailDetector:
    """Detects voicemail after call screening completes.

    When screening is detected, the initial voicemail/AMD classification
    may have already fired for the screening prompt. This detector watches
    for a subsequent greeting after screening and applies the greeting
    classifier to determine whether it went to voicemail or a human picked up.

    Subscribes to ``STTFinal`` events. After activation (by screening),
    classifies the next greeting-length utterance. Falls back to ``"unknown"``
    if no decisive classification is made within ``timeout_s``.
    """

    def __init__(
        self,
        event_bus: EventBus,
        *,
        timeout_s: float = 15.0,
        call_boundary_acceptor: _CallBoundaryAcceptor | None = None,
    ) -> None:
        self._event_bus = event_bus
        self._timeout_s = timeout_s
        self._call_boundary_acceptor = call_boundary_acceptor
        self._call_sid = ""
        self._active = False
        self._started = False
        self._subscriptions: list[EventSubscription] = []
        self._classified = False
        self._timer_tasks = BackgroundTaskScope(name="post-screening-voicemail")
        self._timeout_task: asyncio.Task[None] | None = None

    @property
    def active(self) -> bool:
        return self._active

    def start(self) -> None:
        if self._started:
            return
        self._subscriptions = [
            self._event_bus.subscribe(CallInitiated, self._on_call_initiated),
            self._event_bus.subscribe(CallScreening, self._on_screening),
            self._event_bus.subscribe(STTFinal, self._on_stt_final),
        ]
        self._started = True

    def stop(self) -> None:
        if self._started:
            for subscription in self._subscriptions:
                subscription.unsubscribe()
        self._cancel_timeout()
        self._started = False
        self._call_sid = ""
        self._active = False
        self._classified = False

    def _cancel_timeout(self) -> None:
        task = self._timeout_task
        if task is None:
            return
        self._timer_tasks.cancel(_POST_SCREENING_TIMER_MEMBER)
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        if task is not current and not task.done():
            task.cancel()
        if task is not current:
            self._timeout_task = None

    async def _on_call_initiated(self, event: CallInitiated) -> None:
        if not event.call_sid or event.call_sid == self._call_sid:
            return
        if self._call_boundary_acceptor is not None and not self._call_boundary_acceptor(
            event.call_sid, self._call_sid
        ):
            return
        self._cancel_timeout()
        self._call_sid = event.call_sid
        self._active = False
        self._classified = False

    async def _on_screening(self, event: CallScreening) -> None:
        if self._call_sid and event.call_sid != self._call_sid:
            return
        self.activate(call_sid=event.call_sid)

    def activate(self, *, call_sid: str = "") -> None:
        """Start watching for post-screening greeting."""
        if call_sid:
            self._call_sid = call_sid
        self._active = True
        self._classified = False
        self._cancel_timeout()
        self._start_timeout()

    def _start_timeout(self) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._timeout_task = self._timer_tasks.create_task(
            _POST_SCREENING_TIMER_MEMBER,
            self._timeout_coro(),
            replace=True,
        )

    async def _timeout_coro(self) -> None:
        """Fall back to 'unknown' if no decisive classification within timeout."""
        try:
            await asyncio.sleep(self._timeout_s)
            if self._active and not self._classified:
                self._classified = True
                self._active = False
                logger.info("PostScreeningVoicemailDetector timed out — emitting unknown")
                await self._event_bus.emit(
                    VoicemailDetected(
                        result="unknown",
                        source="fusion",
                        call_sid=self._call_sid,
                    )
                )
        finally:
            if self._timeout_task is asyncio.current_task():
                self._timeout_task = None

    async def _on_stt_final(self, event: STTFinal) -> None:
        if not self._active or self._classified:
            return

        text = event.text.strip()
        if not text:
            return

        result = classify_greeting(text)
        if result == "unknown":
            return  # Not enough signal yet.

        self._classified = True
        self._active = False
        self._cancel_timeout()
        # Emit with source="fusion" so downstream consumers that filter on
        # expect_fused (OutboundCallStateMachine)
        # accept the event without waiting for the AMD fallback timer.
        await self._event_bus.emit(
            VoicemailDetected(result=result, source="fusion", call_sid=self._call_sid)
        )


# ── STT + AMD fusion classifier ──────────────────────────────────


class STTAMDFusionClassifier:
    """Fuses AMD webhook results with STT-based greeting classification.

    When AMD arrives first, it takes effect. If STT classification arrives
    first, it takes effect. When both arrive, the configured priority wins.

    Emits a single ``VoicemailDetected`` based on the fused result.
    """

    def __init__(
        self,
        event_bus: EventBus,
        *,
        prefer_stt: bool = True,
        stt_timeout_s: float = 5.0,
        call_boundary_acceptor: _CallBoundaryAcceptor | None = None,
    ) -> None:
        self._event_bus = event_bus
        self._prefer_stt = prefer_stt
        self._stt_timeout_s = stt_timeout_s
        self._words_timeout_s = stt_timeout_s
        self._call_boundary_acceptor = call_boundary_acceptor

        self._amd_result: VoicemailResult | None = None
        self._stt_result: VoicemailResult | None = None
        self._call_sid: str = ""
        self._emitted = False
        self._started = False
        self._subscriptions: list[EventSubscription] = []
        self._call_answered = False
        self._screening_active = False
        self._tasks = BackgroundTaskScope()
        self._timeout_task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._started:
            return
        self._subscriptions = [
            self._event_bus.subscribe(CallInitiated, self._on_call_initiated),
            self._event_bus.subscribe(CallAnswered, self._on_call_answered),
            self._event_bus.subscribe(VoicemailDetected, self._on_voicemail_detected),
            self._event_bus.subscribe(STTFinal, self._on_stt_final),
            self._event_bus.subscribe(CallScreening, self._on_screening),
        ]
        self._started = True

    def stop(self) -> None:
        if self._started:
            for subscription in self._subscriptions:
                subscription.unsubscribe()
        self._cancel_timeout()
        self._started = False
        self._amd_result = None
        self._stt_result = None
        self._emitted = False
        self._call_answered = False
        self._screening_active = False
        self._words_timeout_s = self._stt_timeout_s
        self._call_sid = ""

    async def _on_call_initiated(self, event: CallInitiated) -> None:
        """Reset classification state for a new outbound call."""
        if not event.call_sid or event.call_sid == self._call_sid:
            return
        if self._call_boundary_acceptor is not None and not self._call_boundary_acceptor(
            event.call_sid, self._call_sid
        ):
            return
        self._cancel_timeout(detach_current=True)
        self._amd_result = None
        self._stt_result = None
        self._emitted = False
        self._call_answered = False
        self._screening_active = False
        self._words_timeout_s = self._stt_timeout_s
        self._call_sid = event.call_sid

    def _cancel_timeout(self, *, detach_current: bool = False) -> None:
        task = self._timeout_task
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        if task is current:
            if detach_current:
                # A fused-event subscriber can synchronously start the next
                # call while this old timeout is still dispatching. Detach its
                # name so the new call can arm an independent timeout; the old
                # task continues its already-in-progress event delivery.
                self._tasks.cancel(_STT_AMD_TIMEOUT_TASK)
                if self._timeout_task is task:
                    self._timeout_task = None
                return
            # The timeout owns its own fusion emission. Keep it registered
            # until that emission settles so stop() can still cancel a blocked
            # subscriber instead of permitting a stale post-stop result.
            return
        self._tasks.cancel(_STT_AMD_TIMEOUT_TASK)
        if self._timeout_task is task:
            self._timeout_task = None

    async def _on_call_answered(self, event: CallAnswered) -> None:
        if self._call_sid and event.call_sid != self._call_sid:
            return
        if event.call_sid:
            self._call_sid = event.call_sid
        self._call_answered = True

    async def _on_screening(self, event: CallScreening) -> None:
        """Cancel AMD-only fallback and stop STT classification when screening is detected."""
        if self._call_sid and event.call_sid != self._call_sid:
            return
        self._cancel_timeout()
        self._screening_active = True

    async def _on_voicemail_detected(self, event: VoicemailDetected) -> None:
        """Receive AMD result (upstream VoicemailDetected)."""
        if self._emitted:
            return
        if event.source == "fusion":
            return  # Our own emissions.
        if event.source and self._call_answered:
            return  # Final without us. An earlier one waits here for the call to start.
        if self._screening_active:
            # The provider took the phone that asks who is calling for a machine.
            return
        if event.call_sid and self._call_sid and event.call_sid != self._call_sid:
            logger.debug(
                "Ignoring voicemail classification for %s; active call is %s",
                event.call_sid,
                self._call_sid,
            )
            return
        if event.call_sid:
            self._call_sid = event.call_sid
        self._amd_result = event.result
        if event.greeting_ended:
            self._words_timeout_s = min(self._stt_timeout_s, _LAST_WORDS_TIMEOUT_S)
            self._cancel_timeout()
        await self._try_fuse()

    async def _on_stt_final(self, event: STTFinal) -> None:
        """Classify greeting text via STT."""
        if self._emitted or self._screening_active or not self._call_answered:
            return
        text = event.text.strip()
        if not text:
            return
        result = classify_greeting(text)
        if result == "unknown":
            return
        self._stt_result = result
        await self._try_fuse()

    async def _try_fuse(self) -> None:
        """Attempt to produce a fused classification."""
        if self._emitted:
            return

        # If both signals available, fuse them.
        if self._amd_result is not None and self._stt_result is not None:
            # Agreement — easy.
            if self._amd_result == self._stt_result:
                await self._emit(self._amd_result)
            elif self._amd_result == "unknown":
                # A signal that could not classify never wins over one that
                # could, whatever the configured preference.
                await self._emit(self._stt_result)
            else:
                # Disagreement — use preference.
                winner = self._stt_result if self._prefer_stt else self._amd_result
                await self._emit(winner)
            return

        # With only AMD, wait for STT and use AMD after the timeout (gh 997).
        if self._amd_result is not None:
            if self._stt_result is None and not self._tasks.active(_STT_AMD_TIMEOUT_TASK):
                # Start timeout to wait for STT.
                self._start_timeout()
            return

        if self._stt_result is not None:
            # STT classified before AMD arrived — emit immediately.
            await self._emit(self._stt_result)

    async def _emit(self, result: VoicemailResult, *, latch: bool = True) -> None:
        if self._emitted:
            return
        if latch:
            self._emitted = True
        self._cancel_timeout()
        await self._event_bus.emit(
            VoicemailDetected(result=result, source="fusion", call_sid=self._call_sid)
        )

    def _start_timeout(self) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        task = self._tasks.create_task(
            _STT_AMD_TIMEOUT_TASK,
            self._timeout_coro(),
            replace=True,
        )
        self._timeout_task = task
        task.add_done_callback(self._clear_timeout_task)

    def _clear_timeout_task(self, task: asyncio.Task[None]) -> None:
        if self._timeout_task is task:
            self._timeout_task = None

    async def _timeout_coro(self) -> None:
        """Timeout waiting for STT — use AMD result alone."""
        try:
            await asyncio.sleep(self._words_timeout_s)
            if self._emitted or self._amd_result is None:
                return
            # "unknown" ends the wait but decides nothing, so it is published without
            # latching: words that arrive later can still settle the matter.
            await self._emit(self._amd_result, latch=self._amd_result != "unknown")
        except asyncio.CancelledError:
            pass
