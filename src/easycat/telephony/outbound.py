"""Outbound call management: status callback parsing and call placement."""

from __future__ import annotations

__all__ = [
    "OutboundCallClient",
    "OutboundCallManager",
    "OutboundCallManagerState",
    "TelnyxOutboundClient",
    "TwilioRestOutboundClient",
    "emit_call_status",
    "emit_telnyx_call_event",
    "parse_call_status_callback",
]

import asyncio
import inspect
import logging
import math
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from enum import Enum
from typing import TYPE_CHECKING, Any, Protocol, cast, runtime_checkable

from easycat._internal.concurrency import shielded_cleanup
from easycat._internal.epoch import Epoch, Lease
from easycat._internal.task_scope import BackgroundTaskScope
from easycat.events import (
    CallAnswered,
    CallEnded,
    CallFailed,
    CallInitiated,
    CallRinging,
    Event,
    EventBus,
    EventSubscription,
    TransportDegraded,
)
from easycat.telephony._install import TELEPHONY_INSTALL_HINT
from easycat.telephony.compliance import dnc_is_on_dnc
from easycat.telephony.voicemail import parse_twilio_amd_webhook

if TYPE_CHECKING:
    from easycat.telephony.compliance import DNCStore

logger = logging.getLogger(__name__)

#: No provider lets a phone ring for longer, unless you ask for it.
LONGEST_RINGING_S = 75

# SIP response codes indicating call blocking (FCC March 2026 mandate).
SIP_BLOCK_REASONS: dict[int, str] = {
    603: "declined",
    607: "blocked_unwanted",
    608: "blocked_rejected",
}
_CALL_STATUSES: frozenset[str] = frozenset(
    {
        "initiated",
        "ringing",
        "in-progress",
        "completed",
        "busy",
        "no-answer",
        "failed",
        "canceled",
    }
)

# Reason strings that indicate carrier/callee blocking (for number_health).
BLOCK_REASONS: frozenset[str] = frozenset({"blocked_unwanted", "blocked_rejected"})


def _get_call_sid(params: dict[str, Any]) -> str | None:
    call_sid = params.get("CallSid")
    if not isinstance(call_sid, str) or not call_sid:
        return None
    return call_sid


def _parse_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(parsed) or parsed < 0:
        return None
    return parsed


def _parse_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    if parsed <= 0:
        return None
    return parsed


def parse_call_status_callback(
    params: dict[str, Any],
    *,
    session_id: str | None = None,
) -> CallInitiated | CallRinging | CallAnswered | CallEnded | CallFailed | None:
    """Parse a Twilio status callback into a call lifecycle event.

    Returns ``None`` for missing/unknown statuses.
    """
    status = params.get("CallStatus")
    if status is None:
        return None
    if status not in _CALL_STATUSES:
        return None

    call_sid = _get_call_sid(params)
    if call_sid is None:
        logger.warning("Ignoring Twilio status callback without CallSid: status=%r", status)
        return None

    if status == "initiated":
        return CallInitiated(
            call_sid=call_sid,
            to=params.get("To", ""),
            from_=params.get("From", ""),
            session_id=session_id,
        )

    if status == "ringing":
        return CallRinging(call_sid=call_sid, session_id=session_id)

    if status == "in-progress":
        return CallAnswered(
            call_sid=call_sid,
            answered_by=params.get("AnsweredBy"),
            session_id=session_id,
        )

    if status == "completed":
        duration_s = _parse_float(params.get("CallDuration"))
        if duration_s is None:
            duration_s = _parse_float(params.get("Duration"))
        return CallEnded(
            call_sid=call_sid,
            duration_s=duration_s,
            disposition="completed",
            number=params.get("From", ""),
            session_id=session_id,
        )

    if status in {"busy", "no-answer", "failed", "canceled"}:
        sip_code = _parse_int(params.get("SipResponseCode"))
        reason = SIP_BLOCK_REASONS.get(sip_code, status) if sip_code else status
        return CallFailed(
            call_sid=call_sid,
            reason=reason,
            sip_code=sip_code,
            number=params.get("From", ""),
            session_id=session_id,
        )

    return None


async def emit_call_status(
    params: dict[str, Any],
    event_bus: EventBus,
    *,
    session_id: str | None = None,
) -> Event | None:
    """Emit what Twilio reports about a call, and return the event.

    Give it every request to your ``status_callback_url``. Twilio sends two kinds there:
    the state of the call (``CallStatus``), and who answered (``AnsweredBy``).
    """
    event = parse_call_status_callback(params, session_id=session_id)
    if event is not None:
        await event_bus.emit(event)
    if "CallStatus" in params and not isinstance(event, CallAnswered):
        return event
    answered_by = parse_twilio_amd_webhook(params, session_id=session_id)
    if answered_by is not None:
        await event_bus.emit(answered_by)
    return event or answered_by


class OutboundCallManagerState(Enum):
    IDLE = "idle"
    ACTIVE = "active"


