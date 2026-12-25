# Production servers

`app.run("browser")`, `"websocket"`, `"webtransport"`, `"twilio"` and `"telnyx"` are servers that many people can use at
once. Each caller gets a [session](../reference/session.md) of their own. This page is about what changes when they are
strangers. The tutorial introduces the subject in [chapter 9](../using-easycat/09-multi-caller/README.md), and
[Docker](docker.md) has an image.

## The settings of a server

```python
from easycat import VoiceApp
from easycat.server import BrowserServerConfig

app = VoiceApp(agent)
app.run(BrowserServerConfig(host="0.0.0.0", max_sessions=20))
```

`app.run("browser", host="0.0.0.0", max_sessions=20)` is the same. In an event loop of your own, use
`await app.serve(..., stop=event)` and set the `asyncio.Event` to shut down.

| Setting | Default | What it is |
|---|---|---|
| `host` | `"127.0.0.1"` | `"0.0.0.0"` lets other machines connect. The phone servers do that by default. |
| `port` | 8080, 8765, 4433 or 8000 | for browser, WebSocket, WebTransport, and phones |
| `serve_token` | `EASYCAT_SERVE_TOKEN` | the [password of the server](#who-may-connect) |
| `max_sessions` | 64 | Callers beyond this many are turned away. Find out what your machine can do with a load test. |
| `drain_timeout_s` | 30 | how long a [shutdown](#shutting-down) waits for sentences to end |
| `force_shutdown_timeout_s` | 10, browser 5 | how long it then waits for the rest |

## Who may connect

A server that other machines can reach needs a token, or it does not start. Put a long random one into
`EASYCAT_SERVE_TOKEN`. Clients send it as `Authorization: Bearer <token>`.

- **The browser page** takes the token from its own address: `https://voice.example.com/webrtc_client.html#token=...`. The
  part after `#` never leaves the browser.
- **A page that opens a WebSocket or WebTransport connection itself** cannot send a header. `allow_query_token=True`
  accepts `?token=...` in the address too. Addresses end up in logs, so use tokens that expire soon.
- **Twilio and Telnyx** do not know your token. Those servers check the signature of the provider, and give each call a
  password for its sound that works once.
- **Behind a proxy that checks everybody**, pass `unsafe_allow_no_auth=True`.

On your own machine a server needs no token. It then answers programs, and web pages whose address is `localhost`. Any
other page gets an error 403, because every site that you visit could otherwise talk to your bot through your browser.
This includes your own page behind a tunnel such as ngrok. Set a token for it, or name it in `cors_allowed_origins` of
the browser server.

The token says that somebody may use the bot. It does not say who they are.

### Binding a typed principal

Let your own application sign who the caller is, and check that in `per_session`, which runs once for each caller, before
the conversation:

```python
from dataclasses import dataclass

from easycat import VoiceApp


@dataclass(frozen=True)
class Caller:
    tenant_id: str
    call_id: str


def for_this_caller(app: VoiceApp, transport):
    # Your code checks the signature and the expiry date, and raises if one is wrong.
    caller: Caller = verify(transport.request.headers.get("X-Call-Context"))
    return app.replace(agent=build_agent(caller.tenant_id)).session(
        transport, session_id=caller.call_id
    )


VoiceApp(build_agent("nobody")).run("websocket", per_session=for_this_caller)
```

An exception in `per_session` ends that connection. `transport.request` is the request that opened the WebSocket, and the
phone servers have it too. For the browser server it is `transport.offer_request`.

## Browsers

A browser gives a page the microphone only on `localhost` or over HTTPS. Put nginx, Caddy or a load balancer with a
certificate in front of the server.

The sound itself does not go through that proxy. It uses WebRTC, over UDP, directly between browser and server. To find a
way through a router, both ask a public STUN server of Google for their address. If that server is out of reach, a caller
waits about seven seconds. Browser and server in the same network do not need it: use `BrowserServerConfig(ice_servers=[])`.

If one of them is behind a strict firewall, they need a TURN server, which passes the sound on:

| Variable | What it is |
|---|---|
| `TURN_SERVER_URL` | such as `turn:turn.example.com:3478` |
| `TURN_USERNAME`, `TURN_CREDENTIAL` | its password |
| `WEBRTC_EXPOSE_ICE_CREDENTIALS` | `1` gives that password to the page as well |

`BrowserServerConfig(ice_servers=[...], expose_ice_credentials=True)` does the same in code. Normally only the server uses
the TURN server, and the page never sees the password. That is enough when the server can be reached through it. If the
callers' networks also block UDP, the page needs the password. Everybody who may connect can then read it, so make
one that expires soon.

- `cors_allowed_origins=["https://example.com"]` lets a page of another site connect.
- `static_dir="web"` serves your page instead of the one of EasyCat, and `static_dir=None` serves none.
- If a proxy puts the server below a path, tell the page: `/voice/webrtc_client.html?webrtc=/voice`.
- `EASYCAT_WEBRTC_STATS_PATH=stats.jsonl` writes down how good the connections are.

[`examples/ec2_webrtc`](../../examples/ec2_webrtc) sets all of this up on a machine at AWS.

## WebTransport servers

WebTransport is HTTP/3, over UDP. Use it when your client wants it and everything on the way lets UDP through.

```python
app.run("webtransport", host="0.0.0.0", certfile="cert.pem", keyfile="key.pem")
```

`EASYCAT_WEBTRANSPORT_CERT` and `EASYCAT_WEBTRANSPORT_KEY` also name the certificate. Clients connect to
`https://host:4433/easycat`. The server speaks nothing but HTTP/3, so it does not answer the health checks below. If it
refuses to start because of `aioquic`, install the version of the `webtransport` extra: EasyCat needs a part of it to
limit how much memory a slow client can take.

## Phones

[Phone calls](../reference/telephony.md) explains the settings of `"twilio"` and `"telnyx"` and the proxy in front of
them. Two things matter in production. The provider must reach two ports, one for webhooks and one for the sound. And the
caller hears a busy signal when the server is full.

## Inside your own FastAPI or Starlette app

If you have a web app already, give the bot a route in it. Install `fastapi` or `starlette` with a server such as
`uvicorn`, and connect each socket to a session:

```python
import os
import secrets

from fastapi import FastAPI, WebSocket

from easycat import VoiceApp
from easycat.server import SessionManager
from easycat.transports import WebSocketTransport

bot = VoiceApp(agent, greeting="Hi! How can I help?")
calls = SessionManager()
web = FastAPI()


@web.websocket("/talk")
async def talk(socket: WebSocket) -> None:
    given = socket.headers.get("authorization", "")
    expected = f"Bearer {os.environ['TALK_TOKEN']}"
    # As bytes, because the comparison raises on text that is not ASCII.
    if not secrets.compare_digest(given.encode(), expected.encode()):
        await socket.close()
        return
    await calls.run(bot.session(WebSocketTransport.from_starlette(socket)))
```

The client speaks the [same protocol](../reference/browser-protocol.md) as with `app.run("websocket")`. Who may connect
and how many is up to your app. Call `await calls.stop_all()` when it shuts down, and
[set up logging](../observability.md#logs), because EasyCat prints nothing by itself here.

## Shutting down

On Ctrl+C, on `SIGTERM`, and when you set `stop`, a server ends its calls politely:

1. It turns new callers away.
2. It closes its port. Health checks now fail to connect.
3. It lets the bot finish the sentence that it is saying, for up to 10 seconds, and then hangs up. A caller who is
   speaking is cut off at once. All of this takes at most `drain_timeout_s`.
4. It stops what is left by force, for at most `force_shutdown_timeout_s`.

Give the process at least the sum of the two before you kill it. That is `TimeoutStopSec` in systemd,
`terminationGracePeriodSeconds` in Kubernetes, and `stop_grace_period` in Compose.

A server does not wait for callers to hang up. To replace one without cutting anybody off, take it out of the load
balancer, wait until `active_sessions` in `/metrics` is 0, and stop it then.

## Health and metrics

All servers but WebTransport answer these on their HTTP port, which for phones is the one for webhooks:

| Path | Answer | Token |
|---|---|---|
| `GET /health/live` | `200 {"status": "ok"}` while the program can answer | no |
| `GET /health/ready` | the same, or `503 {"status": "not_ready", "reasons": [...]}` when it is `draining` or `at_capacity` | no |
| `GET /metrics` | the numbers below, as JSON | yes |

Let the load balancer ask `/health/ready`, and let whatever restarts the program ask `/health/live`. A full server is
healthy, so do not restart it.

| Number | What it counts |
|---|---|
| `active_sessions`, `max_sessions` | conversations now, and the limit |
| `draining` | whether it is shutting down |
| `requests_total` | HTTP requests, without WebSocket connections |
| `sessions_rejected_total` | callers who were turned away because the server was full, was shutting down, or did not like their token |

A phone server starts without `EASYCAT_SERVE_TOKEN`, but then it refuses everybody who asks for `/metrics`.
[Observability](../observability.md#metrics-and-traces) has the metrics for OpenTelemetry.

## Behind a load balancer

- **Pass WebSockets on.** The proxy must forward the `Upgrade` and `Connection` headers, and must not buffer or time out a
  connection that lives as long as a call.
- **Keep a caller on one server.** A session lives in the memory of one process. The browser page sends several requests
  for one conversation, so they must reach the same process: use sticky routing.
- **Run one process per port.** To use more CPU cores, start more processes behind the load balancer. A server does not
  start workers.

## Recordings

The default `debug="light"` keeps recordings in memory and writes nothing. With `debug="full"`, mount a disk that survives a
new deployment, and decide who may read it: it holds the voices of your callers.
[Observability](../observability.md#files-and-space) says what is stored where and for how long, and the Docker page has
[a volume](docker.md#persisting-the-journal-across-restarts) and [a copy in object
storage](docker.md#copying-journals-to-object-storage-with-litestream).
