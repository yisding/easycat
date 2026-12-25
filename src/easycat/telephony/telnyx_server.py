"""The Telnyx server: answer a phone number with a bot.

Telnyx posts to ``/telnyx`` when somebody calls. The server answers the call through the
Call Control API and tells Telnyx to open a WebSocket to the media port, and that
connection becomes one session. A one-time token in its address ties the connection to
the call.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, ClassVar

from easycat._internal.extras import require_module
from easycat.session._resolve import Problem, raise_problems
from easycat.telephony._voice_server import PhoneServerConfig, serve_calls
from easycat.telephony.call_sessions import CallSessionIndex
from easycat.telephony.config import TelephonyConfig
from easycat.telephony.session_actions import TelnyxSessionActionConfig
from easycat.telephony.stream_tokens import StreamTokenStore
from easycat.telephony.telnyx_webhooks import (
    TELNYX_WEBHOOK_SIGNATURE_HEADER,
    TELNYX_WEBHOOK_TIMESTAMP_HEADER,
)
from easycat.transports.telnyx import TelnyxTransportConfig

if TYPE_CHECKING:
    from easycat.app import PerSession, VoiceApp

logger = logging.getLogger(__name__)

__all__ = ["TelnyxServerConfig", "serve"]

# A session can take this long to start, for instance while a model is loaded.
_LONGEST_SESSION_START_S = 60.0


@dataclass(frozen=True, kw_only=True)
class TelnyxServerConfig(PhoneServerConfig):
    """Answer the calls to a Telnyx phone number. Needs ``easycat[telnyx]``.

    ``app.run("telnyx")`` fills in what you leave out from the ``TELNYX_*`` environment
    variables, and so does ``TelnyxServerConfig.from_env()``.
    """

    webhook_path: str = "/telnyx"
    #: Your API key, which the server needs to answer a call.
    telnyx_api_key: str | None = field(default=None, repr=False)
    #: The public key in your Telnyx portal, which proves that a request is from Telnyx.
    telnyx_public_key: str | None = None

    carrier: ClassVar[str] = "Telnyx"
    _extra: ClassVar[str] = "telnyx"
    _modules: ClassVar[tuple[str, ...]] = ("aiohttp", "cryptography")
    _variables: ClassVar[Mapping[str, str]] = {
        "stream_url": "TELNYX_STREAM_URL",
        "telnyx_api_key": "TELNYX_API_KEY",
        "telnyx_public_key": "TELNYX_PUBLIC_KEY",
        "start_timeout_s": "TELNYX_START_TIMEOUT_S",
        "drain_timeout_s": "TELNYX_DRAIN_TIMEOUT_S",
        "force_shutdown_timeout_s": "TELNYX_FORCE_SHUTDOWN_TIMEOUT_S",
    }

    def problems(self) -> Iterator[Problem]:
        """Report what would stop this server from starting."""
        yield from super().problems()
        if not self.telnyx_api_key:
            yield self._needs("telnyx_api_key", "answer a call")
        if not self.telnyx_public_key and not self.unsafe_allow_unsigned_webhooks:
            yield self._needs_signature_check("telnyx_public_key")

    def transport_config(self) -> TelnyxTransportConfig:
        """Return the settings of one caller's connection."""
        return TelnyxTransportConfig()

    def ready_message(self) -> str:
        """Say how to reach the running server."""
        return self._ready_message(self.webhook_path)


