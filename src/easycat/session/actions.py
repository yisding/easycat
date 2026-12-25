"""Typed session actions and the queue used by agent tools.

A tool cannot reach the live :class:`~easycat.session._session.Session`. It puts an
action in the :class:`SessionActions` of the session instead, and the session carries
it out after the current turn, with the first executor that knows it.

``VoiceApp(agent, session_actions=SessionActions)`` gives each conversation its own
queue. A tool of an OpenAI Agents SDK agent finds it in ``ctx.context``, and a PydanticAI
tool in ``ctx.deps``::

    @function_tool
    def hang_up(ctx: RunContextWrapper[SessionActions]) -> str:
        ctx.context.end_call(reason="the caller said goodbye")
        return "Say goodbye."
"""

from __future__ import annotations

import enum
import logging
import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Any, ClassVar, Protocol
from uuid import uuid4

from easycat.audio.dtmf_tones import (
    MAX_DTMF_DIGITS,
    MAX_DTMF_INTER_DIGIT_DELAY_MS,
    VALID_DTMF_OUTPUT_CHARS,
)
from easycat.events import SessionActionResult

logger = logging.getLogger(__name__)


def _validate_dtmf_digits(digits: str, *, field_name: str) -> None:
    if not isinstance(digits, str):
        raise TypeError(f"{field_name} must be a str")
    if len(digits) > MAX_DTMF_DIGITS:
        raise ValueError(f"DTMF digits must be {MAX_DTMF_DIGITS} characters or fewer")
    invalid = sorted(set(digits) - VALID_DTMF_OUTPUT_CHARS)
    if invalid:
        raise ValueError(
            f"DTMF digits for {field_name} contain unsupported characters {invalid!r}; "
            "allowed: 0-9 * # A-D w W"
        )


class SessionActionType(enum.StrEnum):
    """Types of session-level actions that tools can request."""

    END_CALL = "end_call"
    TRANSFER_CALL = "transfer_call"
    SEND_DTMF = "send_dtmf"
    SEND_SMS = "send_sms"
    ADD_TO_DNC = "add_to_dnc"
    REMOVE_FROM_DNC = "remove_from_dnc"
    CUSTOM = "custom"


@dataclass(frozen=True, slots=True)
class SessionAction:
    """Base class for queued session actions."""

    action_type: ClassVar[SessionActionType]

    id: str = field(default_factory=lambda: uuid4().hex, kw_only=True)
    no_interrupt: bool = field(default=False, kw_only=True)

    @property
    def type(self) -> SessionActionType:
        return type(self).action_type


@dataclass(frozen=True, slots=True)
class EndCallAction(SessionAction):
    """Request that the session end after the current turn."""

    action_type: ClassVar[SessionActionType] = SessionActionType.END_CALL

    reason: str = ""


@dataclass(frozen=True, slots=True)
class TransferPlan:
    """Provider-neutral transfer options."""

    client_message: str = ""
    post_dial_digits: str = ""
    caller_id: str | None = None

    def __post_init__(self) -> None:
        _validate_dtmf_digits(self.post_dial_digits, field_name="post_dial_digits")


@dataclass(frozen=True, slots=True)
class TransferCallAction(SessionAction):
    """Request that the call transfer to another destination."""

    action_type: ClassVar[SessionActionType] = SessionActionType.TRANSFER_CALL

    target: str = ""
    reason: str = ""
    plan: TransferPlan = field(default_factory=TransferPlan)


@dataclass(frozen=True, slots=True)
class SendDTMFAction(SessionAction):
    """Request that DTMF digits be sent on the call."""

    action_type: ClassVar[SessionActionType] = SessionActionType.SEND_DTMF

    digits: str = ""
    inter_digit_delay_ms: int = 1000

    def __post_init__(self) -> None:
        _validate_dtmf_digits(self.digits, field_name="digits")
        if not 0 <= self.inter_digit_delay_ms <= MAX_DTMF_INTER_DIGIT_DELAY_MS:
            raise ValueError(
                f"DTMF inter_digit_delay_ms must be between 0 and {MAX_DTMF_INTER_DIGIT_DELAY_MS}"
            )


