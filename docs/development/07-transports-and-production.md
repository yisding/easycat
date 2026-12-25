# Chapter 7 — Transports and Production Servers

A transport moves audio for one session. A server authenticates, admits,
constructs, tracks, and drains many sessions. Keeping those responsibilities
separate prevents a WebSocket class from becoming an alternate application
server and prevents examples from inventing their own production lifecycle.

## 7.1 Transport Contract

The core [`Transport`](../../src/easycat/providers.py) contract has four
operations:

```mermaid
stateDiagram-v2
    [*] --> Disconnected
    Disconnected --> Connected: connect()
    Connected --> Receiving: receive_audio()
    Receiving --> Connected: stream pauses/ends
    Connected --> Connected: send_audio(chunk)
    Connected --> Disconnected: disconnect()
    Disconnected --> [*]
```

`receive_audio()` returns an async iterator of `AudioChunk`.
`send_audio()` returns whether the chunk was accepted at that transport's
delivery boundary. Optional capabilities add:

- buffered-audio clearing during barge-in;
- playback acknowledgements;
- pending local playout duration;
- delivery callbacks after clearable buffers;
- playback-time AEC reference frames; and
- a nonblocking-send declaration used for first-frame ownership.

Transport implementations live under
[`transports/`](../../src/easycat/transports). The public out-of-tree base
surface in [`transports/base.py`](../../src/easycat/transports/base.py)
provides `AudioQueueMixin` and `ServerTransportBase`; it is re-exported from
`easycat.transports`, not top-level `easycat`.

## 7.2 One Session Versus Many

```mermaid
flowchart TD
    SINGLE["single caller/device"]
    TRANSPORT["one transport instance"]
    SESSION["one Session"]

    LISTENER["server listener"]
    CONN1["connection transport A"]
    CONN2["connection transport B"]
    S1["Session A"]
    S2["Session B"]

    SINGLE --> TRANSPORT --> SESSION
    LISTENER --> CONN1 --> S1
    LISTENER --> CONN2 --> S2
```

Local microphone mode owns one transport and one session. Browser,
WebSocket, WebRTC, WebTransport, and telephony serving modes need a fresh
connection transport and session per client.

Never share a connected transport, live provider, or stateful bridge merely
because the config object is shared. Per-connection factories should receive
the new transport and build fresh session-scoped collaborators.

## 7.3 VoiceApp Product Modes

[`VoiceApp`](../../src/easycat/app.py) is the product-level facade:

| Where | One session for | Settings |
| --- | --- | --- |
| `local` | the person at the microphone | `LocalTransportConfig` |
| `text` | the person at the keyboard, without audio | none |
| `browser` | each WebRTC connection | `BrowserServerConfig` |
| `websocket` | each WebSocket connection | `WebSocketServerConfig` |
| `webtransport` | each HTTP/3 CONNECT | `WebTransportServerConfig` |
| `twilio` | each call, with a TwiML webhook beside the media listener | `TwilioServerConfig` |
| `telnyx` | each call, with a Call Control webhook beside the media listener | `TelnyxServerConfig` |

The app is a description and holds nothing live. What one caller needs for itself comes
from a factory:

1. a class or a function in place of a part, such as `VoiceApp(make_agent)`; or
2. `per_session(app, transport)`, which returns the app or the session for one caller.

```mermaid
flowchart TD
    APP["VoiceApp"]
    WHERE{"where"}
    LOCAL["one Session on this machine"]
    SERVER["server for that place"]
    CONN["new connection transport"]
    PER["per_session(app, transport)"]
    SESSION["app.session(transport)"]

    APP --> WHERE
    WHERE -->|local, text| LOCAL
    WHERE -->|browser, websocket, webtransport, twilio, telnyx| SERVER
    SERVER --> CONN --> PER --> SESSION
```

`_launch/places.py` maps each word to its settings and its server, `_launch/check.py`
looks for what is missing, and `_launch/runner.py` runs the bot until it is over.

