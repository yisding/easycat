r"""A FastAPI server that answers Telnyx calls and places them.

``app.run("telnyx")`` (see ``telnyx_voice.py``) is all you need to answer calls. This
example is for an app that has a web server of its own, or that calls people.

Setup:
  export OPENAI_API_KEY="..."
  export TELNYX_STREAM_URL="wss://your-public-host:8766"
  export TELNYX_API_KEY="..."
  export TELNYX_PUBLIC_KEY="..."  # from the Telnyx portal
  export TELNYX_MAX_SESSIONS="8"  # optional
  export TELNYX_CONNECTION_ID="..."  # to place calls
  export TELNYX_VOICE_FROM="+15551234567"  # to place calls
  export EASYCAT_SERVE_TOKEN="dev-only-token"  # to place calls: who may POST /calls
  uv sync --extra openai --extra telnyx --extra openai-agents --group dev
  uv run easycat doctor
  uv run easycat doctor --env-file .env  # if keys live in .env
  uv run easycat doctor --env-file .env --json  # for parseable checks
  uv run uvicorn examples.telnyx_app:create_app --factory --host 0.0.0.0
  uv run --env-file .env uvicorn examples.telnyx_app:create_app --factory --host 0.0.0.0

In the Telnyx portal, set the webhook of your Call Control application to
``https://your-public-host/telnyx``. Then call somebody:

  curl https://your-public-host/calls -H "Authorization: Bearer dev-only-token" \
    -H "Content-Type: application/json" -d '{"to": "+15557654321"}'
"""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

import websockets
from agents import Agent  # type: ignore[import-untyped]
from fastapi import Body, FastAPI, Header, HTTPException, Request, Response
from websockets.asyncio.server import ServerConnection

from easycat import Session, SessionManager, TelephonyConfig, VoiceApp, require_env
from easycat.events import EventBus
from easycat.server import RuntimeSupervisor, WebSocketSessionRuntime
from easycat.telephony import (
    CallSessionIndex,
    LeaveMessage,
    OutboundCallConfig,
    bearer_token_matches,
    build_answer_payload,
    parse_telnyx_webhook,
    telnyx_app_settings_from_env,
    telnyx_webhook_idempotency_key,
    verify_telnyx_webhook_signature,
)
from easycat.telephony.outbound import (
    LONGEST_RINGING_S,
    OutboundCallManager,
    TelnyxOutboundClient,
    emit_telnyx_call_event,
)
from easycat.telephony.stream_tokens import StreamTokenStore
from easycat.telephony.telnyx_client import TelnyxCallControlClient
from easycat.telephony.telnyx_webhooks import (
    TELNYX_WEBHOOK_SIGNATURE_HEADER,
    TELNYX_WEBHOOK_TIMESTAMP_HEADER,
)
from easycat.transports import TelnyxConnectionTransport, TelnyxTransportConfig
from easycat.transports.limits import MAX_WEBSOCKET_MESSAGE_BYTES

LONGEST_CALL_S = 600
LONGEST_SESSION_START_S = 60


