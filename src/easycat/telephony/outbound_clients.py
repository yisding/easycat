"""Who carries out what ``OutboundCallManager`` asks for: Twilio, Telnyx, or a client of yours."""

from __future__ import annotations

__all__ = [
    "OutboundCallClient",
    "TelnyxOutboundClient",
    "TwilioRestOutboundClient",
]

import asyncio
from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

from easycat.telephony._install import TELEPHONY_INSTALL_HINT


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
class AsyncClosableOutboundClient(Protocol):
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


class TelnyxOutboundClient:
    """Places calls through Telnyx, for :class:`OutboundCallManager`.

    ``stream_url`` is the public ``wss://`` address of your media server. Telnyx opens it
    when the call is answered, and all sound of the call travels through it. Pass a
    function that adds a token for each call, which proves that the connection is yours::

        stream_url=lambda: stream_tokens.sign_url("wss://voice.example.com")

    ``webhook_url`` receives the reports on the calls. Give each one to
    :func:`emit_telnyx_call_event`.

    ``dial`` and ``hangup`` are for asynchronous code. ``calls`` is what the manager uses
    from its worker threads; each command there opens a client of its own, because an
    aiohttp session belongs to one event loop.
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