`VoiceApp.run()` is synchronous and owns the event loop. `serve()` is
asynchronous and composes into an existing loop. Do not call `run()` from
inside a server or async test.

The shareability guard, `unshareable_settings()` in
[`session/_resolve.py`](../../src/easycat/session/_resolve.py), accepts
declarative specs and registered provider config dataclasses for multi-session
reuse, but rejects built stateful instances. The cases are covered in
[`tests/test_app.py`](../../tests/test_app.py) and
[`tests/agents/test_factory_reusable_spec.py`](../../tests/agents/test_factory_reusable_spec.py).

## 7.4 SessionManager

[`SessionManager`](../../src/easycat/server/session_manager.py) is a registry and
lifecycle owner for sessions keyed by connection identity:

```mermaid
sequenceDiagram
    participant H as Connection handler
    participant M as SessionManager
    participant S as Session

    H->>M: add(key, session)
    M->>S: await start()
    alt start succeeds
        M-->>H: registered live session
        H->>M: remove(key, force=...)
        M->>S: await stop()
        M->>M: release key after successful stop
    else start fails/cancels
        M->>M: release matching reservation
        M-->>H: re-raise
    end
```

`run(session)` is the whole diagram in one call: it registers the session under its
`session_id`, starts it, waits for `Session.wait_ended()`, and removes it. The
servers in this repository call `add` and `remove` themselves, because each of
them has a drain rule of its own.

The manager relies on idempotent `Session.stop()`. It retains a key until stop
completes successfully and owns one stop task per key, so a cancelled waiter
does not lose the actual teardown. Those keyed operations also share a named
runtime task cohort, which keeps a cancellation-surviving stop strongly owned
until the manager callback settles its key and exception policy.

The manager does **not** own admission capacity or server draining. Those are
process policy. It also documents that `connection()` bodies must not overlap
uncoordinated `remove/stop_all` calls for the same key; otherwise application
code could continue using an already stopped session.

## 7.5 Server Process Ownership

Each server owns one listener, or two for a phone server, and its own startup
rollback and shutdown order. What all of them need lives once in
[`server/`](../../src/easycat/server/):

| Module | Owns |
| --- | --- |
| [`capacity.py`](../../src/easycat/server/capacity.py) | `CapacityGate`: the session cap, the draining flag, and graceful-then-forced session stops |
| [`auth.py`](../../src/easycat/_internal/auth.py) | the bearer-token policy, the check of web pages when there is no token, and the guard against a public bind without one |
| [`health.py`](../../src/easycat/server/health.py) | `/health/live`, `/health/ready`, and `/metrics` |
| [`metrics.py`](../../src/easycat/server/metrics.py) | the OpenTelemetry names and labels of the server layer |
| [`websocket_runtime.py`](../../src/easycat/server/websocket_runtime.py) | connection handling and drain for the WebSocket and phone servers |

```mermaid
flowchart TD
    CLIENTS["caller"]
    AUTH["AuthPolicy"]
    GATE["CapacityGate\ncapacity + draining"]
    ROUTE["connection handler"]
    FACTORY["session factory(transport)"]
    MANAGER["SessionManager"]
    ACTIVE["active session map"]
    PROBES["OperationalEndpoints\n/health/ready, /metrics"]

    CLIENTS --> AUTH --> GATE --> ROUTE --> FACTORY --> MANAGER
    MANAGER --> ACTIVE
    GATE --> PROBES
```

`CapacityGate` sees every accepted and rejected conversation, so it also counts
them. The endpoints only read it, which is why a server needs one line to get
them: `add_to(app)` for aiohttp, or `answer_handshake(request)` in the
`process_request` hook of `websockets`. WebTransport has no plain HTTP listener
and therefore no such endpoints.

`CapacityGate` owns graceful stop workers, its cancellation-shielded drain
finisher, and per-session force escalations in one named task scope. Cancelling
the caller or reaching the hard force deadline therefore leaves any
cancellation-resistant teardown attached directly to the gate until it settles.
Best-effort drain awaits run inline unless they need a hard timeout. Timed
drain awaits must receive a task or future that its caller already owns; the
helper never turns a bare cleanup coroutine into detached work.

