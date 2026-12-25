# Browser Playground

Talk to your bot in the browser. `easycat serve bot.py` imports the `VoiceApp` in
your file, serves it together with EasyCat's bundled WebRTC page, and prints the
URL to open. The page shows a live transcript (user and bot), an interruption
indicator that lights up when you barge in, and a per-turn latency readout (final
user transcript → first bot audio).

## Quickstart

```bash
uv sync --extra quickstart --extra browser --group dev
test -e .env || cp .env.example .env
uv run easycat doctor --env-file .env
uv run easycat doctor --env-file .env --json
uv run --env-file .env easycat serve examples/voice_app.py
```

If the key is exported instead, use `uv run easycat doctor`; add `--json`
(`uv run easycat doctor --json`) for parseable checks.

Then open the printed URL (`Open http://localhost:8080`) and click **Start**.

- `--host` / `--port` choose where the server listens. The default is loopback
  (`127.0.0.1:8080`).
- `EASYCAT_SERVE_TOKEN` is the shared secret the signaling endpoints require.
  EasyCat refuses to listen beyond loopback without it. The page reads the token
  from the `#token=...` fragment of its own URL, which a browser never sends in the
  HTTP request, removes it from the visible URL, and forwards it as an
  `Authorization: Bearer` header. Put a remote server behind HTTPS: browsers only
  allow microphone access there, and a bearer token must not cross an unencrypted
  network.
- Add another place after the file to run the same `VoiceApp` there, for example
  `easycat serve bot.py websocket`.

`app.run("browser")` in your own script does the same thing.

For EC2/TURN deployment notes, see
`uv run python examples/webrtc_server.py`. To inspect the session afterwards,
open the journal in the debugger UI (`uv sync --extra debugger --group dev`,
then `serve_session(session)` — see [observability](observability.md)); the
playground page links there directly.

## Wire protocol

Both browser transports speak the same JSON event vocabulary; the
implementation lives in `src/easycat/transports/_browser_events.py` and is
guarded by `uv run pytest tests/transports/test_webrtc_auth_browser_playground.py`.

The maintained WebSocket and WebTransport clients request browser-native echo
cancellation through `getUserMedia`. Server-side AEC is off by default for
those transports because socket/datagram write time is not the browser's
playout clock and cannot provide a continuous, silence-filled far-end
reference. You can still opt in with `enable_echo_cancellation=True` for a
custom endpoint, but that best-effort path records
`aec_reference_degraded` in the session journal. WebRTC can pace its outbound
reference and retains its transport-aware AEC behavior.

### WebSocket transport

Inbound (client → server):

- **Binary frames** — raw PCM16 audio chunks.
- **Text frames** — JSON control messages:
  - `{"type": "start"}` — client signals session start.
  - `{"type": "stop"}` — client signals session end.
  - `{"type": "config", "sample_rate": 16000}` — negotiate the inbound
    audio format.

Each inbound WebSocket message is capped at 64 KiB. Decoded audio is then
buffered under independent frame-count and byte-count ceilings (200 chunks and
4 MiB by default); a frame that would exceed either queue limit is dropped and
reported as `TransportDegraded("inbound_queue_full")`.

Outbound (server → client):

- **Binary frames** — raw PCM16 audio chunks (bot speech).
- **Text frames** — JSON control messages:
  - `{"type": "ready"}` — sent once when the connection is accepted.
  - `{"type": "audio_format", "sample_rate": 24000}` — sent before audio
    whenever the outbound sample rate changes.
  - `{"type": "clear"}` — stop and discard bot audio already scheduled by
    the client (sent on barge-in and explicit playback cancellation).
  - Session event messages (below).

### WebRTC transport

Audio flows over the Opus peer connection. Signaling is HTTP
(`POST /offer`, `GET /config`, `POST /stats`, `GET /health`); when
`WebRTCTransportConfig.auth_token` is set, `/config`, `/offer`, and `/stats`
require the token as `Authorization: Bearer <token>`. A `?token=` query
parameter is accepted only when `allow_query_token=True` is configured directly
on that transport; it is disabled by default because URLs leak more readily
through logs and browser history.
Session event messages arrive on a client-created data channel named
`events`.

### Session event messages

One JSON object per message (`schema_version` 1):

| Message | Fields | Meaning |
| --- | --- | --- |
| `stt_partial` | `text`, `turn_id` | Partial user transcript (in-progress). |
| `stt_final` | `text`, `turn_id` | Final user transcript for the turn. |
| `agent_delta` | `text`, `turn_id` | Streaming bot reply text. |
| `agent_final` | `text`, `turn_id` | Complete bot reply text. |
| `turn_started` | `turn_id` | A new user turn began (VAD triggered). |
| `interruption` | `turn_id` | User barged in while the bot was speaking. |
| `turn_latency` | `turn_id`, `ms` | Final user transcript → first bot audio. |

`turn_id` may be `null` for events outside a tracked turn (for example a
greeting). Event delivery is best-effort observability through a bounded
32-message writer queue: the audio/event pipeline never awaits transport I/O,
and a full queue, failed send, or send taking longer than 250 ms drops that
browser event.
