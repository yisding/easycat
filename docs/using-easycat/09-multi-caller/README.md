# Chapter 9: Serve Many Callers

On your laptop there is one microphone, one session and one patient person. Put the same app on a
server and new things go wrong. A caller hears an answer meant for somebody else. Everyone's audio
stutters whenever one customer's order is looked up. The eleventh caller slows down the other ten. You
deploy a fix, and every conversation in progress is over.

This chapter runs a small server and shows the rule behind each of those.

## Prerequisites

- Complete [chapter 6](../06-session-control/) for the life of one session.
- If you followed the earlier chapters, you have everything you need. Otherwise run `uv sync --group dev`
  from the repository root.
- You need no key and no microphone. The scripts use the network only inside your own machine.

## Three callers, two slots

```bash
uv run python docs/using-easycat/09-multi-caller/three_callers.py
```

This starts a real EasyCat WebSocket server with room for two calls. One stranger without a password
tries to connect, then three callers dial at the same moment, then one more dials after the others
have hung up:

```text
Two slots
  no token  refused: HTTP 401
  caller A  This is conversation 1.
  caller B  This is conversation 2.
  caller C  refused: 1013 Server is at the configured session limit
  later     This is conversation 3.
```

The next sections explain each line, and then the second half of the output.

## One connection, one fresh session

A session holds one person's audio queues, turn state and conversation. Share it and two people are
talking into one conversation. So you give the server a function that builds a new config for each
caller:

```python
from easycat import EasyConfig
from easycat.server import run_websocket_config_server


def config_for(transport):
    return EasyConfig(transport=transport, agent=build_agent())


run_websocket_config_server(config_for)
```

EasyCat calls `config_for` once for every caller it accepts, and hands it that caller's own transport.
That is why A and B are in conversations 1 and 2, and why the later caller gets a new conversation 3
and not a used one.

Build everything that remembers something inside the function: the agent, its history, an open order. A
thing that never changes, or a client documented as safe to share, such as a database pool, can live
outside. If callers ever hear each other's answers, look for an object created at import time.

## Every caller shares one event loop

All the calls in a process take turns on a single thread. That works well, because a voice session
spends nearly all its time waiting. It also means that code which refuses to wait its turn stops
everybody. In the second half of the run, caller A's agent looks something up while caller B is
listening to a reply:

```text
Longest silence inside caller B's reply
  A's agent does not wait      21 ms
  A's agent awaits for 1 s     24 ms
  A's agent blocks for 1 s   1007 ms
```

Audio arrives in 20 ms pieces, so 21 is a perfect score. `await asyncio.sleep(1)` costs B nothing.
`time.sleep(1)` in A's agent put a one-second hole in B's sentence, and B had no part in it.

In real code the culprit is a plain `requests.get(...)`, a synchronous database driver, or a long
calculation. Use an async client, or push the call to a thread with
`await asyncio.to_thread(slow_function)`. EasyCat's slow-handler warning
([chapter 6](../06-session-control/)) catches some of these. A load test with two callers catches the
rest.

## Authentication happens before allocation

The stranger was refused before EasyCat created a session, opened a provider connection or used a
slot. If checks came later, anybody could fill your server without a password.

Set a token on the server and send it with each connection:

```python
WebSocketSessionServerConfig(auth_token=token)  # from easycat.transports
```

```text
Authorization: Bearer <token>
```

`run_websocket_config_server(config_for)`, called without a config object, reads the token from
`EASYCAT_WS_TOKEN`. As soon as you pass a config object, that variable is ignored and `auth_token=` is what
counts. `serve_websocket_config_sessions` never reads it. (`VoiceApp` uses another name,
`EASYCAT_SERVE_TOKEN`, and so does the `VoiceServer` example below.)

Browsers cannot add that header to a WebSocket. `run_websocket_config_server(..., allow_query_token=True)`
accepts the token in the address instead, but addresses end up in logs and histories, so keep that for
development.

