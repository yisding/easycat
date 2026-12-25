# Phone calls

`app.run("twilio")` or `app.run("telnyx")` answers a phone number. This page has the steps in the
carrier's console, every setting, key presses, and calls that the bot places. The tutorial chapter
[Answer the Phone](../using-easycat/10-telephony/README.md) explains why phone calls behave as they do.

## Two addresses, not one

A phone server has two listeners, and the carrier must be able to reach both:

| Port | Carries | Public address |
|---|---|---|
| 8000 | the webhook: "somebody is calling, what should I do?" | `https://voice.example.com/twiml`, or `/telnyx` |
| 8766 | the sound of the call, over a WebSocket | `wss://voice.example.com/media` |

EasyCat speaks plain `http` and `ws` on them, so something in front has to do TLS. With
[Caddy](https://caddyserver.com/), which gets the certificate itself, this is the whole configuration:

```text
voice.example.com {
    handle /media {
        reverse_proxy 127.0.0.1:8766
    }
    handle {
        reverse_proxy 127.0.0.1:8000
    }
}
```

On your own machine, use a tunnel program instead, with one tunnel for each port.

## Twilio

1. Install, and export the keys:

   ```bash
   uv sync --extra quickstart --extra twilio --group dev
   export OPENAI_API_KEY=...
   export TWILIO_AUTH_TOKEN=...      # from the start page of the Twilio console
   export TWILIO_STREAM_URL=wss://voice.example.com/media
   export TRUST_PROXY_HEADERS=true   # your proxy says which address Twilio called
   ```

2. In the console, open **Phone Numbers**, choose your number, and find **Voice**. For "A call comes
   in", choose **Webhook**, enter `https://voice.example.com/twiml`, and choose **HTTP POST**.
3. Start the bot, and call the number:

   ```bash
   uv run easycat serve bot.py twilio
   ```

Twilio signs each request with your auth token, over the address that it called. A 403 for every call
means that EasyCat sees another address than Twilio did. Set `TWILIO_PUBLIC_TWIML_URL` to the exact
address from step 2, or set `TRUST_PROXY_HEADERS=true` if every request comes through a proxy of yours
that overwrites the `X-Forwarded-*` headers. Caddy does.

## Telnyx

1. In the [Telnyx](https://telnyx.com/) portal, under **Voice**, create a **Call Control** application.
   Set its webhook URL to `https://voice.example.com/telnyx`, and assign your phone number to it.
2. Copy the application's Ed25519 public key, and create an API key under **Auth**.
3. Install, export the keys, and start the bot:

   ```bash
   uv sync --extra quickstart --extra telnyx --group dev
   export OPENAI_API_KEY=...
   export TELNYX_API_KEY=...         # answers and ends the calls
   export TELNYX_PUBLIC_KEY=...      # proves that a webhook is from Telnyx
   export TELNYX_STREAM_URL=wss://voice.example.com/media
   uv run easycat serve bot.py telnyx
   ```

Telnyx signs each webhook. EasyCat refuses one that is older than five minutes. It does not check the
signature on the WebSocket: a token in the address, good for one connection to one call, protects that.
Because of it, Telnyx is asked not to reconnect a broken stream, and the call ends.

## Settings

Pass a setting to `run`, `serve` or `TwilioServerConfig(...)`/`TelnyxServerConfig(...)` from
`easycat.server`, or set the variable. A value in code wins.

| Setting | Variable for Twilio | Variable for Telnyx | Default |
|---|---|---|---|
| `stream_url` | `TWILIO_STREAM_URL` | `TELNYX_STREAM_URL` | required |
| `twilio_auth_token` | `TWILIO_AUTH_TOKEN` | | required |
| `telnyx_api_key`, `telnyx_public_key` | | `TELNYX_API_KEY`, `TELNYX_PUBLIC_KEY` | required |
| `trust_proxy_headers` | `TRUST_PROXY_HEADERS` | | off |
| `public_twiml_url` | `TWILIO_PUBLIC_TWIML_URL` | | from the request |
| `start_timeout_s` | `TWILIO_START_TIMEOUT_S` | `TELNYX_START_TIMEOUT_S` | 10 |
| `drain_timeout_s` | `TWILIO_DRAIN_TIMEOUT_S` | `TELNYX_DRAIN_TIMEOUT_S` | 30 |
| `force_shutdown_timeout_s` | `TWILIO_FORCE_SHUTDOWN_TIMEOUT_S` | `TELNYX_FORCE_SHUTDOWN_TIMEOUT_S` | 10 |
| `serve_token` | `EASYCAT_SERVE_TOKEN` | `EASYCAT_SERVE_TOKEN` | none; `/metrics` then refuses strangers |
| `host`, `port`, `media_port` | | | `0.0.0.0`, 8000, 8766 |
| `max_sessions` | | | 64; one more caller hears a busy signal |
| `unsafe_allow_unsigned_webhooks` | | | off; for a test on your own machine only |

The two servers with a web framework of their own, [`examples/twilio_app.py`](../../examples/twilio_app.py)
and [`examples/telnyx_app.py`](../../examples/telnyx_app.py), read a few more:

| For | Twilio | Telnyx |
|---|---|---|
| placing calls | `TWILIO_ACCOUNT_SID`, `TWILIO_VOICE_FROM`, `TWILIO_TWIML_URL` | `TELNYX_CONNECTION_ID`, `TELNYX_VOICE_FROM` |
| reports on those calls | `TWILIO_STATUS_CALLBACK_URL` | the webhook of the application |
| text messages, key tones | `TWILIO_SMS_FROM`, `TWILIO_DTMF_MODE` | |
| the size of the server | `TWILIO_MAX_SESSIONS` | `TELNYX_MAX_SESSIONS`, `TELNYX_WS_PORT` |

Both let only callers with `EASYCAT_SERVE_TOKEN` place a call.

## Let the agent end or transfer the call

`VoiceApp(agent, session_actions=SessionActions)` lets the agent's tools
[end the call](../using-easycat/04-tools-actions/README.md). A transfer, a text message or a key press goes
through the carrier. The Telnyx server uses its own API key for that. For Twilio, pass the account:

```python
from easycat import SessionActions, TelephonyConfig, VoiceApp
from easycat.telephony import TwilioSessionActionConfig

app = VoiceApp(
    agent,
    session_actions=SessionActions,
    telephony=TelephonyConfig(
        twilio_actions=TwilioSessionActionConfig(account_sid=account_sid, auth_token=auth_token)
    ),
)
```

Transfer a call with `ctx.context.transfer_call(...)`, not with a client of your own. Otherwise EasyCat does
not know that the call goes on without the bot, and hangs up.

## Key presses

Every key that the caller presses is a `DTMF` event. To get whole numbers instead of single keys, switch
the aggregator on. It sends `DTMFAggregated` at `#`, after 2 seconds without a key, or after 20 keys:

```python
from easycat import TelephonyConfig, VoiceApp
from easycat.events import DTMFAggregated
from easycat.telephony import DTMFAggregatorConfig

app = VoiceApp(
    agent,
    telephony=TelephonyConfig(
        enable_dtmf_aggregator=True,
        dtmf_aggregator=DTMFAggregatorConfig(timeout_ms=3000, max_length=8),
    ),
)


def open_session(app, transport):
    session = app.session(transport)
    session.on(DTMFAggregated, lambda event: print("account number:", event.sequence))
    return session


app.run("twilio", per_session=open_session)
```

## Place a call

In the Telnyx portal, give the Call Control application an outbound voice profile first.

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

`TELNYX_STREAM_URL` has to lead to the port of this transport, 8767 by default. After 75 seconds without an
answer, the session gets a `CallFailed` event with the reason `no-answer`.

To hear sooner that the line is busy, and to recognise an answering machine, the session needs the reports of
the carrier. For Telnyx, pass each webhook to `emit_telnyx_call_event(envelope, session.event_bus)`.

One session makes one conversation. To call several people at once, or with Twilio, start from the two example
servers named above. They answer calls too.

Before you place calls, read
[Outbound calling is a policy boundary](../using-easycat/10-telephony/README.md#outbound-calling-is-a-policy-boundary).
The same chapter says what happens when
[a machine answers](../using-easycat/10-telephony/README.md#screening-voicemail-and-ivr-are-different-states).
Nobody has tested outbound calls against Telnyx itself yet, only against a stand-in that follows its
documentation. Call your own phone first.

### How calls end

Twilio ends a call when its audio stream closes. Telnyx keeps a call open, and charges for it, until somebody
hangs up. EasyCat does that when the session stops, also when the audio connection fails. Telnyx itself ends a
call that you place a minute after `max_call_duration_s`, in case your program crashes.

In a server of your own, a Telnyx call can also be left without a session: the server is full, the session does
not start, or a transfer is not answered. `CallSessionIndex` ends these calls. Tell it about each call that you
answer or place with `expect()`, and pass it each webhook with `note_telnyx_webhook()`. It also passes reports to
the right session with `emit()`, and keeps those that arrive before the session has started. `app.run("telnyx")`
ends calls in the same way without any of this.

### Key tones for a phone menu

`IVRNavigator` recognises "press 1 for sales" and asks your code what to press. `OutboundCallConfig.ivr_dtmf_mode`
says how the key is pressed:

| Mode | What it does |
|---|---|
| `"auto"` (default) | With a Twilio `DTMFDelivery` in `ivr_dtmf_delivery`, plays the tones on the live stream, so menus with several levels work. A sender of your own is used as it is. Without a sender you only get `IVRAction` events. |
| `"in_band"` | Always plays the tones on the live stream. Twilio only, and not together with a sender of your own. |
| `"rest"` | Lets Twilio play the digits. This ends the stream and the session, so it works for one key press. Needs a `DTMFDelivery`. |

`ivr_dtmf_tones` takes a `DTMFToneConfig` with the length, gap and level of the tones. If you pass an
`InBandDTMFDelivery` instead, set its `tone_config`. It is a template: each session gets its own `clone()`, so
override that method in a subclass that keeps state. A sender of your own needs two async methods,
`send_dtmf_with_retry(digits, *, should_continue=None)` and `send_speech(text)`.

These rules are for the navigator. A key that the agent presses with `SendDTMFAction` follows
`TwilioSessionActionConfig.dtmf_mode`, which the tutorial explains in
[Key tones in detail](../using-easycat/10-telephony/README.md#key-tones-in-detail).
