"""Find the way through a phone menu: the agent picks the keys to press or the words to say."""

from __future__ import annotations

__all__ = [
    "AgentCallback",
    "DTMFDelivery",
    "IVRAction",
    "IVRActionType",
    "IVRDTMFSender",
    "IVRNavigator",
    "IVRNavigatorConfig",
    "InBandDTMFDelivery",
    "classify_ivr_prompt",
    "detect_human_after_ivr",
]

import asyncio
import copy
import inspect
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, Self, runtime_checkable

from easycat._internal.epoch import Epoch, Lease
from easycat._internal.numeric import require_non_negative_number, require_positive_number
from easycat._internal.task_scope import BackgroundTaskScope
from easycat.audio.dtmf_tones import DTMFPlaybackCancelled, DTMFToneConfig
from easycat.events import EventBus, EventSubscription, IVRAction, IVRActionType, STTFinal
from easycat.telephony._ivr_decision import IVRAgentDecision, parse_ivr_agent_decision
from easycat.telephony.dtmf import is_valid_dtmf_output
from easycat.telephony.twiml import twiml_play_digits

if TYPE_CHECKING:
    from easycat.session.media_output import SessionMediaOutput

logger = logging.getLogger(__name__)
_IVR_PROMPT_TIMER_MEMBER = "ivr_prompt_timeout"

# What a phone menu says. ``\b`` keeps "Express 24" from being read as "press 2".
_IVR_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\bpress\s+\d", re.IGNORECASE),
    re.compile(r"\bdial\s+\d", re.IGNORECASE),
    # STT can spell the key. "Just press one of the buttons" is ordinary speech, so a
    # spelled key counts only at the end of a clause or before a word of a menu.
    re.compile(
        r"\b(?:press|dial)\s+"
        r"(?:zero|one|two|three|four|five|six|seven|eight|nine|star|pound|hash)\b"
        r"(?=\s*(?:[.,;:!?]|$)|\s+(?:for|to|if|or|now|when|at|followed)\b)",
        re.IGNORECASE,
    ),
    re.compile(r"say\s+\w+\s+or\s+", re.IGNORECASE),
    re.compile(r"for\s+\w+,?\s+press", re.IGNORECASE),
    re.compile(r"if you know your party", re.IGNORECASE),
    re.compile(r"press\s+(one|1)\s+to\s+accept", re.IGNORECASE),
    re.compile(r"you have a call", re.IGNORECASE),
    re.compile(r"extension.{0,10}dial", re.IGNORECASE),
]

# What a person says after the menu. "Thank you for calling" is not here, because menus
# say it too.
_HUMAN_AFTER_IVR_PATTERNS: list[str] = [
    "how can i help",
    "how may i help",
    "what can i do for you",
    "hi, this is",
    "hello, this is",
]


def classify_ivr_prompt(text: str) -> bool:
    """Return True if *text* looks like an IVR prompt."""
    # Do not let other phrases veto a match: "This call may be recorded. Press 1 for
    # sales." is a menu.
    return any(p.search(text) for p in _IVR_PATTERNS)


def detect_human_after_ivr(text: str) -> bool:
    """Return True if *text* suggests a human answered after IVR navigation."""
    lower = text.lower()
    for phrase in _HUMAN_AFTER_IVR_PATTERNS:
        if phrase in lower:
            return True
    return False


@dataclass
class IVRNavigatorConfig:
    max_depth: int = 10
    prompt_timeout_s: float = 15.0
    agent_timeout_s: float = 10.0
    agent_retry_delay_s: float = 2.0

    def __post_init__(self) -> None:
        if isinstance(self.max_depth, bool) or not isinstance(self.max_depth, int):
            raise ValueError("max_depth must be a positive integer")  # noqa: TRY004 domain-specific validation error
        if self.max_depth <= 0:
            raise ValueError("max_depth must be a positive integer")
        require_positive_number("prompt_timeout_s", self.prompt_timeout_s)
        require_positive_number("agent_timeout_s", self.agent_timeout_s)
        require_non_negative_number("agent_retry_delay_s", self.agent_retry_delay_s)


async def _await_ivr_sender_call(result: object, method: str) -> Any:
    """Await what an :class:`IVRDTMFSender` method returned.

    The protocol's methods return awaitables, but a runtime-checkable protocol
    and a signature check cannot tell a plain ``def`` from a wrapper that
    returns a coroutine. A plain ``def`` that returns ``True`` would otherwise
    fail with an opaque ``await`` error, so name the broken contract instead.
    """
    if not inspect.isawaitable(result):
        raise TypeError(
            f"IVR DTMF sender's {method}() must be async (return an awaitable); "
            f"it returned {type(result).__name__}"
        )
    return await result


