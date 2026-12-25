# Production multi-client servers

EasyCat production servers should create **one EasyCat `Session` per live
browser client, WebTransport connection, or phone call**. Do not share a
single transport instance across callers: each transport keeps its own audio
queues, outbound playback state, interruption state, browser event channel,
and debug journal context.

## The standard server shape

Use this shape for every network transport:

1. Accept a client connection or signaling offer.
2. Create a fresh per-client transport.
3. Build an `EasyConfig` with that transport.
4. Create one `Session` and `await manager.run(session)`. `SessionManager` starts
   it, waits until the caller leaves or the bot ends the call, and stops it.
5. Release the concurrency slot.
6. During process shutdown, stop the listener first, then stop active sessions
   with `await manager.stop_all()`.

The built-in server helpers already implement that lifecycle for browser and
WebTransport clients. Twilio's app factory follows the same pattern for phone
calls and adds Twilio webhook/status routing.

## WebSocket servers

Use `run_websocket_config_server()` for a simple synchronous entry point, or
`serve_websocket_config_sessions()` inside your own asyncio supervisor:

```python
from easycat import require_env
from easycat.config import EasyConfig
from easycat.server import run_websocket_config_server

require_env("OPENAI_API_KEY")


def config(transport):
    from agents import Agent

    return EasyConfig(
        transport=transport,
        agent=Agent(name="assistant", instructions="Be concise."),
    )


run_websocket_config_server(config)
```

Set `EASYCAT_SERVE_TOKEN` before exposing the server beyond loopback, and tune
`EASYCAT_WS_MAX_SESSIONS` from measured CPU/RAM capacity. Non-browser clients
should authenticate with `Authorization: Bearer <token>`.
`EASYCAT_WS_DRAIN_TIMEOUT_S` (default `30`) controls the graceful session
window, while `EASYCAT_WS_FORCE_SHUTDOWN_TIMEOUT_S` (default `10`) bounds
forced cleanup.

`?token=` query authentication is off by default, because URLs end up in logs.
The bundled WebSocket browser client relies on it (browsers cannot set headers on
the WebSocket handshake), so pass `allow_query_token=True` as a loopback/dev
opt-in to use that client with a token:

```python
run_websocket_config_server(config, allow_query_token=True)  # dev only
```

The bundled WebRTC client sends `Authorization: Bearer` and does not need it.

## Inside your own FastAPI or Starlette app

When you have a web app already, give the bot a route in it. Install `fastapi` or
`starlette` with a server such as `uvicorn`, and connect each socket to a session:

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
    if not secrets.compare_digest(given, f"Bearer {os.environ['TALK_TOKEN']}"):
        await socket.close()
        return
    await calls.run(bot.session(WebSocketTransport.from_starlette(socket)))
```

The client speaks the [same protocol](../browser-playground.md) as with
`app.run("websocket")`. Who may connect is up to your route, and so are the limits of
your web server. Call `await calls.stop_all()` when your app shuts down.

EasyCat logs nothing until your program sets up logging. Add
`logging.basicConfig(level=logging.WARNING)`, or your own setup, to see for example that a
provider refused your key.

## Unified auth model

The WebSocket, browser, and WebTransport servers share one token check
(`easycat._internal.auth`): `Authorization: Bearer <token>`, compared in constant
time, with `?token=` as an opt-in. A blank token counts as no token.

**A public bind needs a token.** Each of these servers raises `ValueError` at
startup when it would bind a non-loopback host (for example `0.0.0.0`) without
one. The **only** escape hatch is `unsafe_allow_no_auth=True`. The Twilio and
Telnyx servers check the provider's signature on every webhook and a one-time
token on the media socket instead, because provider callbacks must be public;
local microphone transports do not bind a network listener.

### Binding a typed principal

The server's token says that a caller may connect. Who the caller is belongs to
your application: send it as its own signed value and verify that in the config
factory, which runs once per caller and can read the accepted handshake from the
transport.

```python
from dataclasses import dataclass

from easycat.config import EasyConfig
from easycat.server import run_websocket_config_server
from easycat.transports import WebSocketConnectionTransport


@dataclass(frozen=True)
class CallPrincipal:
    tenant_id: str
    agent_version_id: str
    call_id: str