@dataclass(frozen=True, slots=True)
class SendSMSAction(SessionAction):
    """Request that the system send an SMS message."""

    action_type: ClassVar[SessionActionType] = SessionActionType.SEND_SMS

    to: str = ""
    body: str = ""


@dataclass(frozen=True, slots=True)
class AddToDNCAction(SessionAction):
    """Request that a phone number be added to the session Do-Not-Call list."""

    action_type: ClassVar[SessionActionType] = SessionActionType.ADD_TO_DNC

    number: str = ""
    reason: str = ""


@dataclass(frozen=True, slots=True)
class RemoveFromDNCAction(SessionAction):
    """Request that a phone number be removed from the session Do-Not-Call list."""

    action_type: ClassVar[SessionActionType] = SessionActionType.REMOVE_FROM_DNC

    number: str = ""
    reason: str = ""


@dataclass(frozen=True, slots=True)
class CustomAction(SessionAction):
    """User-defined session action with arbitrary payload."""

    action_type: ClassVar[SessionActionType] = SessionActionType.CUSTOM

    name: str = ""
    payload: dict[str, Any] = field(default_factory=dict)


class SessionActionExecutor(Protocol):
    """Provider-neutral execution protocol for session actions."""

    def supports(self, action: SessionAction) -> bool: ...

    async def execute(self, session: Any, action: SessionAction) -> SessionActionResult: ...