@runtime_checkable
class IVRDTMFSender(Protocol):
    """What :class:`IVRNavigator` needs to press keys and speak on a call.

    :class:`InBandDTMFDelivery` and :class:`DTMFDelivery` implement it, and so can a class of
    your own. A sender with a writable ``call_sid`` gets the id of the call there.
    """

    def send_dtmf_with_retry(
        self,
        digits: str,
        *,
        should_continue: Callable[[], bool] | None = None,
    ) -> Awaitable[bool]: ...

    def send_speech(self, text: str) -> Awaitable[bool]: ...


class DTMFDelivery:
    """Press keys through Twilio's REST API, once.

    The request replaces the TwiML of the call, so the media stream ends, and the session
    with it: the bot never hears the next menu. :class:`InBandDTMFDelivery` keeps the call.
    """

    def __init__(
        self,
        *,
        twilio_client: Any = None,
        call_sid: str = "",
        inter_digit_delay: bool = True,
    ) -> None:
        self._client = twilio_client
        self._call_sid = call_sid
        self._inter_digit_delay = inter_digit_delay

    @property
    def call_sid(self) -> str:
        return self._call_sid

    @call_sid.setter
    def call_sid(self, value: str) -> None:
        self._call_sid = value

    async def send_speech(self, text: str) -> bool:
        """Send speech via REST API ``<Say>`` TwiML. Returns True on success."""
        if not self._client or not self._call_sid:
            return False

        from xml.sax.saxutils import escape

        safe_text = escape(text, {'"': "&quot;", "'": "&apos;"})
        twiml = f'<Response><Say>{safe_text}</Say><Pause length="30"/></Response>'

        try:
            await asyncio.to_thread(self._client.calls(self._call_sid).update, twiml=twiml)
            return True
        except Exception:
            logger.exception("Speech delivery failed for call %s", self._call_sid)
            return False

    async def send_dtmf(self, digits: str) -> bool:
        """Send DTMF digits via REST API. Returns True on success."""
        if not self._client or not self._call_sid:
            return False

        # The digits come from the agent and end up in TwiML. One bad character makes
        # all of them suspect, so press nothing rather than a part.
        if not is_valid_dtmf_output(digits):
            logger.warning("Invalid DTMF digits rejected: %r", digits)
            return False

        # Insert W (1-second delay) between digits if inter-digit delay is enabled.
        if self._inter_digit_delay and len(digits) > 1:
            digits = "W".join(digits)

        # Route through the shared output helper for the ``<Play>`` element, then
        # append the keep-alive pause this REST update needs.
        play = twiml_play_digits(digits)
        inner = play[play.index("<Response>") + len("<Response>") : play.index("</Response>")]
        twiml = f'<Response>{inner}<Pause length="30"/></Response>'

        try:
            await asyncio.to_thread(self._client.calls(self._call_sid).update, twiml=twiml)
            return True
        except Exception:
            logger.exception("DTMF delivery failed for call %s", self._call_sid)
            return False

    async def send_dtmf_with_retry(
        self,
        digits: str,
        *,
        should_continue: Callable[[], bool] | None = None,
    ) -> bool:
        """Send DTMF with retry and fallback to speech."""
        if should_continue is not None and not should_continue():
            return False
        success = await self.send_dtmf(digits)
        if not success and (should_continue is None or should_continue()):
            await asyncio.sleep(0.5)
            if should_continue is not None and not should_continue():
                return False
            success = await self.send_dtmf(digits)
        return success


