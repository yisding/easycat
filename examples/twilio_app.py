r"""A FastAPI server that answers Twilio calls and places them.

``app.run("twilio")`` is all you need to answer calls. This example is for an app that
has a web server of its own, or that calls people.

Setup:
  uv sync --extra openai --extra openai-agents --extra silero-vad --extra twilio --group dev
  export OPENAI_API_KEY="..."
  export TWILIO_STREAM_URL="wss://your-public-host:8766"
  export TWILIO_AUTH_TOKEN="..."
  export TWILIO_ACCOUNT_SID="AC..."  # to place calls, and to transfer one
  export TWILIO_VOICE_FROM="+15551234567"  # to place calls
  export TWILIO_TWIML_URL="https://your-public-host/twiml"  # to place calls
  export TWILIO_STATUS_CALLBACK_URL="https://your-public-host/status"  # to notice voicemail
  export EASYCAT_SERVE_TOKEN="dev-only-token"  # to place calls: who may POST /calls
  export TWILIO_SMS_FROM="+15551234567"  # optional, to send text messages
Run:
  uv run uvicorn examples.twilio_app:create_app --factory --host 0.0.0.0

In the Twilio console, set the webhook of your phone number to
``https://your-public-host/twiml``. Then call somebody:

  curl https://your-public-host/calls -H "Authorization: Bearer dev-only-token" \
    -H "Content-Type: application/json" -d '{"to": "+15557654321"}'
"""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

import websockets
from agents import Agent
from fastapi import Body, FastAPI, Header, HTTPException, Request, Response
from websockets.asyncio.server import ServerConnection

from easycat import Session, SessionManager, TelephonyConfig, VoiceApp, require_env
from easycat.events import CallEnded, CallFailed, Event, EventBus
from easycat.server import TwilioServerConfig, WebSocketSessionRuntime
from easycat.telephony import (
    CallSessionIndex,
    LeaveMessage,
    OutboundCallConfig,
    TwilioSessionActionConfig,
    TwilioWebhookSignatureError,
    bearer_token_matches,
    emit_call_status,
    twilio_form_items_from_request,
    twilio_public_url_from_request,
    twilio_stream_parameters_from_form,
    twilio_webhook_idempotency_key,
    twiml_reject,
)
from easycat.telephony.outbound import LONGEST_RINGING_S, OutboundCallManager
from easycat.telephony.stream_tokens import StreamTokenStore
from easycat.transports import (
    TwilioConnectionTransport,
    TwilioTransportConfig,
    twilio_websocket_signature_process_request,
)
from easycat.transports.limits import MAX_WEBSOCKET_MESSAGE_BYTES
from easycat.transports.twilio import twiml_connect_stream

LONGEST_CALL_S = 600
LONGEST_SESSION_START_S = 60