async def _handle_telnyx_webhook_request(
    request: Any,
    *,
    web: Any,
    config: TelnyxServerConfig,
    stream_tokens: Any,
    api_client: Any,
    calls: CallSessionIndex,
    line_is_busy: Callable[[], bool],
) -> Any:
    from easycat.telephony.telnyx_webhooks import (
        parse_telnyx_webhook,
        telnyx_webhook_idempotency_key,
        verify_telnyx_webhook_signature,
    )

    body = await request.read()
    if config.telnyx_public_key and not verify_telnyx_webhook_signature(
        payload=body,
        signature=request.headers.get(TELNYX_WEBHOOK_SIGNATURE_HEADER),
        timestamp=request.headers.get(TELNYX_WEBHOOK_TIMESTAMP_HEADER),
        public_key=config.telnyx_public_key,
    ):
        logger.warning("Refused a webhook: its signature does not match telnyx_public_key")
        return web.Response(status=403, text="Telnyx signature validation failed")

    envelope = parse_telnyx_webhook(body)
    if envelope is None:
        return web.Response(status=400, text="Invalid Telnyx webhook envelope")
    if envelope.get("event_type") != "call.initiated":
        await calls.note_telnyx_webhook(envelope)
        return web.Response(status=200)

    raw_payload = envelope.get("payload")
    payload = raw_payload if isinstance(raw_payload, dict) else {}
    if payload.get("direction") == "outgoing":
        # A call that your app placed with this phone number: nobody has to answer it.
        return web.Response(status=200)
    call_control_id = str(
        payload.get("call_control_id") or envelope.get("call_control_id") or ""
    ).strip()
    if not call_control_id:
        return web.Response(status=400, text="Telnyx call.initiated missing call_control_id")

    # Telnyx repeats a webhook when it misses our response.
    if call_control_id not in calls and line_is_busy():
        return await _command(web, "reject", api_client.reject(call_control_id, "USER_BUSY"))

    assert config.stream_url is not None
    grant_key = telnyx_webhook_idempotency_key(envelope)
    try:
        stream_url = stream_tokens.sign_url(
            config.stream_url, idempotency_key=grant_key, claims={"CallSid": call_control_id}
        )
    except ValueError as exc:
        return web.Response(status=400, text=str(exc))

    from easycat.telephony.telnyx_webhooks import build_answer_payload

    answer_payload = build_answer_payload(
        stream_url=stream_url,
        client_state={"call_control_id": call_control_id},
        command_id=grant_key,
    )
    calls.expect(call_control_id, within_s=config.start_timeout_s + _LONGEST_SESSION_START_S)
    return await _command(web, "answer", api_client.answer(call_control_id, answer_payload))


async def _command(web: Any, name: str, request: Awaitable[Any]) -> Any:
    """Send a command to Telnyx. When it fails, Telnyx sends the webhook again."""
    try:
        await request
    except Exception as exc:  # noqa: BLE001 the webhook has to get a response
        logger.warning("Telnyx did not %s a call: %s", name, exc)
        return web.Response(status=502, text=f"The request to {name} the call failed")
    return web.Response(status=200)


def _able_to_hang_up(app: VoiceApp, api_key: str) -> VoiceApp:
    """Let each session end its call: Telnyx keeps it open when the audio stream closes."""
    telephony = app.telephony or TelephonyConfig()
    actions = telephony.telnyx_actions or TelnyxSessionActionConfig()
    if actions.api_key:
        return app
    actions = replace(actions, api_key=api_key)
    return app.replace(telephony=replace(telephony, telnyx_actions=actions))


async def serve(
    app: VoiceApp,
    config: TelnyxServerConfig,
    *,
    per_session: PerSession | None = None,
    stop: asyncio.Event,
    show_transcript: bool = False,
    on_ready: Callable[[], None] | None = None,
) -> None:
    """Give each caller their own session, until ``stop`` is set.

    ``on_ready`` is called once, when the server accepts calls. When it stops, it
    gives the bot ``config.drain_timeout_s`` to finish its sentence in each call.

    Telnyx signs its webhooks, and the server checks the signature, because each accepted
    one answers a call that you pay for.
    """
    from easycat.telephony.telnyx_client import TelnyxCallControlClient
    from easycat.transports.telnyx import TelnyxConnectionTransport

    raise_problems(config.problems(), "The Telnyx server cannot start:")
    assert config.telnyx_api_key is not None
    web = require_module("aiohttp.web", extra="telnyx", purpose="the Telnyx webhook")
    stream_tokens = StreamTokenStore()
    api_client = TelnyxCallControlClient(config.telnyx_api_key)
    calls = CallSessionIndex(api_client.hangup)

    async def handle_webhook(request: Any, line_is_busy: Callable[[], bool]) -> Any:
        return await _handle_telnyx_webhook_request(
            request,
            web=web,
            config=config,
            stream_tokens=stream_tokens,
            api_client=api_client,
            calls=calls,
            line_is_busy=line_is_busy,
        )

    try:
        await serve_calls(
            _able_to_hang_up(app, config.telnyx_api_key),
            config,
            web=web,
            webhook_path=config.webhook_path,
            handle_webhook=handle_webhook,
            build_transport=lambda ws: TelnyxConnectionTransport(
                ws,
                config=TelnyxTransportConfig(stream_token_validator=stream_tokens.consume_start),
            ),
            calls=calls,
            per_session=per_session,
            stop=stop,
            show_transcript=show_transcript,
            on_ready=on_ready,
        )
    finally:
        await api_client.close()