class InBandDTMFDelivery:
    """Press keys as tones on the live call, so that the bot hears the next menu.

    The one in ``OutboundCallConfig.ivr_dtmf_delivery`` only holds the settings: each session
    gets a :meth:`clone`, bound to its own audio. Until then every send returns ``False``.

    ``send_dtmf`` returns when the tones are queued. ``wait_for_playback=True`` waits until
    they were heard, at most for their length plus ``ack_timeout_margin_s``. Running out of
    time still counts as sent, because a retry would press the keys twice.
    """

    def __init__(
        self,
        *,
        tone_config: DTMFToneConfig | None = None,
        inter_digit_delay_ms: int = 0,
        wait_for_playback: bool = False,
        ack_timeout_margin_s: float = 5.0,
    ) -> None:
        if tone_config is not None and not isinstance(tone_config, DTMFToneConfig):
            raise TypeError("tone_config must be a DTMFToneConfig or None")
        if isinstance(inter_digit_delay_ms, bool) or not isinstance(inter_digit_delay_ms, int):
            raise TypeError("inter_digit_delay_ms must be an int")
        if inter_digit_delay_ms < 0:
            raise ValueError("inter_digit_delay_ms must be non-negative")
        if not isinstance(wait_for_playback, bool):
            raise TypeError("wait_for_playback must be a bool")
        require_positive_number("ack_timeout_margin_s", ack_timeout_margin_s)
        self._tone_config = tone_config
        self._inter_digit_delay_ms = inter_digit_delay_ms
        self._wait_for_playback = wait_for_playback
        self._ack_timeout_margin_s = float(ack_timeout_margin_s)
        self._output: SessionMediaOutput | None = None

    @property
    def bound(self) -> bool:
        """Whether a session output is bound."""
        return self._output is not None

    def clone(self) -> Self:
        """Return an unbound copy, so that two calls never share one sender.

        The copy is shallow. Override this in a subclass that keeps state about its call.
        """
        clone = copy.copy(self)
        clone._output = None
        return clone

    def bind_output(self, output: SessionMediaOutput | None) -> None:
        """Bind (or with ``None`` unbind) the session output tones play on."""
        self._output = output

    async def send_dtmf(
        self,
        digits: str,
        *,
        should_continue: Callable[[], bool] | None = None,
    ) -> bool:
        """Play *digits* in-band. Returns True once the tones were accepted.

        *should_continue* is forwarded to ``play_dtmf_tones``: if it returns
        ``False`` while the tones wait behind queued speech or the playout
        fence, no tone is sent and this returns ``False``.
        """
        # Same all-or-nothing whitelist as the REST path, checked before any
        # output access. Never log the digits themselves.
        if not isinstance(digits, str) or not is_valid_dtmf_output(digits):
            logger.warning("Invalid DTMF digits rejected for in-band delivery")
            return False
        output = self._output
        if output is None:
            logger.warning("In-band DTMF delivery has no session output bound")
            return False
        try:
            playback = await output.play_dtmf_tones(
                digits,
                inter_digit_delay_ms=self._inter_digit_delay_ms,
                tone_config=self._tone_config,
                should_continue=should_continue,
            )
            if not self._wait_for_playback:
                return True
            outcome = await playback.wait(playback.duration_ms / 1000 + self._ack_timeout_margin_s)
        except DTMFPlaybackCancelled:
            logger.debug("In-band DTMF delivery called off before any tone was sent")
            return False
        except Exception as exc:  # noqa: BLE001 intentional boundary: report failure
            logger.warning("In-band DTMF delivery failed (%s)", type(exc).__name__)
            return False
        if outcome == "disconnected":
            logger.warning("In-band DTMF tones were cut off: the media stream ended")
            return False
        if outcome == "timeout":
            logger.warning("In-band DTMF playback was not confirmed in time; treating as sent")
        return True

    async def send_dtmf_with_retry(
        self,
        digits: str,
        *,
        should_continue: Callable[[], bool] | None = None,
    ) -> bool:
        """Send the keys once, and never again.

        After a failure, some tones may already be on their way, and a retry would press those
        keys twice.
        """
        if should_continue is not None and not should_continue():
            return False
        return await self.send_dtmf(digits, should_continue=should_continue)

    async def send_speech(self, text: str) -> bool:
        """Speak *text* on the live stream through the session's TTS."""
        output = self._output
        if output is None:
            return False
        try:
            await output.synthesize_bypass(text)
        except Exception as exc:  # noqa: BLE001 intentional boundary: report failure
            logger.warning("In-band IVR speech failed (%s)", type(exc).__name__)
            return False
        return True


# Type alias for the agent callback.
AgentCallback = Callable[[dict[str, object]], Awaitable[Mapping[str, object]]]
_AGENT_CALL_FAILED = object()
_AGENT_CALL_TIMED_OUT = object()


@dataclass(frozen=True)
class _AgentCallbackRaised:
    error: Exception


