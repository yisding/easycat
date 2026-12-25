"""The Twilio server: answer a phone number with a bot.

Twilio posts to ``/twiml`` when somebody calls. The answer is TwiML that tells Twilio to
open a WebSocket to the media port, and that connection becomes one session. A one-time
token in the TwiML ties the connection to the call.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar

from easycat._internal.extras import require_module
from easycat.session._resolve import Problem, raise_problems
from easycat.telephony._voice_server import PhoneServerConfig, serve_calls
from easycat.telephony.call_sessions import CallSessionIndex
from easycat.telephony.stream_tokens import StreamTokenStore
from easycat.transports.twilio import TwilioTransportConfig

if TYPE_CHECKING:
    from easycat.app import PerSession, VoiceApp

__all__ = ["TwilioServerConfig", "serve"]

_WEBHOOK_PATH = "/twiml"

logger = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class TwilioServerConfig(PhoneServerConfig):
    """Answer the calls to a Twilio phone number. Needs ``easycat[twilio]``.

    ``app.run("twilio")`` fills in what you leave out from the ``TWILIO_*`` environment
    variables, and so does ``TwilioServerConfig.from_env()``.
    """

    #: The auth token of your Twilio account, which proves that a request is from Twilio.
    twilio_auth_token: str | None = field(default=None, repr=False)
    #: Believe the ``X-Forwarded-*`` headers of a proxy in front of the server about the
    #: address that Twilio called. Set it only when every request comes through that proxy.
    trust_proxy_headers: bool = False
    #: The address that Twilio calls, for a proxy that does not send those headers.
    public_twiml_url: str | None = None

    carrier: ClassVar[str] = "Twilio"
    _extra: ClassVar[str] = "twilio"
    _modules: ClassVar[tuple[str, ...]] = ("aiohttp",)
    _variables: ClassVar[Mapping[str, str]] = {
        "stream_url": "TWILIO_STREAM_URL",
        "twilio_auth_token": "TWILIO_AUTH_TOKEN",
        "trust_proxy_headers": "TRUST_PROXY_HEADERS",
        "public_twiml_url": "TWILIO_PUBLIC_TWIML_URL",
        "start_timeout_s": "TWILIO_START_TIMEOUT_S",
        "drain_timeout_s": "TWILIO_DRAIN_TIMEOUT_S",
        "force_shutdown_timeout_s": "TWILIO_FORCE_SHUTDOWN_TIMEOUT_S",
    }

    def problems(self) -> Iterator[Problem]:
        """Report what would stop this server from starting."""
        yield from super().problems()
        if not self.twilio_auth_token and not self.unsafe_allow_unsigned_webhooks:
            yield self._needs_signature_check("twilio_auth_token")

    def transport_config(self) -> TwilioTransportConfig:
        """Return the settings of one caller's connection."""
        return TwilioTransportConfig()

    def ready_message(self) -> str:
        """Say how to reach the running server."""
        return self._ready_message(_WEBHOOK_PATH)


def _issue_call_bound_stream_token(
    store: StreamTokenStore,
    form_items: list[tuple[str, str]],
    *,
    idempotency_key: str | None,
) -> str:
    from easycat.telephony import twilio_stream_parameters_from_form

    call_sid = dict(form_items).get("CallSid", "").strip()
    if not call_sid:
        raise ValueError("Twilio webhook is missing CallSid")
    parameters = twilio_stream_parameters_from_form(form_items)
    return store.issue(
        idempotency_key=idempotency_key,
        claims={"CallSid": call_sid, **parameters},
    )


async def _handle_twiml_request(
    request: Any,
    *,
    web: Any,
    config: TwilioServerConfig,
    stream_tokens: Any,
    line_is_busy: Callable[[], bool],
) -> Any:
    from easycat.telephony import (
        twilio_stream_parameters_from_form,
        twilio_webhook_idempotency_key,
    )
    from easycat.telephony.twiml import (
        reconstruct_public_url,
        twiml_reject,
        validate_twilio_webhook_signature,
    )
    from easycat.transports.twilio import twiml_connect_stream

    post = await request.post()
    form_items = list(post.items())
    public_url = config.public_twiml_url or reconstruct_public_url(
        request.headers,
        getattr(request, "raw_path", request.path_qs),
        trust_proxy=config.trust_proxy_headers,
        default_scheme=request.scheme,
    )
    signature = request.headers.get("X-Twilio-Signature")
    if config.twilio_auth_token and not validate_twilio_webhook_signature(
        auth_token=config.twilio_auth_token,
        url=public_url,
        params=form_items,
        signature=signature,
    ):
        logger.warning(
            "Refused a webhook: its signature does not match the auth token and the address "
            "%s. If Twilio calls another address, set public_twiml_url to that one.",
            public_url,
        )
        return web.Response(status=403, text="Twilio signature validation failed")
    if line_is_busy():
        return web.Response(text=twiml_reject("busy"), content_type="application/xml")

    assert config.stream_url is not None
    grant_key = twilio_webhook_idempotency_key(
        url=public_url,
        params=form_items,
        signature=signature,
    )
    try:
        stream_token = _issue_call_bound_stream_token(
            stream_tokens,
            form_items,
            idempotency_key=grant_key,
        )
    except ValueError as exc:
        return web.Response(status=400, text=str(exc))
    xml = twiml_connect_stream(
        config.stream_url,
        parameters=twilio_stream_parameters_from_form(form_items),
        stream_token=stream_token,
    )
    return web.Response(text=xml, content_type="application/xml")


async def serve(
    app: VoiceApp,
    config: TwilioServerConfig,
    *,
    per_session: PerSession | None = None,
    stop: asyncio.Event,
    show_transcript: bool = False,
    on_ready: Callable[[], None] | None = None,
) -> None:
    """Give each caller their own session, until ``stop`` is set.

    ``on_ready`` is called once, when the server accepts calls. When it stops, it
    gives the bot ``config.drain_timeout_s`` to finish its sentence in each call.

    Twilio signs its requests, and both listeners check the signature. An unsigned webhook
    could otherwise get a stream token, and with it a conversation with the bot.
    """
    from easycat.transports.twilio import (
        TwilioConnectionTransport,
        twilio_websocket_signature_process_request,
    )

    raise_problems(config.problems(), "The Twilio server cannot start:")
    assert config.stream_url is not None
    web = require_module("aiohttp.web", extra="twilio", purpose="the Twilio webhook")
    stream_tokens = StreamTokenStore()

    async def handle_twiml(request: Any, line_is_busy: Callable[[], bool]) -> Any:
        return await _handle_twiml_request(
            request,
            web=web,
            config=config,
            stream_tokens=stream_tokens,
            line_is_busy=line_is_busy,
        )

    await serve_calls(
        app,
        config,
        web=web,
        webhook_path=_WEBHOOK_PATH,
        handle_webhook=handle_twiml,
        build_transport=lambda ws: TwilioConnectionTransport(
            ws,
            config=TwilioTransportConfig(stream_token_validator=stream_tokens.consume_start),
        ),
        process_request=(
            twilio_websocket_signature_process_request(
                config.twilio_auth_token,
                config.stream_url,
            )
            if config.twilio_auth_token
            else None
        ),
        calls=CallSessionIndex(),
        per_session=per_session,
        stop=stop,
        show_transcript=show_transcript,
        on_ready=on_ready,
    )