def create_app(*, stream_url: str | None = None) -> FastAPI:
    require_env("OPENAI_API_KEY")
    settings = telnyx_app_settings_from_env(stream_url=stream_url)
    if not settings.public_key:
        raise RuntimeError("TELNYX_PUBLIC_KEY is required to verify Ed25519-signed webhooks.")
    if not settings.api_key:
        raise RuntimeError("TELNYX_API_KEY is required to answer calls via Call Control.")
    voice_from = os.getenv("TELNYX_VOICE_FROM", "").strip()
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
            telnyx_actions=settings.telnyx_session_actions(),
        ),
    )
    telnyx = TelnyxCallControlClient(settings.api_key)
    # A token in the address of each audio stream proves that it belongs to a call of ours.
    stream_tokens = StreamTokenStore()
    # Telnyx keeps a call open until somebody hangs up. This hangs up on the calls that get
    # no session, and it finds the session that a report is for.
    calls = CallSessionIndex(telnyx.hangup)
    dialling = 0

    def all_lines_are_busy() -> bool:
        return len(calls) + dialling >= settings.max_sessions

    async def build_session(ws: ServerConnection) -> Session | None:
        transport = TelnyxConnectionTransport(
            ws,
            config=TelnyxTransportConfig(stream_token_validator=stream_tokens.consume_start),
        )
        if not await transport.wait_for_start(timeout_s=settings.start_timeout_s):
            return None
        return bot.session(transport)

    runtime: WebSocketSessionRuntime[ServerConnection, Session] = WebSocketSessionRuntime(
        manager=SessionManager(),
        max_sessions=settings.max_sessions,
        runtime_supervisor=RuntimeSupervisor(capacity=1),
        runtime_id="telnyx-example-media-server",
        session_factory=build_session,
        show_transcript=True,
        on_session=calls.track,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        media_server = await websockets.serve(
            runtime.handle,
            "0.0.0.0",
            settings.ws_port,
            compression=None,
            max_size=MAX_WEBSOCKET_MESSAGE_BYTES,
        )
        try:
            yield
        finally:
            await calls.close()
            await runtime.drain(
                media_server,
                drain_timeout_s=settings.drain_timeout_s,
                force_timeout_s=settings.force_shutdown_timeout_s,
            )
            await telnyx.close()

    app = FastAPI(lifespan=lifespan)

    @app.post("/telnyx")
    async def telnyx_webhook(request: Request) -> Response:
        """Receive everything that Telnyx reports, on incoming calls and on ours."""
        body = await request.body()
        if not verify_telnyx_webhook_signature(
            payload=body,
            signature=request.headers.get(TELNYX_WEBHOOK_SIGNATURE_HEADER),
            timestamp=request.headers.get(TELNYX_WEBHOOK_TIMESTAMP_HEADER),
            public_key=settings.public_key,
        ):
            raise HTTPException(status_code=403)
        envelope = parse_telnyx_webhook(body)
        payload = (envelope or {}).get("payload")
        call_id = payload.get("call_control_id") if isinstance(payload, dict) else None
        if envelope is None or not call_id:
            raise HTTPException(status_code=400, detail="This is not a webhook about a call.")

        somebody_calls = envelope["event_type"] == "call.initiated"
        if somebody_calls and payload.get("direction") != "outgoing":
            await answer(call_id, envelope)
        else:
            await calls.note_telnyx_webhook(envelope)
            session = calls.get(call_id)
            if session is not None:
                await emit_telnyx_call_event(envelope, session.event_bus)
        return Response(status_code=200)

    async def answer(call_id: str, envelope: dict[str, Any]) -> None:
        # Telnyx repeats a webhook when it misses our response.
        if call_id not in calls and all_lines_are_busy():
            await telnyx.reject(call_id, "USER_BUSY")
            return
        key = telnyx_webhook_idempotency_key(envelope)
        address = stream_tokens.sign_url(
            settings.stream_url, idempotency_key=key, claims={"CallSid": call_id}
        )
        calls.expect(call_id, within_s=settings.start_timeout_s + LONGEST_SESSION_START_S)
        await telnyx.answer(call_id, build_answer_payload(stream_url=address, command_id=key))

    @app.post("/calls")
    async def place_call(
        to: Annotated[str, Body(embed=True, min_length=1)],
        authorization: Annotated[str | None, Header()] = None,
    ) -> dict[str, str]:
        if not (settings.connection_id and voice_from and call_api_token):
            raise HTTPException(
                status_code=503,
                detail="Set TELNYX_CONNECTION_ID, TELNYX_VOICE_FROM and EASYCAT_SERVE_TOKEN.",
            )
        if not bearer_token_matches(authorization, call_api_token):
            raise HTTPException(status_code=401)
        nonlocal dialling
        if all_lines_are_busy():
            raise HTTPException(status_code=503, detail="All lines are busy.")

        # This only dials. When somebody answers, Telnyx connects and the call gets a session.
        dialler = OutboundCallManager(
            EventBus(),
            from_number=voice_from,
            client=TelnyxOutboundClient(
                settings.api_key,
                connection_id=settings.connection_id,
                stream_url=lambda: stream_tokens.sign_url(settings.stream_url),
            ),
            time_limit_s=LONGEST_CALL_S + 60,
        )
        dialler.start()
        dialling += 1
        try:
            call_id = await dialler.place_call(to)
        except Exception as exc:
            raise HTTPException(502, detail=f"Telnyx did not place the call: {exc}") from exc
        finally:
            dialling -= 1
            dialler.stop()
        calls.expect(call_id, within_s=LONGEST_RINGING_S + LONGEST_SESSION_START_S)
        return {"call_control_id": call_id}

    return app
