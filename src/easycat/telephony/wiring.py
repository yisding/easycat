"""Outbound / telephony runtime wiring.

Imported LAZILY by :func:`easycat.session._build.build` only when
``telephony`` is set, so a non-telephony session never loads the
outbound stack (state machines, IVR navigator, screening detector, …). The
heavy telephony runtime classes are likewise imported inside the functions
that build the pipeline, preserving the no-eager-telephony-import property
that ``tests/test_public_api.py`` guards.

:func:`create_telephony_helpers` returns a typed :class:`TelephonyHelpers`
bundle — the state machine and screening detector are populated directly as
the helpers are built, so ``build`` and :func:`wire_outbound_pipeline`
never re-scan a ``list[Any]`` with ``isinstance`` to recover them.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from easycat._internal.task_scope import BackgroundTaskScope
from easycat.events import EventBus, EventSubscription, ScreeningResponse, TTSAudio
from easycat.session.actions import SessionActionExecutor

if TYPE_CHECKING:
    from easycat.session._session import Session
    from easycat.telephony.call_state import OutboundCallStateMachine
    from easycat.telephony.compliance import DNCStore
    from easycat.telephony.config import OutboundCallConfig, TelephonyConfig
    from easycat.telephony.ivr import IVRDTMFSender
    from easycat.telephony.outbound import OutboundCallManager
    from easycat.telephony.screening import CallScreeningDetector
    from easycat.telephony.voicemail import VoicemailDetector

logger = logging.getLogger(__name__)
_HOLD_AUDIO_MEMBER = "outbound_hold_audio"
_LONGEST_HANG_UP_S = 10.0


@dataclass
class TelephonyHelpers:
    """Typed result of :func:`create_telephony_helpers`.

    ``helpers`` is the full list the session starts/stops. Typed collaborator
    fields let the wiring connect call-boundary and pipeline behavior without
    re-scanning ``list[Any]`` with ``isinstance``.
    """

    helpers: list[Any] = field(default_factory=list)
    state_machine: OutboundCallStateMachine | None = None
    screening_detector: CallScreeningDetector | None = None
    voicemail_detector: VoicemailDetector | None = None
    ivr_delivery: IVRDTMFSender | None = None
    outbound: OutboundCallConfig | None = None
    #: Places the calls of this session. ``None`` when another part of the app does.
    manager: OutboundCallManager | None = None


def create_telephony_helpers(
    event_bus: EventBus,
    config: TelephonyConfig | None,
) -> TelephonyHelpers:
    result = TelephonyHelpers()
    if config is None:
        return result

    if config.enable_dtmf_aggregator:
        from easycat.telephony.dtmf import DTMFAggregator

        result.helpers.append(DTMFAggregator(event_bus, config.dtmf_aggregator))

    if config.enable_voicemail_detector:
        from easycat.telephony.voicemail import VoicemailDetector

        result.voicemail_detector = VoicemailDetector(event_bus, config.voicemail_detector)
        result.helpers.append(result.voicemail_detector)

    if config.outbound is not None:
        _build_outbound_helpers(event_bus, config.outbound, result, dnc_list=config.dnc_list)

    return result


def create_action_executors(config: TelephonyConfig | None) -> list[SessionActionExecutor]:
    executors: list[SessionActionExecutor] = []
    if config is None:
        return executors
    if config.twilio_actions is not None:
        from easycat.telephony.session_actions import TwilioSessionActionExecutor

        executors.append(TwilioSessionActionExecutor(config.twilio_actions))
    telnyx = config.telnyx_actions
    outbound = config.outbound
    if telnyx is None and outbound is not None and outbound.provider == "telnyx":
        # Telnyx keeps a call open when its audio stream closes, so a session that places
        # calls has to be able to end them.
        from easycat.telephony.session_actions import TelnyxSessionActionConfig

        telnyx = TelnyxSessionActionConfig(
            api_key=outbound.telnyx_api_key, connection_id=outbound.telnyx_connection_id
        )
    if telnyx is not None:
        from easycat.telephony.session_actions import TelnyxSessionActionExecutor

        executors.append(TelnyxSessionActionExecutor(telnyx))
    return executors


def _build_outbound_helpers(
    event_bus: EventBus,
    oc: OutboundCallConfig,
    result: TelephonyHelpers,
    *,
    dnc_list: DNCStore | None = None,
) -> None:
    """Build and wire the outbound call pipeline helpers."""
    from easycat.telephony._outbound_helpers import build_outbound_helpers
    from easycat.telephony.outbound import OutboundCallManager

    built = build_outbound_helpers(
        event_bus,
        oc,
        manager_cls=OutboundCallManager,
        dnc_list=dnc_list,
    )
    result.helpers.extend(built.helpers)
    result.state_machine = built.state_machine
    result.screening_detector = built.screening_detector
    result.ivr_delivery = built.ivr_delivery
    result.outbound = oc
    result.manager = built.manager
    if result.voicemail_detector is not None:
        result.voicemail_detector.set_call_boundary_acceptor(
            built.state_machine.accepts_call_initiation
        )


class _OutboundPipelineWiring:
    """Encapsulates mutable state for the outbound pipeline callbacks.

    Replaces bare closures with ``nonlocal`` to avoid unsynchronized
    access to ``_hold_audio_task`` from concurrent async callbacks.
    """

    def __init__(
        self,
        session: Session,
        event_bus: EventBus,
        screening_detector: CallScreeningDetector | None = None,
    ) -> None:
        self._session = session
        self._event_bus = event_bus
        self._screening_detector = screening_detector
        self._lock = asyncio.Lock()
        self._hold_audio_tasks = BackgroundTaskScope(name="outbound-pipeline")
        self._hold_audio_task: asyncio.Task[None] | None = None
        self._screening_subscription: EventSubscription | None = None

    def start(self) -> None:
        """Subscribe the outbound callbacks for the active session lifecycle."""
        if self._screening_subscription is not None:
            return
        self._screening_subscription = self._event_bus.subscribe(
            ScreeningResponse,
            self._on_screening_response,
        )

    def stop(self) -> None:
        """Detach callbacks and cancel hold audio owned by this wiring."""
        subscription = self._screening_subscription
        self._screening_subscription = None
        if subscription is not None:
            subscription.unsubscribe()

        task = self._hold_audio_task
        self._hold_audio_task = None
        self._hold_audio_tasks.cancel(_HOLD_AUDIO_MEMBER)
        if task is None or task.done():
            return
        try:
            current_task = asyncio.current_task()
        except RuntimeError:
            current_task = None
        if task is not current_task:
            task.cancel()

    async def flush_gated_audio(self, events: list[TTSAudio]) -> None:
        async with self._lock:
            task = self._hold_audio_task
            if task is not None and not task.done():
                self._hold_audio_tasks.cancel(_HOLD_AUDIO_MEMBER)
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    current_task = asyncio.current_task()
                    if current_task is not None and current_task.cancelling():
                        raise
                except Exception:  # noqa: BLE001, S110 intentional boundary or best-effort cleanup
                    pass
                if self._hold_audio_task is task:
                    self._hold_audio_task = None
        await self._session.replay_gated_audio(events)

    def play_hold_audio(self, text: str) -> None:
        if self._screening_subscription is None:
            return

        async def _synthesize_hold() -> None:
            try:
                await self._session.synthesize_bypass(text)
            except Exception:
                logger.exception("Hold audio synthesis failed")
            finally:
                if self._hold_audio_task is asyncio.current_task():
                    self._hold_audio_task = None

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            logger.warning("No running event loop — hold audio skipped")
            return

        # This synchronous callback cannot acquire the async flush lock. The
        # named scope still makes replacement deterministic, while flush()
        # captures one handle and only clears that same generation.
        self._hold_audio_task = self._hold_audio_tasks.create_task(
            _HOLD_AUDIO_MEMBER,
            _synthesize_hold(),
            replace=True,
        )

    async def _on_screening_response(self, event: ScreeningResponse) -> None:
        detector = self._screening_detector
        if event.mode == "agent" and detector is not None:
            try:
                response_text = await self._session.prompt_agent(
                    "The callee's phone is screening this outbound call. "
                    "Provide only a brief caller identification for the screening service. "
                    "Do not use tools or take external actions for this screening reply.",
                    role="system",
                    speak=False,
                )
                in_time = detector.notify_agent_responded()
                fallback_spoken = not in_time and detector.screening_response
                if response_text and not fallback_spoken:
                    await self._session.synthesize_bypass(response_text)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Agent-mode screening response failed, using static fallback")
                if detector.screening_response:
                    await self._session.synthesize_bypass(detector.screening_response)
        elif event.text:
            await self._session.synthesize_bypass(event.text)


def _log_late_failure(request: asyncio.Task[None]) -> None:
    if not request.cancelled() and (error := request.exception()) is not None:
        logger.warning("The request to hang up failed: %s", error)


class _SessionLine:
    """The call as :class:`~easycat.telephony._voicemail_responder.VoicemailResponder` sees it."""

    def __init__(
        self,
        session: Session,
        machine: OutboundCallStateMachine,
        manager: OutboundCallManager | None,
    ) -> None:
        self._session = session
        self._machine = machine
        self._manager = manager

    def hold_agent(self) -> None:
        self._session.agent_on_hold = True

    def release_agent(self) -> None:
        self._session.agent_on_hold = False

    async def silence_bot(self) -> None:
        await self._session.silence_bot()

    async def cut_off_message(self) -> None:
        await self._session.cut_off_speech()

    async def say(self, text: str) -> None:
        await self._session.synthesize_bypass(text)
        await self._session.await_playout()

    async def hang_up(self, call_sid: str, reason: str) -> None:
        if self._manager is not None and self._manager.owns_call(call_sid):
            # The request cannot be cancelled, so it is left behind when it takes too long.
            request = asyncio.create_task(self._manager.hangup_call(call_sid))
            await asyncio.wait({request}, timeout=_LONGEST_HANG_UP_S)
            if request.done() and request.exception() is None:
                # The provider's own report comes later, maybe after the next call began.
                await self._machine.end_call(call_sid)
                return
            request.add_done_callback(_log_late_failure)
            logger.error("The phone provider did not hang up, so the session ends")
        await self._session.end_call(reason=reason)


def _bind_in_band_ivr_delivery(session: Session, delivery: object) -> None:
    """Point a per-session in-band IVR sender at this session's media output."""
    if delivery is None:
        return
    from easycat.telephony.ivr import InBandDTMFDelivery

    if isinstance(delivery, InBandDTMFDelivery):
        from easycat.session.media_output import SessionMediaOutput

        delivery.bind_output(SessionMediaOutput(session))