def config(transport: WebSocketConnectionTransport) -> EasyConfig:
    # Application code verifies the signature, expiry, audience, and claims, and
    # raises when one of them is wrong. That closes the connection.
    principal: CallPrincipal = verify_call_context(transport.request.headers.get("X-Call-Context"))
    return EasyConfig(
        transport=transport,
        agent=build_agent(principal.tenant_id, principal.agent_version_id),
        session_id=principal.call_id,
    )


run_websocket_config_server(config)
```

Do not read a claim without verifying it. For WebRTC, use the same pattern with
`transport.offer_request`.

## Graceful shutdown

On `SIGINT` or `SIGTERM` every built-in server drains the same way:

1. It turns new callers away: a WebSocket closes with code `1013` and the reason
   `Server is draining`, and a WebRTC offer gets `503`.
2. It closes its listeners. From here on new clients, and health probes, get
   "connection refused".
3. It stops every session gracefully and waits up to `drain_timeout_s` for them.
   A reply in progress finishes, for up to 10 seconds, and the caller's
   connection stays up meanwhile. A caller who is talking or silent is
   disconnected at once.
4. It stops whatever is still active by force; `force_shutdown_timeout_s` bounds
   that phase.

The process manager must allow `drain_timeout_s` plus `force_shutdown_timeout_s`
before it kills the process.

There is no mode that waits for callers to hang up. For a rolling restart, take
the server out of the load balancer first, wait until `/metrics` reports no
`active_sessions` (or as long as you accept to wait), and send `SIGTERM` then.

## WebRTC browser servers

Use `run_webrtc_config_server()` for browser microphone deployments that need
many simultaneous tabs/users in one process:

```python
from easycat import require_env
from easycat.config import EasyConfig
from easycat.server import run_webrtc_config_server
from easycat.transports import webrtc_transport_config_from_env

require_env("OPENAI_API_KEY")


def config(transport):
    from agents import Agent

    return EasyConfig.browser(
        transport=transport,
        agent=Agent(name="assistant", instructions="Be concise."),
    )


run_webrtc_config_server(config, webrtc_transport_config_from_env())
```

Each `POST /offer` creates an isolated EasyCat session. `GET /config` serves
ICE server configuration for the bundled browser client, `POST /stats` accepts
sanitized WebRTC stats snapshots, and `/health` reports `status`,
`active_sessions`, and `max_sessions`.
For public deployments, put the signaling server behind HTTPS so
`getUserMedia()` works, set `TURN_SERVER_URL`, `TURN_USERNAME`, and
`TURN_CREDENTIAL` so callers behind a strict firewall can connect through your
TURN server, set `EASYCAT_SERVE_TOKEN` so
`/config`, `/offer`, and `/stats` require a bearer token, and tune
`WEBRTC_MAX_SESSIONS` from load-test data before raising the default cap. The
bundled client can read that token from its initial `#token=` fragment, removes
it from the visible URL, and forwards it in the `Authorization` header. URL
fragments are not included in HTTP requests, while direct `?token=` query
authentication remains off unless `allow_query_token=True` is configured directly on `WebRTCTransportConfig`; the environment helper has no opt-in.

The server can use configured TURN credentials without returning TURN entries
from `/config`: the browser receives STUN-only config while the server peer can
still gather a relay candidate. Browser-side relay requires
`WEBRTC_EXPOSE_ICE_CREDENTIALS=1`; expose only short-lived TURN credentials (or
use this with a trusted demo), because every authorized client can read them.

Set `EASYCAT_WEBRTC_STATS_PATH` to append sanitized browser connection stats to a
JSONL file.

When a reverse proxy serves the app under a path, name that path in `?webrtc=`,
for example `/voice/webrtc_client.html?webrtc=/voice`: the bundled client then
sends its requests to `/voice/offer`, `/voice/config`, and `/voice/stats`.

## WebTransport servers

Use `run_webtransport_config_server()` when the client needs HTTP/3 + QUIC
streaming semantics and your ingress can support UDP/443 end to end. Keep
WebTransport behind the optional `webtransport` extra and deploy it only where
certificate, HTTP/3, QUIC, and load-balancer support are explicit.

`WebTransportTransportConfig` defaults to `host="127.0.0.1"`. For a public
bind, set `auth_token` (the example reads `EASYCAT_SERVE_TOKEN`); the HTTP/3
CONNECT is rejected with `401` before a session is created unless it carries
`Authorization: Bearer <token>`. Browser WebTransport cannot set arbitrary
CONNECT headers, so browser deployments must explicitly set
`allow_query_token=True` and connect to
`https://host/easycat?token=<token>`. Query-token auth is off by default, and
token-bearing URLs must be treated as secrets. Use
`unsafe_allow_no_auth=True` only for a deliberately unauthenticated public
endpoint.

