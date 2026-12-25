r"""A FastAPI server that answers Telnyx calls and places them.

``app.run("telnyx")`` is all you need to answer calls. This example is for an app that
has a web server of its own, or that calls people.

Setup:
  uv sync --extra openai --extra openai-agents --extra silero-vad --extra telnyx --group dev
  export OPENAI_API_KEY="..."
  export TELNYX_STREAM_URL="wss://your-public-host:8766"
  export TELNYX_API_KEY="..."
  export TELNYX_PUBLIC_KEY="..."  # from the Telnyx portal
  export TELNYX_CONNECTION_ID="..."  # to place calls
  export TELNYX_VOICE_FROM="+15551234567"  # to place calls
  export EASYCAT_SERVE_TOKEN="dev-only-token"  # to place calls: who may POST /calls
Run:
  uv run uvicorn examples.telnyx_app:create_app --factory --host 0.0.0.0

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
from agents import Agent
from fastapi import Body, FastAPI, Header, HTTPException, Request, Response
from websockets.asyncio.server import ServerConnection

from easycat import Session, SessionManager, TelephonyConfig, VoiceApp, require_env
from easycat.events import EventBus
from easycat.server import TelnyxServerConfig, WebSocketSessionRuntime
from easycat.telephony import (
    CallSessionIndex,
    LeaveMessage,
    OutboundCallConfig,
    bearer_token_matches,
    build_answer_payload,
    parse_telnyx_webhook,
    telnyx_webhook_idempotency_key,
    verify_telnyx_webhook_signature,
)
from easycat.telephony.outbound import LONGEST_RINGING_S, OutboundCallManager
from easycat.telephony.outbound_clients import TelnyxOutboundClient
from easycat.telephony.session_actions import TelnyxSessionActionConfig
from easycat.telephony.stream_tokens import StreamTokenStore
from easycat.telephony.telnyx_client import TelnyxCallControlClient
from easycat.telephony.telnyx_webhooks import (
    TELNYX_WEBHOOK_SIGNATURE_HEADER,
    TELNYX_WEBHOOK_TIMESTAMP_HEADER,
    parse_telnyx_call_event,
)
from easycat.transports import TelnyxConnectionTransport, TelnyxTransportConfig
from easycat.transports.limits import MAX_WEBSOCKET_MESSAGE_BYTES

LONGEST_CALL_S = 600
LONGEST_SESSION_START_S = 60


def create_app(**server_options: Any) -> FastAPI:
    """Make the app. ``server_options`` are those of ``TelnyxServerConfig``."""
    require_env("OPENAI_API_KEY")
    api_key = require_env("TELNYX_API_KEY")
    public_key = require_env("TELNYX_PUBLIC_KEY")
    # The media server of this app takes the settings that ``app.run("telnyx")`` takes.
    server = TelnyxServerConfig.from_env(**server_options)
    for problem in server.problems():
        raise problem.error
    assert server.stream_url
    stream_url = server.stream_url
    connection_id = os.getenv("TELNYX_CONNECTION_ID", "")
    voice_from = os.getenv("TELNYX_VOICE_FROM", "")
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
            telnyx_actions=TelnyxSessionActionConfig(api_key=api_key, connection_id=connection_id),
        ),
    )
    telnyx = TelnyxCallControlClient(api_key)
    # A token in the address of each audio stream proves that it belongs to a call of ours.
    stream_tokens = StreamTokenStore()
    # Telnyx keeps a call open until somebody hangs up. This hangs up on the calls that get
    # no session, and it finds the session that a report is for.
    calls = CallSessionIndex(telnyx.hangup)
    dialling = 0

    def all_lines_are_busy() -> bool:
        return len(calls) + dialling >= server.max_sessions

    async def build_session(ws: ServerConnection) -> Session | None:
        transport = TelnyxConnectionTransport(
            ws,
            config=TelnyxTransportConfig(stream_token_validator=stream_tokens.consume_start),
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
            compression=None,
            max_size=MAX_WEBSOCKET_MESSAGE_BYTES,
        )
        try:
            yield
        finally:
            await calls.close()
            await runtime.drain(
                media_server,
                drain_timeout_s=server.drain_timeout_s,
                force_timeout_s=server.force_shutdown_timeout_s,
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
            public_key=public_key,
        ):
            raise HTTPException(status_code=403)
        envelope = parse_telnyx_webhook(body)
        payload = envelope.get("payload") if envelope else None
        if not envelope or not payload or not payload.get("call_control_id"):
            raise HTTPException(status_code=400, detail="This is not a webhook about a call.")

        call_id = payload["call_control_id"]
        somebody_calls = envelope["event_type"] == "call.initiated"
        if somebody_calls and payload.get("direction") != "outgoing":
            await answer(call_id, envelope)
        else:
            await calls.note_telnyx_webhook(envelope)
            event = parse_telnyx_call_event(envelope)
            if event is not None:
                await calls.emit(call_id, event)
        return Response(status_code=200)

    async def answer(call_id: str, envelope: dict[str, Any]) -> None:
        # Telnyx repeats a webhook when it misses our response.
        if call_id not in calls and all_lines_are_busy():
            await telnyx.reject(call_id, "USER_BUSY")
            return
        key = telnyx_webhook_idempotency_key(envelope)
        address = stream_tokens.sign_url(
            stream_url, idempotency_key=key, claims={"CallSid": call_id}
        )
        calls.expect(call_id, within_s=server.start_timeout_s + LONGEST_SESSION_START_S)
        await telnyx.answer(call_id, build_answer_payload(stream_url=address, command_id=key))

    @app.post("/calls")
    async def place_call(
        to: Annotated[str, Body(embed=True, min_length=1)],
        authorization: Annotated[str | None, Header()] = None,
    ) -> dict[str, str]:
        if not (connection_id and voice_from and call_api_token):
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
                api_key,
                connection_id=connection_id,
                stream_url=lambda: stream_tokens.sign_url(stream_url),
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