# ── Outbound call client seam ────────────────────────────────────


class OutboundCallUpdater(Protocol):
    """Per-call resource the manager drives to complete a live call."""

    def update(self, **kwargs: Any) -> Any: ...


class OutboundCallsResource(Protocol):
    """Provider calls collection: create a call, address one by SID."""

    def create(self, **kwargs: Any) -> Any: ...

    def __call__(self, call_sid: str) -> OutboundCallUpdater: ...


@runtime_checkable
class OutboundCallClient(Protocol):
    """Provider boundary used by :class:`OutboundCallManager`.

    Mirrors the Twilio SDK resource surface the manager offloads to worker
    threads (``calls.create(...)`` / ``calls(sid).update(status=...)``).
    Implementations adapt other providers (e.g. Telnyx Call Control v2) onto
    this shape; ``create`` must return an object exposing ``sid``.
    """

    @property
    def calls(self) -> OutboundCallsResource: ...


@runtime_checkable
class _AsyncClosableOutboundClient(Protocol):
    """Optional cleanup hook for clients that own async resources."""

    def close(self) -> Any: ...


class TwilioRestOutboundClient:
    """Default :class:`OutboundCallClient` backed by the Twilio REST SDK."""

    def __init__(self, account_sid: str, auth_token: str) -> None:
        try:
            from twilio.rest import Client as TwilioClient
        except ImportError:
            raise ImportError(
                "The 'twilio' package is required for OutboundCallManager. "
                + TELEPHONY_INSTALL_HINT
            ) from None
        # Validate before handing the credentials to the SDK: an empty pair
        # makes the Twilio client raise its own opaque error, which would mask
        # the actionable message below.
        if not account_sid or not auth_token:
            raise ValueError(
                "twilio_account_sid and twilio_auth_token are required for OutboundCallManager"
            )
        self._sdk_client = TwilioClient(account_sid, auth_token)

    @property
    def calls(self) -> Any:
        return self._sdk_client.calls

    async def close(self) -> None:
        return None


_TELNYX_AMD_BY_TWILIO_MODE = {
    "DetectMessageEnd": "greeting_end",
    "Enable": "detect",
    "Disabled": "disabled",
}

_SHORTEST_TELNYX_LIMIT_S = 30

_NATIVE_TELNYX_AMD_MODES = frozenset(
    {"premium", "detect", "detect_beep", "detect_words", "greeting_end", "disabled"}
)


def telnyx_dial_payload_from_create_kwargs(
    create_kwargs: dict[str, Any],
    *,
    connection_id: str,
    stream_url: str,
    webhook_url: str = "",
) -> dict[str, Any]:
    """Translate the manager's Twilio-shaped create kwargs to a Dial body.

    Only what both providers have is translated; Twilio's own keys are ignored.
    ``client_state`` comes back in the first message of the media stream, and tells the
    transport that this call was placed and not received.
    """
    from easycat.telephony.telnyx_webhooks import build_stream_parameters

    if not connection_id:
        raise ValueError("connection_id must be non-empty")
    if not stream_url:
        raise ValueError("stream_url must be non-empty: without it a Telnyx call has no sound")
    payload: dict[str, Any] = {
        "to": create_kwargs["to"],
        "from": create_kwargs["from_"],
        "connection_id": connection_id,
    }
    machine_detection = str(create_kwargs.get("machine_detection", ""))
    amd_mode = _TELNYX_AMD_BY_TWILIO_MODE.get(machine_detection)
    if amd_mode is None and machine_detection.lower() in _NATIVE_TELNYX_AMD_MODES:
        amd_mode = machine_detection.lower()
    if amd_mode:
        payload["answering_machine_detection"] = amd_mode
    greeting_limit_s = create_kwargs.get("machine_detection_timeout")
    if amd_mode == "greeting_end" and greeting_limit_s:
        # Telnyx gives up on a greeting after 5 seconds unless told otherwise, and many
        # are longer.
        payload["answering_machine_detection_config"] = {
            "greeting_total_analysis_time_millis": int(greeting_limit_s) * 1000
        }
    time_limit_s = create_kwargs.get("time_limit")
    if time_limit_s is not None:
        payload["time_limit_secs"] = max(int(time_limit_s), _SHORTEST_TELNYX_LIMIT_S)
    payload.update(
        build_stream_parameters(stream_url=stream_url, client_state={"direction": "outbound"})
    )
    effective_webhook_url = webhook_url or create_kwargs.get("status_callback")
    if isinstance(effective_webhook_url, str) and effective_webhook_url:
        payload["webhook_url"] = effective_webhook_url
    return payload


class _TelnyxCreatedCall:
    """Minimal created-call carrier matching the Twilio SDK's ``sid`` shape."""

    __slots__ = ("sid",)

    def __init__(self, sid: str) -> None:
        self.sid = sid