EasyCat bounds stalled-client memory by inspecting aioquic's per-stream send
buffer. Because aioquic doesn't expose that value publicly, server startup
preflights the required private access path and refuses to bind with an
incompatible aioquic release. Treat that startup error as a dependency
compatibility failure; install the supported extra version or upgrade EasyCat
rather than bypassing the check.

## Twilio multi-call servers

Use `app.run("twilio")`, or `await app.serve("twilio")` inside your own event loop, as
the production starting point for phone calls. The server authenticates Twilio's HTTP
webhooks and media WebSocket handshake before minting tokens or constructing
provider sessions, caps concurrent calls, and stops all sessions during
shutdown. `examples/twilio_app.py:create_app` is the lower-level reference when
you also need outbound-call, status-callback, or SMS routes.

For public Twilio deployments:

- Generate TwiML with a `wss://` stream URL.
- Validate `X-Twilio-Signature` on both HTTP webhooks and the media WebSocket
  handshake.
- Put call-control endpoints behind bearer auth before enabling outbound calls.
- Preserve Twilio `CallSid` and `StreamSid` in logs and metrics.
- Send barge-in `clear` messages when interruption policy requires clearing
  already-buffered Twilio playback.

## Telnyx multi-call servers

Use `app.run("telnyx")`, or `await app.serve("telnyx")` inside your own event loop, as
the production starting point for Telnyx Call Control v2 calls. The server verifies
Telnyx's Ed25519 webhook signatures, answers `call.initiated` with a one-time
stream token embedded in the media `stream_url`, rejects calls as busy when it
is full, and hangs up on every call during shutdown.
`examples/telnyx_app.py:create_app` is the reference for a FastAPI app of your
own that also places calls.

For public Telnyx deployments:

- Set `TELNYX_STREAM_URL` to a public `wss://` URL; it is rejected otherwise.
- Verify `telnyx-signature-ed25519` on every webhook (five-minute replay
  window).
- Treat the stream token as the entire media auth boundary — EasyCat does not
  check Telnyx's signature on the WebSocket handshake.
- Preserve `call_control_id` in logs and metrics for call lifecycle routing.
- L16 @ 16 kHz is the default negotiated codec and matches EasyCat's internal
  bus exactly.

## Journal persistence, replication, and metrics scraping