def wire_outbound_pipeline(
    session: Session,
    helpers: TelephonyHelpers,
    event_bus: EventBus,
) -> _OutboundPipelineWiring:
    """Connect the outbound call state machine to the session pipeline.

    Wires the classification gate flush/hold callbacks, the screening response
    handler and the answer to a voicemail, so that TTS audio is buffered, replayed,
    and the bot responds to whatever picks up. Reads ``helpers.state_machine`` and
    ``helpers.screening_detector`` directly — no ``isinstance`` re-scan. A
    per-session in-band IVR sender (``helpers.ivr_delivery``) is bound to this
    session's media output so IVR key presses play on its live stream.
    """
    sm = helpers.state_machine
    assert sm is not None  # only called when an outbound state machine exists

    wiring = _OutboundPipelineWiring(
        session,
        event_bus,
        helpers.screening_detector,
    )

    sm.set_gate_flush_callback(wiring.flush_gated_audio)
    sm.gate.set_hold_audio_callback(wiring.play_hold_audio)
    _bind_in_band_ivr_delivery(session, helpers.ivr_delivery)
    if helpers.manager is not None:
        helpers.manager.session_is_over = lambda: not session.is_running
    line = _SessionLine(session, sm, helpers.manager)
    sm.set_max_duration_hangup(lambda call_sid: line.hang_up(call_sid, "max_duration"))
    session_helpers: list[Any] = [wiring]
    outbound = helpers.outbound
    if outbound is not None and outbound.on_voicemail is not None:
        from easycat.telephony._voicemail_responder import VoicemailResponder

        session_helpers.append(
            VoicemailResponder(
                event_bus,
                outbound.on_voicemail,
                line=line,
                max_greeting_s=outbound.voicemail_detection.detection_timeout_s,
            )
        )
    helpers.helpers.extend(session_helpers)
    session.telephony.helpers.extend(session_helpers)
    return wiring