class TelnyxOutboundClient:
    """Places calls through Telnyx, for :class:`OutboundCallManager`.

    ``stream_url`` is the public ``wss://`` address of your media server. Telnyx opens it
    when the call is answered, and all sound of the call travels through it. Pass a
    function that adds a token for each call, which proves that the connection is yours::

        stream_url=lambda: stream_tokens.sign_url("wss://voice.example.com")

    ``webhook_url`` receives the reports on the calls. Give each one to
    :func:`emit_telnyx_call_event`.

    The sync ``calls`` surface bridges into the async
    :class:`~easycat.telephony.telnyx_client.TelnyxCallControlClient` because
    the manager invokes it inside ``asyncio.to_thread`` workers with no running
    loop; each command runs on a short-lived loop with a dedicated client so
    no aiohttp session spans loops. Prefer the native ``dial``/``hangup``
    coroutines when calling from async code directly.
    """

    def __init__(
        self,
        api_key: str,
        *,
        connection_id: str,
        stream_url: str | Callable[[], str],
        webhook_url: str = "",
        base_url: str | None = None,
        client_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._api_key = api_key
        self._connection_id = connection_id
        self._stream_url = stream_url
        self._webhook_url = webhook_url
        self._base_url = base_url
        self._client_factory = client_factory
        self.calls: OutboundCallsResource = _TelnyxCallsResource(self)  # type: ignore[assignment]

    def _fresh_client(self) -> Any:
        if self._client_factory is not None:
            return self._client_factory()
        from easycat.telephony.telnyx_client import TELNYX_API_BASE_URL, TelnyxCallControlClient

        return TelnyxCallControlClient(
            self._api_key,
            base_url=self._base_url or TELNYX_API_BASE_URL,
        )

    async def dial(self, payload: dict[str, Any]) -> dict[str, Any]:
        client = self._fresh_client()
        try:
            return await client.dial(payload)
        finally:
            await client.close()

    async def hangup(self, call_control_id: str) -> dict[str, Any]:
        client = self._fresh_client()
        try:
            return await client.hangup(call_control_id)
        finally:
            await client.close()

    async def close(self) -> None:
        return None

    async def _dial_translated(self, create_kwargs: dict[str, Any]) -> _TelnyxCreatedCall:
        stream_url = self._stream_url if isinstance(self._stream_url, str) else self._stream_url()
        payload = telnyx_dial_payload_from_create_kwargs(
            create_kwargs,
            connection_id=self._connection_id,
            stream_url=stream_url,
            webhook_url=self._webhook_url,
        )
        response = await self.dial(payload)
        data = response.get("data") if isinstance(response, dict) else None
        call_control_id = str(data.get("call_control_id", "")) if isinstance(data, dict) else ""
        return _TelnyxCreatedCall(call_control_id)


class _TelnyxCallsResource:
    """Sync ``calls`` facade bridging into the async Telnyx control client.

    These methods spin up a short-lived event loop per invocation because the
    manager offloads to worker threads with no running loop. Calling them from
    async code raises immediately with guidance rather than a cryptic
    ``RuntimeError: asyncio.run() cannot be called from a running event loop``.
    """

    def __init__(self, owner: TelnyxOutboundClient) -> None:
        self._owner = owner

    def create(self, **kwargs: Any) -> _TelnyxCreatedCall:
        if _in_running_loop():
            raise RuntimeError(
                "TelnyxOutboundClient.calls is the sync facade for thread workers; "
                "call owner.dial()/owner.hangup() directly from async code instead."
            )
        return asyncio.run(self._owner._dial_translated(kwargs))

    def __call__(self, call_control_id: str) -> _TelnyxCallUpdater:
        return _TelnyxCallUpdater(self._owner, call_control_id)


class _TelnyxCallUpdater:
    """Adapt ``calls(sid).update(...)`` onto the Telnyx Call Control surface.

    Only the subset the manager actually invokes is supported. Any other
    keyword raises immediately so Twilio-shaped callers get a clear signal
    rather than a silent no-op or unintended hangup.
    """

    def __init__(self, owner: TelnyxOutboundClient, call_control_id: str) -> None:
        self._owner = owner
        self._call_control_id = call_control_id

    def update(self, **kwargs: Any) -> dict[str, Any]:
        if _in_running_loop():
            raise RuntimeError(
                "TelnyxOutboundClient.calls().update() is the sync facade for thread "
                "workers; call owner.hangup() directly from async code instead."
            )
        status = kwargs.pop("status", None)
        if kwargs:
            unsupported = ", ".join(sorted(kwargs))
            raise TypeError(
                f"Telnyx calls().update() does not support: {unsupported}. "
                f"Only status='completed' is translated to a hangup command."
            )
        if status is not None and status != "completed":
            raise ValueError(
                f"Telnyx calls().update() only supports status='completed'; got {status!r}"
            )
        return asyncio.run(self._owner.hangup(self._call_control_id))


def _in_running_loop() -> bool:
    """Return True when called from within a running event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


async def emit_telnyx_call_event(
    envelope: dict[str, Any],
    event_bus: EventBus,
    *,
    session_id: str | None = None,
) -> Event | None:
    """Parse a Telnyx webhook envelope and emit the resulting neutral event.

    Returns the emitted event, or ``None`` when the envelope carries no
    supported call event. AMD results are already mapped by
    :func:`easycat.telephony.telnyx_webhooks.parse_telnyx_call_event`.
    """
    from easycat.telephony.telnyx_webhooks import parse_telnyx_call_event

    event = parse_telnyx_call_event(envelope, session_id=session_id)
    if event is not None:
        await event_bus.emit(event)
    return event


class OutboundCallManager:
    """Orchestrates placing outbound calls via the Twilio REST API.

    Requires the ``twilio`` Python package (``uv add 'easycat[twilio]'``;
    from the EasyCat repo, use ``uv sync --extra twilio --group dev``).

    Optional pre-call gates (plugged in after construction by
    ``_create_outbound_helpers`` or the caller directly):

    - ``dnc_list`` — a :class:`~easycat.telephony.compliance.DNCList`
      that rejects numbers on the internal Do Not Call list.
    - ``compliance_check`` — a callable ``(to) -> bool`` that returns
      ``False`` when the call should be blocked (e.g. calling hours).
    - ``session_is_over`` — a callable that returns ``True`` once the session that
      talks on the calls has ended, so that no more of them are placed.
    - ``retry_strategy`` — a :class:`~easycat.telephony.retry.RetryStrategy`
      used by app code to decide whether to retry after a
      :class:`CallFailed`.
    """

    def __init__(
        self,
        event_bus: EventBus,
        *,
        from_number: str,
        amd_mode: str = "DetectMessageEnd",
        async_amd: bool = True,
        amd_timeout: int = 30,
        speech_threshold: int = 2400,
        speech_end_threshold: int = 1200,
        silence_timeout: int = 5000,
        enable_realtime_transcription: bool = True,
        twilio_account_sid: str = "",
        twilio_auth_token: str = "",
        status_callback_url: str = "",
        twiml_url: str = "",
        time_limit_s: int | None = None,  # The provider ends the call then, also without us.
        session_id: str | None = None,
        client: OutboundCallClient | None = None,
    ) -> None:
        if client is None:
            # Lazy-import twilio (and validate credentials) at instantiation time.
            client = TwilioRestOutboundClient(twilio_account_sid, twilio_auth_token)
            if async_amd and not status_callback_url:
                logger.warning(
                    "Twilio cannot report who answers a call: status_callback_url is not set. "
                    "Only the words that are heard can tell a machine from a person."
                )

        self._event_bus = event_bus
        self._session_id = session_id
        self._from_number = from_number
        self._amd_mode = amd_mode
        self._async_amd = async_amd
        self._amd_timeout = amd_timeout
        self._speech_threshold = speech_threshold
        self._speech_end_threshold = speech_end_threshold
        self._silence_timeout = silence_timeout
        self._enable_realtime_transcription = enable_realtime_transcription
        self._status_callback_url = status_callback_url
        self._twiml_url = twiml_url
        self._time_limit_s = time_limit_s
        self._client: OutboundCallClient = client
        self._state = OutboundCallManagerState.IDLE
        self._active_call_sid: str | None = None
        self._owned_call_sids: set[str] = set()
        self._answered_call_sids: set[str] = set()
        self._ended_while_dialling: set[str] = set()
        self._requests: set[asyncio.Task[Any]] = set()
        self._ringing_timer: asyncio.TimerHandle | None = None
        self._tasks = BackgroundTaskScope(name="outbound call")
        # Calls created by an invalidated placement whose immediate provider
        # completion failed remain manager-owned across stop/start. Keeping
        # this separate from the live lifecycle's owned calls lets ``stop``
        # retain its normal state-reset semantics without losing retry
        # authority for a billable stale call.
        self._pending_cleanup_call_sids: set[str] = set()
        # Provider-created calls being completed after an invalidated or
        # cancelled placement remain placement-owned until REST cleanup and
        # failure-event dispatch both settle. Terminal callbacks observed
        # during that window prevent failed cleanup from resurrecting a call
        # the provider has already declared terminal.
        self._reconciling_call_sids: set[str] = set()
        self._terminal_reconciliation_call_sids: set[str] = set()
        # ``place_call`` reports reconciliation failure with a synthetic
        # CallFailed event. Track its exact identity so the manager's own
        # subscriber does not mistake it for a provider terminal callback.
        self._synthetic_failure_event_ids: set[int] = set()
        self._started = False
        self._subscriptions: list[EventSubscription] = []
        # Synchronous lifecycle methods cannot acquire ``_place_call_lock``.
        # Advance an epoch on every real start/stop transition instead, so an
        # in-flight REST create can detect that the lifecycle which authorized
        # it no longer exists before publishing its SID.
        self._lifecycle_epoch: Epoch[None] = Epoch(None)
        # Serialize the full eligibility -> REST create -> activation
        # transaction.  ``place_call`` awaits both DNC storage and the REST
        # thread offload, so a state check alone lets concurrent callers both
        # observe IDLE and originate separate billable calls before either one
        # records its SID.
        self._place_call_lock = asyncio.Lock()

        # Optional plug-ins assigned after construction (see docstring).
        self.dnc_list: DNCStore | None = None
        self.compliance_check: Callable[[str], bool] | None = None
        self.retry_strategy: Any | None = None
        self.session_is_over: Callable[[], bool] | None = None
        self._client_closed = False

    @property
    def state(self) -> OutboundCallManagerState:
        return self._state

    @property
    def active_call_sid(self) -> str | None:
        return self._active_call_sid

    def set_session_id(self, session_id: str) -> None:
        """Attach the owning Session correlation ID to lifecycle events."""
        self._session_id = session_id

    def start(self) -> None:
        if self._started:
            return
        self._lifecycle_epoch.bump(None)
        self._subscriptions = [
            self._event_bus.subscribe(CallRinging, self._on_call_ringing),
            self._event_bus.subscribe(CallAnswered, self._on_call_answered),
            self._event_bus.subscribe(CallEnded, self._on_call_ended),
            self._event_bus.subscribe(CallFailed, self._on_call_failed),
            self._event_bus.subscribe(TransportDegraded, self._on_transport_degraded),
        ]
        self._started = True
        self._state = OutboundCallManagerState.IDLE
        self._active_call_sid = None

    def stop(self) -> None:
        # Invalidate an in-flight placement before resetting visible state.
        # ``place_call`` retains ownership of its uncancellable REST worker and
        # will immediately complete any SID returned for this stale epoch.
        self._lifecycle_epoch.bump(None)
        if self._started:
            for subscription in self._subscriptions:
                subscription.unsubscribe()
        self._state = OutboundCallManagerState.IDLE
        self._active_call_sid = None
        self._owned_call_sids.clear()
        self._answered_call_sids.clear()
        self._stop_ringing()
        self._started = False

    async def aclose(self) -> None:
        """Close an injected client once when it exposes async cleanup.

        Twilio's REST client is stateless for this manager and intentionally
        remains a no-op. The hook is idempotent so repeated lifecycle calls
        cannot close the same provider resource twice.
        """
        if self._client_closed or not callable(getattr(self._client, "close", None)):
            return
        self._client_closed = True
        client = cast(_AsyncClosableOutboundClient, self._client)
        result = client.close()
        if inspect.isawaitable(result):
            await result

    async def hangup_call(self, call_sid: str | None = None) -> None:
        """Hang up an active call without making ``stop()`` block on REST I/O."""
        target_call_sid = call_sid or self._active_call_sid
        if not target_call_sid:
            return
        with self._request():
            error, cancellation = await self._complete_call_owned(target_call_sid)
        if error is not None:
            if cancellation is not None:
                raise cancellation from error
            raise error
        self._clear_active_call(target_call_sid)
        if cancellation is not None:
            raise cancellation

    async def leave_call(self, _session: Any) -> None:
        """Let a request that places or ends a call finish when the session stops.

        ``place_call`` ends the call at once when it sees that the session has stopped.
        """
        if self._requests:
            await asyncio.wait(set(self._requests))

    @contextmanager
    def _request(self) -> Iterator[None]:
        this_task = cast("asyncio.Task[Any]", asyncio.current_task())
        self._requests.add(this_task)
        try:
            yield
        finally:
            self._requests.discard(this_task)

    def owns_call(self, call_sid: str) -> bool:
        """Whether this manager placed the call, and so may end it."""
        return call_sid in self._owned_call_sids or call_sid in self._pending_cleanup_call_sids

    async def place_call(self, to: str) -> str:
        """Place an outbound call and return the call SID.

        Pre-call gates:

        - Numbers on :attr:`dnc_list` raise ``ValueError`` immediately.
        - ``compliance_check(to) is False`` raises ``ValueError``.  Use
          this to wire :func:`~easycat.telephony.compliance.check_calling_hours`
          or your own timezone / DNC-vendor lookup.
        """
        async with self._place_call_lock:
            self._ended_while_dialling.clear()
            with self._request():
                transaction = await self._place_call_transaction(to)
            (
                call_sid,
                cancellation,
                create_error,
                lifecycle_error,
                stale_cleanup_error,
                placement,
            ) = transaction

        if lifecycle_error is not None:
            assert call_sid is not None
            return await self._finish_stale_call_placement(
                call_sid=call_sid,
                error=lifecycle_error,
                cleanup_error=stale_cleanup_error,
                cancellation=cancellation,
            )

        return await self._finish_call_placement(
            to=to,
            call_sid=call_sid if create_error is None else None,
            cancellation=cancellation,
            create_error=create_error,
            placement=placement,
        )

    async def _place_call_transaction(
        self,
        to: str,
    ) -> tuple[
        str | None,
        asyncio.CancelledError | None,
        Exception | None,
        RuntimeError | None,
        Exception | None,
        Lease[None],
    ]:
        """Run eligibility, provider creation, and epoch reconciliation under the lock."""
        self._ensure_can_place_call()
        placement = self._lifecycle_epoch.capture()
        await self._check_pre_call_gates(to)
        if not self._placement_is_current(placement):
            # A stop while awaiting a DNC store invalidates the transaction
            # before it reaches the provider, so no provider reconciliation is needed.
            # Keep this lifecycle error in the create_error tuple slot:
            # place_call must route it through _finish_call_placement instead
            # of the stale-call path, which requires a provider call SID.
            return None, None, self._lifecycle_changed_error(), None, None, placement

        # ``asyncio.to_thread`` cannot stop its worker when the awaiting
        # coroutine is cancelled. Retain placement ownership until it settles.
        call, cancellation, create_error = await self._create_call_owned(
            self._build_create_kwargs(to)
        )
        if create_error is not None:
            return None, cancellation, create_error, None, None, placement
        assert call is not None
        try:
            call_sid = call.sid
            if not isinstance(call_sid, str) or not call_sid:
                raise ValueError("The phone provider placed a call and did not say which")
        except Exception as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
            return None, cancellation, exc, None, None, placement

        if call_sid in self._ended_while_dialling:
            return call_sid, cancellation, None, None, None, placement
        if self._placement_is_current(placement) and cancellation is None:
            self._owned_call_sids.add(call_sid)
            self._set_active_call(call_sid)
            return call_sid, cancellation, None, None, None, placement

        self._reconciling_call_sids.add(call_sid)
        stale_cleanup_error, cleanup_cancellation = await self._complete_call_owned(call_sid)
        cancellation = cancellation or cleanup_cancellation
        if self._placement_is_current(placement):
            lifecycle_error = self._placement_cancelled_error(
                call_sid=call_sid,
                cleanup_error=stale_cleanup_error,
            )
        else:
            lifecycle_error = self._lifecycle_changed_error(
                call_sid=call_sid,
                cleanup_error=stale_cleanup_error,
            )
        if (
            stale_cleanup_error is not None
            and call_sid not in self._terminal_reconciliation_call_sids
        ):
            # Keep retry ownership without reactivating the current lifecycle.
            self._pending_cleanup_call_sids.add(call_sid)
        return (
            call_sid,
            cancellation,
            None,
            lifecycle_error,
            stale_cleanup_error,
            placement,
        )

    def _ensure_can_place_call(self) -> None:
        if not self._started:
            raise RuntimeError("OutboundCallManager must be started before placing calls")
        if self.session_is_over is not None and self.session_is_over():
            raise RuntimeError("This session is over. Start a new one to call somebody else.")
        if (
            self._state is not OutboundCallManagerState.IDLE
            or self._active_call_sid is not None
            or self._owned_call_sids
            or self._pending_cleanup_call_sids
            or self._reconciling_call_sids
        ):
            raise RuntimeError("OutboundCallManager already has an active call or pending cleanup")

    async def _check_pre_call_gates(self, to: str) -> None:
        if self.dnc_list is not None and await dnc_is_on_dnc(self.dnc_list, to):
            raise ValueError(f"Refusing to call {to!r}: on DNC list")
        if self.compliance_check is not None and not self.compliance_check(to):
            raise ValueError(
                f"Refusing to call {to!r}: blocked by compliance_check "
                "(e.g. outside allowed calling hours)"
            )

    def _build_create_kwargs(self, to: str) -> dict[str, Any]:
        create_kwargs: dict[str, Any] = {
            "to": to,
            "from_": self._from_number,
            "url": self._twiml_url,
            "machine_detection": self._amd_mode,
            "async_amd": str(self._async_amd).lower(),
            "machine_detection_timeout": self._amd_timeout,
            "machine_detection_speech_threshold": self._speech_threshold,
            "machine_detection_speech_end_threshold": self._speech_end_threshold,
            "machine_detection_silence_timeout": self._silence_timeout,
        }
        if self._time_limit_s is not None:
            create_kwargs["time_limit"] = self._time_limit_s
        if self._enable_realtime_transcription:
            create_kwargs["transcription"] = True
            create_kwargs["transcription_track"] = "inbound_track"
        if self._status_callback_url:
            create_kwargs["status_callback"] = self._status_callback_url
            create_kwargs["status_callback_event"] = [
                "initiated",
                "ringing",
                "answered",
                "completed",
            ]
            if self._async_amd:
                # Twilio reports who answered to an address of its own.
                create_kwargs["async_amd_status_callback"] = self._status_callback_url
        return create_kwargs

    def _placement_is_current(self, placement: Lease[None]) -> bool:
        return self._started and placement.guard()

    @staticmethod
    def _lifecycle_changed_error(
        *,
        call_sid: str | None = None,
        cleanup_error: Exception | None = None,
    ) -> RuntimeError:
        message = "Outbound call placement was invalidated by a manager lifecycle change"
        if call_sid is not None:
            message += f" after the phone provider created call {call_sid}"
        if cleanup_error is not None:
            message += f"; immediate hangup failed: {cleanup_error}"
        return RuntimeError(message)

    @staticmethod
    def _placement_cancelled_error(
        *,
        call_sid: str,
        cleanup_error: Exception | None = None,
    ) -> RuntimeError:
        message = (
            "Outbound call placement was cancelled after the phone provider "
            f"created call {call_sid}"
        )
        if cleanup_error is not None:
            message += f"; immediate hangup failed: {cleanup_error}"
        return RuntimeError(message)

    async def _create_call_owned(
        self,
        create_kwargs: dict[str, Any],
    ) -> tuple[Any | None, asyncio.CancelledError | None, Exception | None]:
        """Await one uncancellable REST worker while retaining placement ownership."""
        settlement = await shielded_cleanup(
            lambda: asyncio.to_thread(self._client.calls.create, **create_kwargs)
        )
        cancellation = asyncio.CancelledError() if settlement.cancellation_requests else None
        if settlement.error is None:
            return settlement.result, cancellation, None
        if isinstance(settlement.error, Exception):
            return None, cancellation, settlement.error
        raise settlement.error

    async def _complete_call_owned(
        self,
        call_sid: str,
    ) -> tuple[Exception | None, asyncio.CancelledError | None]:
        """Complete a call without abandoning its REST worker."""
        settlement = await shielded_cleanup(
            lambda: asyncio.to_thread(
                self._client.calls(call_sid).update,
                status="completed",
            )
        )
        cancellation = asyncio.CancelledError() if settlement.cancellation_requests else None
        if settlement.error is not None:
            if isinstance(settlement.error, Exception):
                return settlement.error, cancellation
            raise settlement.error
        return None, cancellation

    async def _finish_stale_call_placement(
        self,
        *,
        call_sid: str,
        error: RuntimeError,
        cleanup_error: Exception | None,
        cancellation: asyncio.CancelledError | None,
    ) -> str:
        """Report a stale placement, then preserve the original caller outcome."""
        dispatch_error: Exception | None = None
        failure_event = CallFailed(
            call_sid=call_sid,
            reason=str(error),
            session_id=self._session_id,
        )
        failure_event_id = id(failure_event)
        self._synthetic_failure_event_ids.add(failure_event_id)
        try:
            await self._event_bus.emit(failure_event)
        except Exception as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
            dispatch_error = exc
        finally:
            self._synthetic_failure_event_ids.discard(failure_event_id)
            terminal_observed = call_sid in self._terminal_reconciliation_call_sids
            self._terminal_reconciliation_call_sids.discard(call_sid)
            self._reconciling_call_sids.discard(call_sid)
            if terminal_observed:
                # A provider terminal callback is authoritative even when the
                # redundant REST completion failed.
                self._pending_cleanup_call_sids.discard(call_sid)
        if cancellation is not None:
            raise cancellation from (dispatch_error or error)
        if dispatch_error is not None:
            raise error from dispatch_error
        raise error from cleanup_error

    async def _finish_call_placement(
        self,
        *,
        to: str,
        call_sid: str | None,
        cancellation: asyncio.CancelledError | None,
        create_error: Exception | None,
        placement: Lease[None],
    ) -> str:
        """Dispatch placement events after unlocking, then propagate the caller outcome."""
        # EventBus dispatch is inline and async handlers are awaited. Never hold
        # the non-reentrant placement lock across dispatch: a handler that tries
        # another placement must reach the active-call check and fail promptly,
        # not deadlock waiting on its own dispatch stack.
        if create_error is not None:
            await self._event_bus.emit(
                CallFailed(
                    call_sid="",
                    reason=str(create_error),
                    session_id=self._session_id,
                )
            )
            if cancellation is not None:
                raise cancellation
            raise create_error

        assert call_sid is not None
        if call_sid in self._ended_while_dialling:
            # The report on its end was quicker than the answer to our request.
            return call_sid
        # Treat the whole initiated-dispatch window as reconciliation-owned.
        # A provider terminal callback can arrive while an async subscriber is
        # still blocked.  If dispatch is then cancelled, remembering that
        # terminal outcome prevents a redundant REST completion failure from
        # resurrecting already-ended call ownership.
        self._reconciling_call_sids.add(call_sid)
        try:
            await self._event_bus.emit(
                CallInitiated(
                    call_sid=call_sid,
                    to=to,
                    from_=self._from_number,
                    session_id=self._session_id,
                )
            )
        except asyncio.CancelledError as exc:
            return await self._finish_dispatch_failed_call(
                call_sid=call_sid,
                error=RuntimeError("CallInitiated dispatch was cancelled"),
                cancellation=exc,
            )
        except Exception as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
            return await self._finish_dispatch_failed_call(
                call_sid=call_sid,
                error=exc,
                cancellation=cancellation,
            )
        if not self._placement_is_current(placement):
            return await self._finish_dispatch_failed_call(
                call_sid=call_sid,
                error=self._lifecycle_changed_error(call_sid=call_sid),
                cancellation=cancellation,
            )
        self._terminal_reconciliation_call_sids.discard(call_sid)
        self._reconciling_call_sids.discard(call_sid)
        if cancellation is not None:
            raise cancellation
        if self.owns_call(call_sid) and call_sid not in self._answered_call_sids:
            self._stop_ringing()
            self._ringing_timer = asyncio.get_running_loop().call_later(
                LONGEST_RINGING_S, self._take_for_unanswered, call_sid
            )
        return call_sid

    def _take_for_unanswered(self, call_sid: str) -> None:
        """Go on when the phone provider has reported nothing about a call."""
        event = CallFailed(call_sid=call_sid, reason="no-answer", session_id=self._session_id)
        self._tasks.create_task("no answer", self._event_bus.emit(event), replace=True)

    def _stop_ringing(self) -> None:
        if self._ringing_timer is not None:
            self._ringing_timer.cancel()
            self._ringing_timer = None

    async def _finish_dispatch_failed_call(
        self,
        *,
        call_sid: str,
        error: Exception,
        cancellation: asyncio.CancelledError | None,
    ) -> str:
        """Reconcile an activated call whose initiated-event dispatch failed."""
        self._reconciling_call_sids.add(call_sid)
        cleanup_error, cleanup_cancellation = await self._complete_call_owned(call_sid)
        cancellation = cancellation or cleanup_cancellation
        terminal_observed = call_sid in self._terminal_reconciliation_call_sids
        self._clear_active_call(call_sid)
        if cleanup_error is not None and not terminal_observed:
            self._pending_cleanup_call_sids.add(call_sid)

        if cleanup_error is None:
            failure_reason = f"{error}; call {call_sid} was completed"
        else:
            failure_reason = (
                f"{error}; immediate hangup of call {call_sid} failed: {cleanup_error}"
            )
        failure_event = CallFailed(
            call_sid=call_sid,
            reason=failure_reason,
            session_id=self._session_id,
        )
        failure_event_id = id(failure_event)
        self._synthetic_failure_event_ids.add(failure_event_id)
        secondary_dispatch_error: Exception | None = None
        try:
            await self._event_bus.emit(failure_event)
        except Exception as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
            secondary_dispatch_error = exc
        finally:
            self._synthetic_failure_event_ids.discard(failure_event_id)
            terminal_observed = (
                terminal_observed or call_sid in self._terminal_reconciliation_call_sids
            )
            self._terminal_reconciliation_call_sids.discard(call_sid)
            self._reconciling_call_sids.discard(call_sid)
            if terminal_observed:
                self._pending_cleanup_call_sids.discard(call_sid)

        if cancellation is not None:
            raise cancellation from error
        if cleanup_error is not None:
            reconciliation_error = RuntimeError(failure_reason)
            if secondary_dispatch_error is not None:
                reconciliation_error.add_note(
                    f"CallFailed dispatch also failed: {secondary_dispatch_error}"
                )
            raise error from reconciliation_error
        raise error

    def _set_active_call(self, call_sid: str) -> None:
        if not call_sid:
            return
        if self._active_call_sid not in (None, call_sid):
            return
        self._active_call_sid = call_sid
        self._state = OutboundCallManagerState.ACTIVE

    def _clear_active_call(self, call_sid: str) -> None:
        self._owned_call_sids.discard(call_sid)
        self._pending_cleanup_call_sids.discard(call_sid)
        if self._active_call_sid is not None and call_sid != self._active_call_sid:
            return
        self._active_call_sid = None
        self._state = OutboundCallManagerState.IDLE
        self._answered_call_sids.discard(call_sid)
        self._stop_ringing()

    def _record_terminal_call(self, call_sid: str) -> None:
        if self._place_call_lock.locked():
            self._ended_while_dialling.add(call_sid)
        if call_sid in self._reconciling_call_sids:
            self._terminal_reconciliation_call_sids.add(call_sid)
        self._clear_active_call(call_sid)

    async def _on_call_ringing(self, event: CallRinging) -> None:
        if event.call_sid in self._owned_call_sids:
            self._set_active_call(event.call_sid)

    async def _on_call_answered(self, event: CallAnswered) -> None:
        if event.call_sid in self._owned_call_sids:
            self._set_active_call(event.call_sid)
            self._answered_call_sids.add(event.call_sid)
            self._stop_ringing()

    async def _on_call_ended(self, event: CallEnded) -> None:
        self._record_terminal_call(event.call_sid)

    async def _on_transport_degraded(self, event: TransportDegraded) -> None:
        """End a call whose audio cannot reach us. Telnyx reports that and keeps it open."""
        if event.reason == "streaming_failed" and self._active_call_sid in self._owned_call_sids:
            await self.hangup_call()

    async def _on_call_failed(self, event: CallFailed) -> None:
        if id(event) in self._synthetic_failure_event_ids:
            return
        self._record_terminal_call(event.call_sid)