def create_app(**server_options: Any) -> FastAPI:
    """Make the app. ``server_options`` are those of ``TwilioServerConfig``."""
    require_env("OPENAI_API_KEY")
    auth_token = require_env("TWILIO_AUTH_TOKEN")
    # The media server of this app takes the settings that ``app.run("twilio")`` takes.
    server = TwilioServerConfig.from_env(**server_options)
    for problem in server.problems():
        raise problem.error
    assert server.stream_url
    stream_url = server.stream_url
    account_sid = os.getenv("TWILIO_ACCOUNT_SID", "")
    voice_from = os.getenv("TWILIO_VOICE_FROM", "")
    twiml_url = os.getenv("TWILIO_TWIML_URL", "")
    status_url = os.getenv("TWILIO_STATUS_CALLBACK_URL", "")
    call_api_token = os.getenv("EASYCAT_SERVE_TOKEN", "").strip()

    bot = VoiceApp(
        Agent(name="assistant", instructions="You are a helpful voice assistant."),
        telephony=TelephonyConfig(
            enable_dtmf_aggregator=True,
            # For the calls that POST /calls places. The default is to hang up on a machine.
            outbound=OutboundCallConfig(
                on_voicemail=LeaveMessage("Hi, this is EasyCat. Sorry I missed you. Goodbye!"),
                max_call_duration_s=LONGEST_CALL_S,
            ),
            twilio_actions=TwilioSessionActionConfig(
                account_sid=account_sid,
                auth_token=auth_token,
                sms_from_number=os.getenv("TWILIO_SMS_FROM", ""),
            )
            if account_sid
            else None,
        ),
    )
    # A token in the TwiML of each call proves that an audio stream belongs to it.
    stream_tokens = StreamTokenStore()
    # The calls that are open. Twilio ends a call itself when its audio stream closes, so
    # this needs no function to hang up.
    calls = CallSessionIndex()
    dialling = 0

    def all_lines_are_busy() -> bool:
        return len(calls) + dialling >= server.max_sessions

    async def pass_on(report: Any) -> None:
        """Give a report about a call to the session that serves it."""
        if isinstance(report, CallEnded | CallFailed):
            calls.forget(report.call_sid)
        await calls.emit(report.call_sid, report)

    reports = EventBus()
    reports.subscribe(Event, pass_on)

    async def build_session(ws: ServerConnection) -> Session | None:
        transport = TwilioConnectionTransport(
            ws,
            config=TwilioTransportConfig(stream_token_validator=stream_tokens.consume_start),
        )
        if not await transport.wait_for_start(timeout_s=server.start_timeout_s):
            return None
        return bot.session(transport)

    runtime: WebSocketSessionRuntime[ServerConnection, Session] = WebSocketSessionRuntime(
        manager=SessionManager(),
        max_sessions=server.max_sessions,
        session_factory=build_session,
        show_transcript=True,
        on_session=calls.track,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        media_server = await websockets.serve(
            runtime.handle,
            server.host,
            server.media_port,
            process_request=twilio_websocket_signature_process_request(auth_token, stream_url),
            compression=None,
            max_size=MAX_WEBSOCKET_MESSAGE_BYTES,
        )
        try:
            yield
        finally:
            await runtime.drain(
                media_server,
                drain_timeout_s=server.drain_timeout_s,
                force_timeout_s=server.force_shutdown_timeout_s,
            )

    app = FastAPI(lifespan=lifespan)

    async def signed_form(request: Request, public_url: str | None) -> list[tuple[str, str]]:
        try:
            return await twilio_form_items_from_request(
                request, auth_token=auth_token, public_url=public_url or None
            )
        except TwilioWebhookSignatureError:
            raise HTTPException(status_code=403) from None

    @app.post("/twiml")
    async def twiml(request: Request) -> Response:
        """Connect a call to the media server: one that comes in, or one of ours."""
        form = await signed_form(request, server.public_twiml_url)
        call_sid = dict(form).get("CallSid", "").strip()
        if not call_sid:
            raise HTTPException(status_code=400, detail="Twilio webhook is missing CallSid")
        if call_sid not in calls and all_lines_are_busy():
            return Response(twiml_reject("busy"), media_type="application/xml")
        calls.expect(call_sid, within_s=server.start_timeout_s + LONGEST_SESSION_START_S)

        parameters = twilio_stream_parameters_from_form(form)
        # Twilio repeats a webhook when it misses our response, and then gets the same token.
        key = twilio_webhook_idempotency_key(
            url=server.public_twiml_url or twilio_public_url_from_request(request),
            params=form,
            signature=request.headers.get("x-twilio-signature"),
        )
        token = stream_tokens.issue(
            idempotency_key=key, claims={"CallSid": call_sid, **parameters}
        )
        xml = twiml_connect_stream(stream_url, parameters=parameters, stream_token=token)
        return Response(xml, media_type="application/xml")

    @app.post("/status")
    async def status(request: Request) -> Response:
        """Receive what Twilio reports about the calls we placed, and who answered them."""
        form = await signed_form(request, status_url)
        await emit_call_status(dict(form), reports)
        return Response(status_code=204)

    @app.post("/calls")
    async def place_call(
        to: Annotated[str, Body(embed=True, min_length=1)],
        authorization: Annotated[str | None, Header()] = None,
    ) -> dict[str, str]:
        if not (account_sid and voice_from and twiml_url and call_api_token):
            raise HTTPException(
                status_code=503,
                detail="Set TWILIO_ACCOUNT_SID, TWILIO_VOICE_FROM, TWILIO_TWIML_URL and "
                "EASYCAT_SERVE_TOKEN.",
            )
        if not bearer_token_matches(authorization, call_api_token):
            raise HTTPException(status_code=401)
        nonlocal dialling
        if all_lines_are_busy():
            raise HTTPException(status_code=503, detail="All lines are busy.")

        # This only dials. When somebody answers, Twilio asks for /twiml, and the call gets
        # a session.
        dialler = OutboundCallManager(
            EventBus(),
            from_number=voice_from,
            twilio_account_sid=account_sid,
            twilio_auth_token=auth_token,
            twiml_url=twiml_url,
            status_callback_url=status_url,
        )
        dialler.start()
        dialling += 1
        try:
            call_sid = await dialler.place_call(to)
        except Exception as exc:
            raise HTTPException(502, detail=f"Twilio did not place the call: {exc}") from exc
        finally:
            dialling -= 1
            dialler.stop()
        calls.expect(call_sid, within_s=LONGEST_RINGING_S + LONGEST_SESSION_START_S)
        return {"call_sid": call_sid}

    return app