Each server module has one `serve(app, config, ...)`, which runs in the loop of
its caller. Only `VoiceApp.run()` owns a loop.

The raw-WebSocket runtime's final manager sweep starts in a named cleanup scope,
so a Session that resists the shared force deadline stays attached to that
runtime after `drain()` returns. Its surviving connection closes use a separate
named scope with the same property. Every server hard deadline waits on a future
that one of these scopes already owns: the shared wait primitive only requests
cancellation at the deadline and leaves the surviving task with its lifecycle
owner.

[`tests/server/`](../../tests/server/) runs each server kind on loopback:
`test_operational_endpoints.py` covers the endpoints and `SIGTERM`,
`test_shutdown_draining.py` what a connected caller experiences.

## 7.6 Authenticate Before Allocation

Public ingress must authenticate and validate bounds before constructing
providers or starting sessions:

```mermaid
flowchart LR
    REQUEST["connection / offer / webhook"]
    PARSE["bounded parse"]
    AUTH["authenticate + validate claims"]
    CAP["reserve capacity"]
    TRANSPORT["construct per-peer transport"]
    CONFIG["build config/providers"]
    SESSION["start session"]

    REQUEST --> PARSE --> AUTH --> CAP --> TRANSPORT --> CONFIG --> SESSION
```

The unified policy lives in [`_internal/auth.py`](../../src/easycat/_internal/auth.py).
Non-loopback binds are rejected without authentication unless an explicit
unsafe override is provided. A loopback server without a token still refuses a
request whose `Origin` is a page of another site, because every page the
developer visits can reach `localhost`. Browser query tokens are a separate opt-in
because browsers cannot set arbitrary WebSocket handshake headers; enabling
them expands where credentials may appear and requires redaction discipline.

Authentication after provider construction would let unauthenticated traffic
consume model memory, sockets, file descriptors, or paid resources. Stream
tokens must not be minted before authenticating the request that asks for
them.

## 7.7 WebSocket, WebRTC, and WebTransport

The WebSocket transport implementation lives in
[`transports/websocket.py`](../../src/easycat/transports/websocket.py). Server
connections receive a per-connection transport rather than sharing a
listener-level transport object.

WebRTC has two layers:

- [`transports/webrtc.py`](../../src/easycat/transports/webrtc.py) owns
  per-peer connection, tracks, audio, and negotiation state.
- [`server/browser.py`](../../src/easycat/server/browser.py) owns
  stateless/per-server route handling, admission, and per-offer transport
  construction. Each accepted offer also installs one named runtime cleanup
  task that waits for peer closure and releases its Session and capacity slot.
  Shutdown cancels those waiters, runs forced finalizers in a separate named
  cohort, and reports unexpected results with their task identities.

The standalone WebRTC server also owns its final force sweep as a named task.
The hard deadline may return before cancellation-resistant Session teardown,
but the sweep remains strongly owned until it settles.

Shared config/stats/health/CORS/root behavior lives once in
[`transports/webrtc_signaling.py`](../../src/easycat/transports/webrtc_signaling.py).
Both the single-peer transport and the multi-session server delegate there,
preventing two copies of security and signaling policy.

```mermaid
flowchart TD
    OFFER["POST /offer"]
    ROUTES["WebRTCRoutes\nshared auth/gate"]
    HANDLERS["WebRTCSignalingHandlers\nstateless endpoints"]
    PEER["new WebRTCTransport\nper offer"]
    CONFIG["per_session(app, peer)"]
    SESSION["Session"]

    OFFER --> ROUTES
    ROUTES --> HANDLERS
    ROUTES --> PEER --> CONFIG --> SESSION
```

WebRTC libraries are optional and loaded lazily at the route/feature boundary.
`import easycat.server` must not require aiohttp or aiortc.

### WebTransport

WebTransport is the third network transport and follows the same two-layer
split:

- [`transports/webtransport.py`](../../src/easycat/transports/webtransport.py)
  owns the listener and exports `WebTransportTransportConfig` and the
  transports. Beside it, `_webtransport_h3.py` handles HTTP/3 CONNECT,
  `_webtransport_session.py` frames one session's streams, and
  `_webtransport_connection.py` is the per-connection transport.
- [`server/webtransport.py`](../../src/easycat/server/webtransport.py) owns
  `serve()`, which constructs one transport and one session per accepted HTTP/3
  CONNECT, like the WebSocket and WebRTC servers.

Two properties are specific to it and worth knowing before reading the module:

- **Auth cannot use a header from a browser.** A browser cannot set
  `Authorization` on an HTTP/3 CONNECT, so the query-token path
  (`allow_query_token=True`) is not a convenience here the way it is for
  WebSocket — it is the only browser-reachable option. The default bind is
  loopback and a public bind without a token is refused, same as the other
  serve paths (§7.6).
- **Backpressure reads a private aioquic attribute.** Bounding stalled-client
  memory requires aioquic's per-stream send-buffer size, which aioquic does not
  expose publicly. Server startup preflights that access path and refuses to
  bind against an incompatible aioquic release rather than silently losing the
  bound. Treat a failure there as a dependency-compatibility problem.