A token answers "may you come in?" It does not say who is calling. When different customers need
different agents or data, use a signed token per caller and read it again inside `config_for`. The
production guide shows [the full pattern](../../deployment/production-servers.md#binding-a-typed-principal).

### Non-loopback binds fail closed

`127.0.0.1` can only be reached from your own machine, so no token is required there. Listen on
`0.0.0.0` without one and EasyCat raises `ValueError` before it opens the port. If you meet that
error in a deployment, add the token. `unsafe_allow_no_auth=True` turns the check off, and leaves
your model bill open to whoever finds the address.

## Capacity rejects instead of queueing callers

Caller C got an immediate "no", with close code 1013, which means "try again later". C did not wait in
a queue, for two reasons. A caller who hears nothing hangs up within seconds. And accepting one call
too many would harm the calls already running.

Your client should treat 1013 as "busy": say so, wait a little, try again, or send the call elsewhere.

To choose `max_sessions`:

1. Run one session and measure its CPU. Voice detection, smart turn and noise reduction run on your
   machine. The model and the speech services usually do not.
2. Look up how many simultaneous streams each provider allows on your plan. This is often the lower
   number.
3. Take the smaller of the two, leave some headroom, and run a load test at that level while
   listening to one of the calls.

The limit applies to one process. Four worker processes with `max_sessions=20` accept 80 calls in
total, and each process knows only its own.

## The helper owns connection teardown

A caller can disappear at any time: a tunnel, a flat battery, a crash while the session is starting.
In every case the server helper stops the session and gives the slot back, which is how the later
caller got in. If you build your own server around `Session`, that becomes your job.

`main.py` takes the parts out of the server so you can see them work, including when a session fails
while starting or stopping:

```bash
uv run python docs/using-easycat/09-multi-caller/main.py
```

```text
PASS auth: missing bearer token rejected before session creation
PASS capacity: extra caller rejected instead of queued
PASS isolation: released slot created fresh session 2
PASS shutdown: draining rejected new work and stopped session 2
PASS bind guard: public unauthenticated endpoint failed closed
```

## Which server should you choose?

| You want | Use |
|---|---|
| One conversation on this computer | `VoiceApp.run("local")` |
| A WebSocket server and nothing else | `run_websocket_config_server(...)` |
| The same, inside your own asyncio program | `serve_websocket_config_sessions(...)` |
| Browsers and WebSocket clients, health checks and metrics, one shared limit | `VoiceServer.from_app(...)` |
| Phone calls | [chapter 10](../10-telephony/) |
| HTTP/3 clients | `run_webtransport_config_server(...)`, see the [production guide](../../deployment/production-servers.md#webtransport-servers) |

**WebRTC or WebSocket?** For people in browsers, choose WebRTC. It was made for unreliable networks: a
late packet is skipped, and the call moves on. A WebSocket delivers everything in order, so one lost
packet holds up all the sound behind it. The price of WebRTC is setup. The page has to be served over
HTTPS before a browser allows the microphone, and callers behind strict firewalls need a relay (a TURN
server). WebSocket is the easier choice between two servers on a good network.

## Use `VoiceServer` for one production process policy

`VoiceServer` serves WebRTC and WebSocket from one process, with one limit and one token for both, and
adds health and metrics addresses. It needs the `webrtc` extra even if you only use WebSocket. Keep
`quickstart` as well, because your app's agent and VAD come from it
(`uv sync --extra quickstart --extra webrtc --group dev`):

```python
from easycat.server import VoiceServer, VoiceServerConfig, bearer_auth_from_env

server = VoiceServer.from_app(
    app,  # the VoiceApp you have been building since chapter 0
    VoiceServerConfig(
        host="0.0.0.0",
        port=8080,
        max_sessions=64,
        auth=bearer_auth_from_env("EASYCAT_SERVE_TOKEN"),
    ),
)
server.run()
```

Two details are easy to miss:

- **It listens on two ports.** HTTP, health and WebRTC are on 8080. WebSocket callers connect to
  `/ws` on the next port up, 8081. On 8080 that path answers 404, so open and route both.
- **A bad token looks different.** The WebSocket helper refuses the handshake with HTTP 401.
  `VoiceServer` accepts the connection and closes it at once with code 1008.

`/health/ready` answers 503 while the server is full. Load balancers use it to choose where to send
the next caller. [Chapter 11](../11-production-ops/) covers what to do with it.

## Graceful shutdown is admission control plus a deadline

You deploy a new version while forty people are talking. The old process gets a shutdown signal, and
`server.run()` stops accepting callers at once. What happens to the forty depends on one setting:

| | `drain_mode="stop_sessions"` (default) | `drain_mode="await_natural_end"` |
|---|---|---|
| A caller who is waiting for a reply, or hearing one | hears it to the end, then the call is over | carries on until they hang up |
| Every other caller | the call is over at once | carries on until they hang up |
| `drain_timeout_s` (default 30) | the longest that last reply and the cleanup may take | how long callers get before they are cut off |
| Good for | development, scripts, an emergency | rolling deploys |

The default sounds more patient than it is. It stops every session straight away, and all that a stopped
session still does is finish its current reply, for up to ten seconds
([chapter 6](../06-session-control/)).

For deploys, choose `await_natural_end` and set `drain_timeout_s` near your longest acceptable call.
Thirty seconds is shorter than most phone calls. Then give the process manager more time than
`drain_timeout_s` and `force_shutdown_timeout_s` together, or it will kill the process during the wait.
`stop(force=True)` skips the wait.

The stand-alone helpers, such as `run_websocket_config_server`, and the phone servers of the next chapter
have no `drain_mode`. They let a reply in progress finish and then end every call.

## What you should be able to answer now

> A caller heard somebody else's order number. What do I look for?

Something that remembers a conversation and was created outside `config_for`.

> Does `max_sessions=64` make caller 65 wait?

No. Caller 65 is told that the server is full.

> Everybody's audio stutters at the same moment. Where do I look?

For code in one session that blocks the event loop, or a machine that has run out of CPU.

## What's next

Do [the exercises](./EXERCISES.md). [Chapter 10](../10-telephony/) applies the same rules to phone
calls, where the audio is worse and another company holds the line.
