# The browser protocol

`app.run("browser")` serves a page that talks to the bot. This page is for a client of your own: what goes over the
wire, for a browser, an app or a device.

Two clients in one file each show it in use: [`ws_browser_client.html`](../../examples/ws_browser_client.html) over a
WebSocket, and [`webtransport_browser_client.html`](../../examples/webtransport_browser_client.html) over HTTP/3. The
page that `app.run("browser")` serves is
[`webrtc_client.html`](../../src/easycat/transports/static/webrtc_client.html).

## WebSocket

Connect to `ws://localhost:8765`, the address of `app.run("websocket")`. Binary messages are sound: 16-bit PCM, one
channel. Text messages are JSON.

The client sends:

| Message | Meaning |
|---|---|
| binary | sound from the microphone, at most 64 KiB in one message |
| `{"type": "config", "sample_rate": 48000}` | the sample rate of that sound, if it is not 16,000 |

The caller leaves when the client closes the connection.

The server sends:

| Message | Meaning |
|---|---|
| `{"type": "ready"}` | the server listens |
| `{"type": "audio_format", "sample_rate": 24000}` | the sample rate of the sound that follows |
| binary | the bot's voice |
| `{"type": "clear"}` | throw away the sound that you have not played yet, because the caller interrupted |
| an [event](#events) | what is happening |

Handle `clear` at once. Without it, the bot goes on talking over the caller.

Ask the browser to cancel the echo, with `getUserMedia({audio: {echoCancellation: true}})`. The server cannot do it well
here, because it does not know when the page plays the sound. `VoiceApp(echo_cancellation=True)` makes it try, and the
recording then says `aec_reference_degraded`.

## WebRTC

The browser and the server each send an Opus audio track. The client makes the connection with these requests:

| Request | Meaning |
|---|---|
| `GET /config` | the ICE servers to use |
| `POST /offer` | the SDP offer, answered with the server's SDP |
| `POST /stats` | connection statistics, if you want the server to log them |

The [events](#events) arrive on a data channel called `events`, which the client creates.

## The token

A server with `EASYCAT_SERVE_TOKEN` wants the header `Authorization: Bearer <token>`. A browser cannot set headers on a
WebSocket or a WebTransport connection. `allow_query_token=True` on the server accepts `?token=` for those, but addresses
end up in logs, so use short-lived tokens.

A server without a token answers only pages whose address is `localhost`, and programs that are no browser. So serve your
page, for example with `python -m http.server 8080`. A page that you open as a file gets an error 403.

The page of `app.run("browser")` takes the token from the `#token=` part of its own address. A browser does not send that
part.

## Events

One JSON object per message:

| `type` | Fields | Meaning |
|---|---|---|
| `turn_started` | `turn_id` | the caller began to speak |
| `stt_partial` | `text`, `turn_id` | what they seem to be saying |
| `stt_final` | `text`, `turn_id` | what they said |
| `agent_delta` | `text`, `turn_id` | a piece of the answer |
| `agent_final` | `text`, `turn_id` | the whole answer |
| `interruption` | `turn_id` | the caller spoke over the bot |
| `turn_latency` | `ms`, `turn_id` | the time from the last `stt_final` to the first sound of the answer |

`turn_id` is `null` outside a turn, as in a greeting. Use the events to show what is happening, and not to decide
anything: when the connection is slow, EasyCat drops events and never sound.