class SessionActions:
    """Thread-safe queue used by agent tools to request session actions."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._queue: deque[SessionAction] = deque()
        self._no_interrupt = False

    def enqueue(self, action: SessionAction) -> None:
        """Append a pre-built action object to the queue."""
        with self._lock:
            if action.no_interrupt:
                self._no_interrupt = True
            self._queue.append(action)

    def end_call(
        self,
        *,
        reason: str = "",
        no_interrupt: bool = True,
    ) -> None:
        self.enqueue(
            EndCallAction(
                reason=reason,
                no_interrupt=no_interrupt,
            )
        )

    def transfer_call(
        self,
        target: str,
        *,
        reason: str = "",
        plan: TransferPlan | None = None,
        no_interrupt: bool = True,
    ) -> None:
        self.enqueue(
            TransferCallAction(
                target=target,
                reason=reason,
                plan=plan or TransferPlan(),
                no_interrupt=no_interrupt,
            )
        )

    def send_dtmf(
        self,
        digits: str,
        *,
        inter_digit_delay_ms: int = 1000,
        no_interrupt: bool = False,
    ) -> None:
        self.enqueue(
            SendDTMFAction(
                digits=digits,
                inter_digit_delay_ms=inter_digit_delay_ms,
                no_interrupt=no_interrupt,
            )
        )

    def send_sms(
        self,
        to: str,
        body: str,
        *,
        no_interrupt: bool = False,
    ) -> None:
        self.enqueue(SendSMSAction(to=to, body=body, no_interrupt=no_interrupt))

    def add_to_dnc(
        self,
        number: str | None = None,
        *,
        reason: str = "",
        no_interrupt: bool = False,
    ) -> None:
        """Put a number on ``session.dnc_list``, the Do-Not-Call list, after this turn.

        Without ``number`` it is the one of the caller, which the agent need not
        know. If there is no number or no list, a warning is logged and nothing
        happens. Give the agent a tool for it. Example (OpenAI Agents SDK)::

            from agents import RunContextWrapper, function_tool
            from easycat import SessionActions

            @function_tool
            def stop_calling(ctx: RunContextWrapper[SessionActions]) -> str:
                \"\"\"Add the current caller to the do-not-call list on request.\"\"\"
                ctx.context.add_to_dnc(reason="caller requested")
                return "Understood — you won't be called again."
        """
        self.enqueue(AddToDNCAction(number=number or "", reason=reason, no_interrupt=no_interrupt))

    def remove_from_dnc(
        self,
        number: str | None = None,
        *,
        reason: str = "",
        no_interrupt: bool = False,
    ) -> None:
        """Take a number off ``session.dnc_list``, the way :meth:`add_to_dnc` puts it on."""
        self.enqueue(
            RemoveFromDNCAction(number=number or "", reason=reason, no_interrupt=no_interrupt)
        )

    def request(
        self,
        name: str,
        *,
        payload: dict[str, Any] | None = None,
        no_interrupt: bool = False,
    ) -> None:
        self.enqueue(CustomAction(name=name, payload=payload or {}, no_interrupt=no_interrupt))

    def drain(self, *, preserve_no_interrupt: bool = False) -> list[SessionAction]:
        """Remove and return all queued actions.

        ``preserve_no_interrupt`` keeps the caller from interrupting them until
        :meth:`clear_no_interrupt`.
        """
        with self._lock:
            actions = list(self._queue)
            self._queue.clear()
            if not preserve_no_interrupt:
                self._no_interrupt = False
            return actions

    def peek_next(self) -> SessionAction | None:
        """Return the oldest queued action without removing it."""
        with self._lock:
            return self._queue[0] if self._queue else None

    def pop_next(self) -> SessionAction | None:
        """Remove and return the oldest queued action.

        Take them one by one: the actions of a cancelled turn that are still in
        the queue are reported as failed, and any that left it would be lost.
        """
        with self._lock:
            return self._queue.popleft() if self._queue else None

    def clear_no_interrupt(self) -> None:
        """Let the caller interrupt again, unless a queued action forbids it."""
        with self._lock:
            self._no_interrupt = any(action.no_interrupt for action in self._queue)

    @property
    def has_pending(self) -> bool:
        with self._lock:
            return bool(self._queue)

    @property
    def no_interrupt(self) -> bool:
        with self._lock:
            return self._no_interrupt


def _current_caller_number(session: Any) -> str:
    """The number of the caller, even if ``caller_id_exposure`` hides it from the agent."""
    caller_id = getattr(session, "_caller_id", None)
    identity = getattr(caller_id, "private_identity", None) if caller_id is not None else None
    return identity.caller_number if identity is not None else ""


@dataclass(slots=True)
class CoreSessionActionExecutor(SessionActionExecutor):
    """The actions that need no phone provider. Every session has this executor."""

    def supports(self, action: SessionAction) -> bool:
        return isinstance(action, EndCallAction | AddToDNCAction | RemoveFromDNCAction)

    async def execute(self, session: Any, action: SessionAction) -> SessionActionResult:
        if isinstance(action, EndCallAction):
            logger.info("Agent requested end_call: reason=%s", action.reason)
            return SessionActionResult(stop_session=True, metadata={"reason": action.reason})
        if isinstance(action, AddToDNCAction | RemoveFromDNCAction):
            return await self._apply_dnc(session, action)
        raise TypeError(f"CoreSessionActionExecutor cannot handle {type(action).__name__}")

    async def _apply_dnc(
        self,
        session: Any,
        action: AddToDNCAction | RemoveFromDNCAction,
    ) -> SessionActionResult:
        """Change ``session.dnc_list``. A store that fails makes the action fail."""
        verb = "add" if isinstance(action, AddToDNCAction) else "remove"
        number = action.number or _current_caller_number(session)
        meta: dict[str, Any] = {"dnc": verb, "number": number, "reason": action.reason}
        if not number:
            logger.warning(
                "DNC %s requested but no number was given and the call has no caller "
                "identity; ignoring",
                verb,
            )
            return SessionActionResult(metadata={**meta, "applied": False, "skipped": "no_number"})
        dnc_list = getattr(session, "dnc_list", None)
        from easycat._internal.privacy import redacted_phone_number_label

        if dnc_list is None:
            logger.warning(
                "DNC %s requested for %s but no dnc_list is configured; ignoring",
                verb,
                redacted_phone_number_label(),
            )
            return SessionActionResult(
                metadata={**meta, "applied": False, "skipped": "no_dnc_list"}
            )
        from easycat.telephony.compliance import dnc_add, dnc_remove

        if isinstance(action, AddToDNCAction):
            await dnc_add(dnc_list, number)
        else:
            await dnc_remove(dnc_list, number)
        logger.info(
            "Agent updated DNC list (%s %s): reason=%s",
            verb,
            redacted_phone_number_label(),
            action.reason,
        )
        return SessionActionResult(metadata={**meta, "applied": True})