`aioquic` lives behind the optional `webtransport` extra and is loaded lazily,
so `import easycat.server` must not require it. The operator-facing deployment
requirements are in
[production-servers.md](../deployment/production-servers.md#webtransport-servers),
and `examples/webtransport_server.py` with
`examples/webtransport_browser_client.html` shows both ends.

## 7.8 Twilio, Telnyx, and Telephony

[`telephony/twilio_server.py`](../../src/easycat/telephony/twilio_server.py) runs two
coordinated listeners:

```mermaid
flowchart LR
    TWILIO["Twilio"]
    HTTP["HTTP POST /twiml\nsignature validation"]
    TOKEN["one-time call-bound\nstream token"]
    XML["Connect/Stream TwiML"]
    WS["media WebSocket\nstart-frame validation"]
    TRANS["TwilioConnectionTransport"]
    SESSION["per-call Session"]

    TWILIO --> HTTP --> TOKEN --> XML --> TWILIO
    TWILIO --> WS --> TRANS --> SESSION
    TOKEN -. claims .-> WS
```

The public TwiML webhook validates Twilio's signature by default before
minting a media token. Proxy-header trust is explicit because it affects the
public URL used for signature reconstruction. The media listener independently
validates handshake/start claims and bounds how long a pre-start socket can
hold capacity.

[`telephony/telnyx_server.py`](../../src/easycat/telephony/telnyx_server.py)
mirrors the same two-listener shape for Telnyx Call Control v2. Both carriers
start, serve, and shut down through
[`telephony/_voice_server.py`](../../src/easycat/telephony/_voice_server.py);
the carrier modules own webhook verification and call answering:

- The webhook listener verifies Telnyx's Ed25519 signature over
  `{timestamp}|{raw_body}` with a five-minute replay window, then answers
  `call.initiated` with a one-time stream token embedded in the
  `stream_url`.
- The media WebSocket handshake is **not** signed by Telnyx, so the one-time
  token is the entire transport-auth boundary: it is consumed once in the
  start frame and bounded by TTL.
- Media negotiates L16 @ 16 kHz by default (the internal bus format); PCMU @
  8 kHz is the configured fallback negotiated from the authoritative
  `start.media_format`.

TwiML/token orchestration belongs above the transport. Per-call DTMF,
voicemail, IVR navigation, outbound state, screening, compliance, and session
actions are wired through `TelephonyConfig` and helpers
under [`telephony/`](../../src/easycat/telephony), not duplicated on the server
config. Telnyx session actions use native Call Control commands (transfer,
send DTMF, hangup) instead of TwiML redirects.

[`telephony/ivr.py`](../../src/easycat/telephony/ivr.py) is the outbound
counterpart to screening: `IVRNavigator` traverses a callee's phone menu before
the conversation starts. Two heuristics bracket the traversal —
`classify_ivr_prompt()` recognizes "press 1 for…" style prompts, and
`detect_human_after_ivr()` decides when a person has picked up — while an agent
callback chooses each action. `_ivr_decision.py` parses that callback's result
into a validated `IVRAgentDecision` rather than trusting model output: DTMF
output is validated (`telephony/dtmf.py`) before it becomes
`twiml_play_digits`, and prompt waits are bounded by an
`Epoch`/`Lease`-guarded timer member so a stale menu cannot drive a later
decision. `retry.py`, `number_health.py`, and `call_state.py` carry the
surrounding outbound-campaign policy.

The transport must filter stale/wrong stream frames and label trusted inbound
STT tracks so downstream telephony classifiers do not confuse bot/outbound
audio with caller speech. See
[`tests/transports/test_twilio_transport.py`](../../tests/transports/test_twilio_transport.py)
and
[`tests/transports/test_telnyx_transport.py`](../../tests/transports/test_telnyx_transport.py).

## 7.9 Draining and Shutdown

A production server stops accepting new sessions before tearing down live
ones:

```mermaid
sequenceDiagram
    participant P as Process
    participant G as CapacityGate
    participant L as Listeners
    participant H as Connection handlers
    participant S as Sessions

    P->>G: start_draining()
    G-->>H: reject new reservations
    P->>L: stop accepting
    P->>H: request natural connection close
    P->>S: graceful stop within budget
    P->>S: force-stop remaining sessions
    P->>H: cancel hung handlers
    P->>L: release listener resources
```

Soft `wait_for` cancellation is not always a hard bound: a coroutine can catch
or delay cancellation. Server helpers use explicit hard deadlines and can
terminate the enclosing connection/resource boundary.

In-progress startup is not published as live. Shutdown cancels and rolls it
back. A started session is registered before normal handling proceeds so the
drain owner can always find it.

[`docs/deployment/production-servers.md`](../deployment/production-servers.md)
documents the operator surface. Lifecycle tests live under
[`tests/server/`](../../tests/server) and transport-specific suites.

## 7.10 Supervisors and Passive Audio

[`SessionAudioBroadcaster`](../../src/easycat/server/supervisor.py) supports passive
listeners without turning the transport into a multi-consumer queue. Listener
queues are bounded; attach/detach and dropped-frame counts are visible as
events.

A supervisor is observational. It must not block the primary audio path or
silently consume frames that STT expected to receive.

## 7.11 Transport and Server Pitfalls

- **One live provider for all clients:** its state leaks across sessions; pass a
  factory, or use `per_session`.
- **Putting server policy on a transport:** admission, auth, and process drain
  need one owner across transport types.
- **Calling `asyncio.run` inside `serve()`:** nested loop ownership fails in
  servers and tests.
- **Authenticating after construction:** unauthenticated requests allocate
  scarce resources.
- **Publishing a session before start succeeds:** drain logic sees a partially
  initialized object.
- **Releasing a registry key before stop succeeds:** failed teardown becomes
  unreachable.
- **Using a soft timeout as a hard shutdown bound:** cancellation-resistant
  work can continue.
- **Duplicating WebRTC route handlers:** security/CORS/stats behavior drifts.
- **Trusting proxy headers by default:** signature reconstruction becomes
  attacker-controlled.
- **Letting invalid pre-start sockets hold capacity forever:** apply a bounded
  start-frame timeout.
- **Making optional server SDKs eager imports:** basic package import breaks
  without extras.

## Checkpoint

1. Why is a server not just a long-lived transport?
2. Which object owns capacity and draining, and which owns session keys?
3. Why can a `VoiceApp` with a live provider not serve several callers?
4. What must happen before a public request constructs providers?
5. Which WebRTC state is per-server and which is per-peer?
6. Why does Twilio use both webhook authentication and a call-bound stream
   token?

Previous: [Chapter 6 — Runtime, Journals, and Debugging](06-runtime-and-debugging.md).
Next: [Chapter 8 — Development and Testing](08-development-and-testing.md).