class IVRNavigator:
    """Listen to a phone menu, and do what the agent says.

    ``agent_callback`` gets ``{"prompt": str, "menu_depth": int, "history": list}`` and
    returns ``{"action": "dtmf" | "speak" | "wait" | "hangup", ...}``.
    """

    def __init__(
        self,
        event_bus: EventBus,
        *,
        agent_callback: AgentCallback | None = None,
        config: IVRNavigatorConfig | None = None,
        dtmf_delivery: IVRDTMFSender | None = None,
    ) -> None:
        self._event_bus = event_bus
        self._agent_callback = agent_callback
        self._config = config or IVRNavigatorConfig()
        self._dtmf_delivery = dtmf_delivery
        # Every inactive -> active transition starts a distinct ownership
        # epoch. Agent callbacks and delivery retries may outlive a call-state
        # transition, so active state alone cannot distinguish old work from a
        # newly activated call.
        self._activation_epoch: Epoch[bool] = Epoch(False)
        self._started = False
        self._subscriptions: list[EventSubscription] = []
        self._menu_depth = 0
        self._history: list[tuple[str, dict[str, str]]] = []
        self._timer_tasks = BackgroundTaskScope(name="ivr-navigator")

    @property
    def menu_depth(self) -> int:
        return self._menu_depth

    @property
    def history(self) -> list[tuple[str, dict[str, str]]]:
        return list(self._history)

    @property
    def _active(self) -> bool:
        """Return the active payload without exposing the epoch mechanism."""
        return self._activation_epoch.capture().value

    # ── Lifecycle ─────────────────────────────────────────────────

    def start(self) -> None:
        if self._started:
            return
        self._subscriptions = [self._event_bus.subscribe(STTFinal, self._on_stt_final)]
        self._started = True

    def stop(self) -> None:
        if not self._started:
            return
        for subscription in self._subscriptions:
            subscription.unsubscribe()
        self.deactivate()
        self._started = False

    def activate(self) -> None:
        if self._activation_epoch.capture().value:
            return
        self._activation_epoch.bump(True)

    def deactivate(self) -> None:
        # Invalidate work before publishing the inactive state. A later
        # activate receives another epoch, so old callbacks stay stale even
        # after navigation becomes active again for a different call.
        self._activation_epoch.bump(False)
        self._timer_tasks.cancel()

    def reset_for_call(self) -> None:
        """Forget the menus of the previous call.

        :meth:`activate` does not do this, because it can run several times in one call.
        """
        self._timer_tasks.cancel()
        self._menu_depth = 0
        self._history.clear()

    @staticmethod
    def _is_current_activation(activation: Lease[bool]) -> bool:
        return activation.value and activation.guard()

    # ── STT handler ───────────────────────────────────────────────

    async def _on_stt_final(self, event: STTFinal) -> None:
        activation = self._activation_epoch.capture()
        if not activation.value:
            return

        self._timer_tasks.cancel()

        # Check if a human answered after IVR navigation.  A human can pick up
        # even when no digits were sent (e.g. agent chose "wait"), so this check
        # does not require menu_depth > 0.
        if detect_human_after_ivr(event.text):
            if not self._is_current_activation(activation):
                return
            await self._event_bus.emit(
                IVRAction(type=IVRActionType.HUMAN_DETECTED, menu_depth=self._menu_depth)
            )
            return

        if not self._agent_callback:
            return

        # Build context for the agent.
        context = {
            "prompt": event.text,
            "menu_depth": self._menu_depth,
            "history": [{"prompt": p, "action": a} for p, a in self._history],
        }

        result = await self._call_agent_with_retry(context, activation)
        if result is _AGENT_CALL_FAILED:
            # Retry path already handled escalation (hangup) or re-arm (wait).
            return
        if not self._is_current_activation(activation):
            return

        await self._apply_agent_decision(
            event.text,
            parse_ivr_agent_decision(result),
            activation,
        )

    async def _apply_agent_decision(
        self,
        prompt: str,
        decision: IVRAgentDecision,
        activation: Lease[bool],
    ) -> None:
        if not self._is_current_activation(activation):
            return
        if decision.advances_menu:
            await self._advance_menu(prompt, decision, activation)
        elif decision.type is IVRActionType.HANGUP:
            await self._escalate_to_hangup(activation)
        else:
            self._start_prompt_timeout(activation)

    async def _advance_menu(
        self,
        prompt: str,
        decision: IVRAgentDecision,
        activation: Lease[bool],
    ) -> None:
        if not self._is_current_activation(activation):
            return
        self._history.append((prompt, decision.history_entry()))
        self._menu_depth += 1
        if self._menu_depth > self._config.max_depth:
            await self._escalate_to_hangup(activation)
            return

        await self._event_bus.emit(decision.to_event(menu_depth=self._menu_depth))
        if not self._is_current_activation(activation):
            return
        self._start_prompt_timeout(activation)
        await self._deliver_dtmf_or_fallback(decision, activation)

    async def _deliver_dtmf_or_fallback(
        self,
        decision: IVRAgentDecision,
        activation: Lease[bool],
    ) -> None:
        if (
            not self._is_current_activation(activation)
            or decision.type is not IVRActionType.DTMF
            or self._dtmf_delivery is None
        ):
            return
        delivered = await _await_ivr_sender_call(
            self._dtmf_delivery.send_dtmf_with_retry(
                decision.payload,
                should_continue=lambda: self._is_current_activation(activation),
            ),
            "send_dtmf_with_retry",
        )
        if not self._is_current_activation(activation) or delivered:
            return
        await self._event_bus.emit(
            IVRAction(
                type=IVRActionType.SPEAK,
                text=decision.payload,
                menu_depth=self._menu_depth,
            )
        )

    async def _call_agent_with_retry(
        self,
        context: dict[str, object],
        activation: Lease[bool],
    ) -> object:
        """Ask the agent, and once more if that fails.

        Returns a private sentinel when both attempts failed, and has then already reacted: after
        a timeout it waits for the next prompt, and after an error it hangs up.
        """
        assert self._agent_callback is not None  # guarded by caller
        first_result = await self._call_agent_once(context, activation)
        if first_result is _AGENT_CALL_FAILED:
            return _AGENT_CALL_FAILED
        if first_result is _AGENT_CALL_TIMED_OUT:
            logger.warning("IVR agent timed out, retrying after delay")
        elif isinstance(first_result, _AgentCallbackRaised):
            logger.warning("IVR agent callback crashed, retrying after delay")
        else:
            return first_result

        await asyncio.sleep(self._config.agent_retry_delay_s)
        if not self._is_current_activation(activation):
            return _AGENT_CALL_FAILED
        retry_result = await self._call_agent_once(context, activation)
        if retry_result is _AGENT_CALL_FAILED:
            return _AGENT_CALL_FAILED
        if retry_result is _AGENT_CALL_TIMED_OUT:
            # Transient: the agent is slow/unreachable. Re-arm the prompt
            # timeout and wait for the next prompt rather than hanging up.
            logger.warning("IVR agent retry timed out")
            self._start_prompt_timeout(activation)
            return _AGENT_CALL_FAILED
        if isinstance(retry_result, _AgentCallbackRaised):
            # Deterministic failure (e.g. a crashing callback) on the retry too:
            # escalate to hangup instead of pointlessly re-arming.
            logger.warning(
                "IVR agent retry crashed; escalating to hangup",
                exc_info=(
                    type(retry_result.error),
                    retry_result.error,
                    retry_result.error.__traceback__,
                ),
            )
            await self._escalate_to_hangup(activation)
            return _AGENT_CALL_FAILED
        return retry_result

    async def _call_agent_once(
        self,
        context: dict[str, object],
        activation: Lease[bool],
    ) -> object:
        """Run one fenced callback attempt and classify its outcome."""
        assert self._agent_callback is not None  # guarded by caller
        if not self._is_current_activation(activation):
            return _AGENT_CALL_FAILED
        try:
            result: object = await asyncio.wait_for(
                self._agent_callback(context),
                timeout=self._config.agent_timeout_s,
            )
        except TimeoutError:
            result = _AGENT_CALL_TIMED_OUT
        except Exception as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
            result = _AgentCallbackRaised(exc)
        if not self._is_current_activation(activation):
            return _AGENT_CALL_FAILED
        return result

    async def _escalate_to_hangup(self, activation: Lease[bool]) -> None:
        """Deactivate navigation and emit a terminal HANGUP action."""
        if not self._is_current_activation(activation):
            return
        menu_depth = self._menu_depth
        self.deactivate()
        await self._event_bus.emit(IVRAction(type=IVRActionType.HANGUP, menu_depth=menu_depth))

    # ── Timeout ───────────────────────────────────────────────────

    def _start_prompt_timeout(self, activation: Lease[bool]) -> None:
        if not self._is_current_activation(activation):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._timer_tasks.create_task(
            _IVR_PROMPT_TIMER_MEMBER,
            self._prompt_timeout_coro(activation),
            replace=True,
        )

    async def _prompt_timeout_coro(self, activation: Lease[bool]) -> None:
        await asyncio.sleep(self._config.prompt_timeout_s)
        if self._is_current_activation(activation):
            await self._event_bus.emit(
                IVRAction(type=IVRActionType.WAIT, menu_depth=self._menu_depth)
            )
