# Telnyx Call Control setup

This guide covers the portal configuration, environment variables, and
security model for running EasyCat against Telnyx Call Control v2.

## Prerequisites

1. A [Telnyx](https://telnyx.com/) account with a programmable voice
   connection (Call Control).
2. An EasyCat installation with the `telnyx` extra:

   ```bash
   # This example also uses the OpenAI voice providers and agent bridge.
   uv sync --extra openai --extra openai-agents --extra silero-vad --extra telnyx --group dev
   ```

3. A public `wss://` endpoint that Telnyx can reach for media streams.

## Portal setup

### Create a Call Control connection

1. Navigate to **Voice → Programmable Voice** in the Telnyx Mission Control
   portal and create a new **Call Control** application.
2. Set the webhook URL to `https://your-host:8000/telnyx` — this is where
   EasyCat receives `call.initiated` and other lifecycle deliveries.
3. Note the **Connection ID** for outbound calls. The `examples/telnyx_app.py`
   demo reads it from `TELNYX_CONNECTION_ID`; library users configure it as
   `OutboundCallConfig.telnyx_connection_id`.

### Copy credentials

- **API Key**: generate under **Auth → API Keys**. This is your
  `TELNYX_API_KEY`.
- **Webhook Public Key**: on the Call Control app's settings page, copy the
  Ed25519 public key. This is your `TELNYX_PUBLIC_KEY`. EasyCat uses it to
  verify that every inbound webhook was signed by Telnyx.

## Environment variables

| Variable | Required | Purpose |
|----------|----------|---------|
| `TELNYX_STREAM_URL` | Yes | Public `wss://` URL Telnyx dials back into. |
| `TELNYX_API_KEY` | Yes | Call Control Bearer token for answering/dialing/hanging up. |
| `TELNYX_PUBLIC_KEY` | Yes* | Ed25519 public key for webhook signature verification. |
| `TELNYX_CONNECTION_ID` | To place calls | Read by `examples/telnyx_app.py`. In your own code, set `OutboundCallConfig.telnyx_connection_id`. |
| `TELNYX_VOICE_FROM` | To place calls | The number to call from. Read by the example only. |
| `EASYCAT_SERVE_TOKEN` | To place calls | Who may ask the example to place one: `POST /calls` needs it as a bearer token. |
| `TELNYX_START_TIMEOUT_S` | No | Seconds to wait for a valid `start` frame (default: `10`). |

`TELNYX_WS_PORT` (default `8766`) and `TELNYX_MAX_SESSIONS` (default `64`) are
read by `telnyx_app_settings_from_env()` for apps that build their own server
config. `VoiceApp.run("telnyx")` does not read them — pass
`media_port=` / `max_sessions=` to `run()` / `serve()` instead.

*\* Required unless you explicitly pass `unsafe_allow_unsigned_webhooks=True`,
which accepts unauthenticated webhooks and is intended only for local testing.*

## Place a call

In the portal, give the Call Control application an outbound voice profile, and assign the number you
call from to the application.

A session can place its own call. Telnyx opens the audio stream when somebody answers:

```python
import os

from easycat import TelephonyConfig, VoiceApp
from easycat.events import CallFailed
from easycat.telephony import OutboundCallConfig, OutboundCallManager
from easycat.telephony.stream_tokens import StreamTokenStore
from easycat.transports import TelnyxTransport, TelnyxTransportConfig


async def call(agent, number: str) -> None:
    tokens = StreamTokenStore()
    app = VoiceApp(
        agent,
        telephony=TelephonyConfig(
            outbound=OutboundCallConfig(
                provider="telnyx",
                from_number=os.environ["TELNYX_VOICE_FROM"],
                telnyx_api_key=os.environ["TELNYX_API_KEY"],
                telnyx_connection_id=os.environ["TELNYX_CONNECTION_ID"],
                telnyx_stream_url=lambda: tokens.sign_url(os.environ["TELNYX_STREAM_URL"]),
            )
        ),
    )
    line = TelnyxTransport(
        TelnyxTransportConfig(host="0.0.0.0", stream_token_validator=tokens.consume_start)
    )
    async with app.session(line) as session:
        session.on(CallFailed, lambda event: session.stop())  # nobody answered
        await session.telephony.get(OutboundCallManager).place_call(number)
        await session.wait_ended()
```

`TELNYX_STREAM_URL` has to lead to the port of the transport, 8767 by default. This is enough to talk to
the person who answers. After 75 seconds without an answer, the session gets a `CallFailed` event with the
reason `no-answer`.

To hear sooner that the line is busy, and to recognise an answering machine, the session needs the reports
of Telnyx. They go to the webhook address of your Call Control application, or to `telnyx_webhook_url` if
you set it. Pass each of them to `emit_telnyx_call_event(envelope, session.event_bus)`.

One session makes one conversation. To call several people at once, give each call a session of its own, as
[`examples/telnyx_app.py`](../../examples/telnyx_app.py) does. It answers calls too, and one webhook address
is enough for both.

### How calls end

Telnyx keeps a call open, and charges for it, until somebody hangs up. EasyCat hangs up when the session
stops, also when the audio connection fails. Telnyx itself ends a call that you place a minute after
`max_call_duration_s`, in case your program crashes.

In a server of your own, a call can also be left without a session: the server is full, the session does not
start, or a transfer is not answered. `CallSessionIndex` ends these calls. Tell it about each call that you
answer or place with `expect()`, and pass it each webhook with `note_telnyx_webhook()`. It also passes
reports to the right session with `emit()`, and keeps those that arrive before the session has started.
`app.run("telnyx")` ends calls in the same way without any of this.

Transfer a call with `TransferCallAction`, not with a client of your own. Otherwise EasyCat does not know
that the call goes on without the bot, and hangs up.

Before you place calls, read
[Outbound calling is a policy boundary](../using-easycat/10-telephony/README.md#outbound-calling-is-a-policy-boundary).
Nobody has tested outbound calls against Telnyx itself yet, only against a stand-in that follows its
documentation. Call your own phone first.

## Security model

Telnyx signs webhooks with Ed25519 over `{timestamp}|{raw_body}` using headers
`telnyx-signature-ed25519` / `telnyx-timestamp`. EasyCat verifies each delivery
and rejects anything outside a five-minute replay window.

The media WebSocket is protected by a one-time token in the `stream_url`, which
is checked before a session starts and accepted once. For a call that comes in,
the token is bound to the call control ID, so it cannot attach to a different
call. A call that you place has no ID yet when the token is made. Because a
token is good for one connection, Telnyx is asked not to reconnect a stream that
breaks: the call ends. Telnyx also signs the WebSocket handshake. EasyCat does
not check that signature.

## Run it

Using the example app:

```bash
export OPENAI_API_KEY="..."
export TELNYX_STREAM_URL="wss://your-public-host:8766"
export TELNYX_API_KEY="..."
export TELNYX_PUBLIC_KEY="..."
uv run easycat serve examples/voice_app.py telnyx
```

Or programmatically:

```python
from easycat import VoiceApp

app = VoiceApp(agent, stt="openai", tts="openai")
app.run("telnyx")
```