`debug="full"` (opt in — the `EasyConfig` default is the in-memory
`debug="light"`, which writes nothing to disk) writes a crash-durable SQLite
journal per session under `EasyConfig.data_dir` when set, otherwise
`EASYCAT_DATA_DIR` (default `.easycat`) — see
[`src/easycat/journal/DURABILITY.md`](../../src/easycat/journal/DURABILITY.md)
for the exact durability guarantees and storage layout — that page owns the
batch-commit window, the `PRAGMA synchronous` setting, and the per-backend
crash-recovery matrix, so this page does not restate the numbers. In outline:
records commit in bounded batches plus at every turn boundary, the SQLite WAL
is auto-checkpointed during long calls, and persistent journal work is
offloaded from the live audio loop. That promise only holds if the resolved
data directory is a **persistent** path: a container without a
volume mounted there, or a process directory that gets wiped on redeploy,
silently discards every journal. The Docker-specific version of this guidance
— including the image's `VOLUME` declaration and named-volume compose
config — lives in
[docker.md's "Persisting the journal across restarts"](docker.md#persisting-the-journal-across-restarts);
the same `EASYCAT_DATA_DIR` mount requirement applies to any long-lived
process host (systemd unit, EC2 instance, Kubernetes `Deployment`), not just
containers.

For a continuous off-host copy instead of periodic filesystem backups, run
Litestream as a sidecar that watches the journal directory; it needs no EasyCat
setting.
[docker.md's "Copying journals to object storage with Litestream"](docker.md#copying-journals-to-object-storage-with-litestream)
has the configuration.

**Metrics scraping.** For counts, poll `GET /metrics` (see
[Health and metrics](#health-and-metrics)); it needs no OTel SDK. For histograms
and traces, install an OTel SDK/exporter and initialize
`MeterProvider`/`TracerProvider` yourself before creating sessions (EasyCat's
`easycat._internal.telemetry` facade is a no-op without one); point the standard
`OTEL_EXPORTER_OTLP_ENDPOINT` / `OTEL_EXPORTER_OTLP_PROTOCOL` /
`OTEL_SERVICE_NAME` environment variables at your collector, which then bridges to
a Prometheus scrape target or your backend of choice. See
[observability.md](../observability.md#d-opentelemetry-facade) for the full
metric/attribute catalog and the PII-safety allow-list, and docker.md's
["Scraping metrics"](docker.md#scraping-metrics) for the container-specific
walkthrough.

## Health and metrics

The browser, WebSocket, Twilio, and Telnyx servers answer three more paths on
their HTTP port. For the phone servers that is the webhook's port, not the media
port.

| Path | Answer | Token |
|---|---|---|
| `GET /health/live` | `200 {"status": "ok"}` while the process can answer | none |
| `GET /health/ready` | the same, or `503 {"status": "not_ready", "reasons": [...]}` | none |
| `GET /metrics` | the server's counts as JSON | the server's bearer token |

The `reasons` are `draining` and `at_capacity`; they never name a caller or a
setting. Point a load balancer or a Kubernetes readiness probe at `/health/ready`
and a liveness probe at `/health/live`. A full server is healthy, so do not
restart it for a failed readiness probe.

`/metrics` answers with `active_sessions`, `max_sessions`, `draining`,
`requests_total` (HTTP requests, without the callers' WebSocket connections), and
`sessions_rejected_total` (callers turned away because the server was full or
draining, or because their token was wrong). It is open when
the server has no token, which a public bind does not allow by accident. The phone
servers have no caller token, so there it is `EASYCAT_SERVE_TOKEN`; without that
variable, `/metrics` answers `401` unless `host` is a loopback address.

On a WebSocket server these three paths are reserved: a client that opens a
WebSocket on one of them gets the HTTP answer.

The browser server also keeps `GET /health`, with `status`, `active_sessions`, and
`max_sessions`, without a token.

A WebTransport server speaks HTTP/3 over UDP and has no plain HTTP listener, so it
answers none of these. Probe it with a WebTransport client.

## Operations checklist

- **Ingress:** terminate TLS/WSS at a reverse proxy or load balancer; forward
  WebSocket upgrade headers; avoid proxy buffering on streaming routes.
- **Workers:** in-memory session registries are per process. Use sticky routing
  or an external control plane if a deployment uses multiple workers and needs
  cross-session control.
- **Limits:** set per-process session caps (`EASYCAT_WS_MAX_SESSIONS`,
  `WEBRTC_MAX_SESSIONS` / `WebRTCTransportConfig.max_sessions`, or
  WebTransport's `max_concurrent_sessions`) and load test before raising them.
- **Shutdown:** take the server out of the load balancer first, stop accepting new
  connections, give live calls a bounded drain window, then force-stop remaining
  sessions before the process manager's graceful-shutdown timeout expires.
- **Persistence:** mount the resolved data root before running with
  `debug="full"` in production. `EasyConfig.data_dir` takes precedence over
  `EASYCAT_DATA_DIR`; when neither is set, the root is `.easycat`. See
  "Journal persistence, replication, and metrics scraping" above.
- **Health probes:** point liveness/readiness checks at `/health/live` /
  `/health/ready`; a WebTransport server has no plain HTTP listener and needs its
  own probe.
- **Observability:** export journals/debug bundles, track connect/disconnect
  counts, close codes, queue drops, WebRTC ICE states, Twilio `stop` events,
  and first-audio latency per transport.

## Source references

This guide follows the current official operational guidance from FastAPI
lifespan docs, Starlette WebSocket/lifespan docs, Uvicorn deployment/server
behavior docs, aiortc's peer-connection API and server example, Twilio Media
Streams/TwiML docs, and aioquic WebTransport examples.

## Copyable commands

```bash
uv run python examples/ws_server.py
uv run python examples/webrtc_server.py
uv run python examples/webtransport_server.py
uv run uvicorn examples.twilio_app:create_app --factory --host 0.0.0.0
uv run pytest tests/transports/test_websocket_session_server.py
uv run pytest tests/transports/test_webrtc_config.py
uv run pytest tests/transports/test_webrtc_lifecycle_server.py
uv run pytest tests/transports/test_webtransport_session.py
```
