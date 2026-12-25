# Events Reference

This page lists every public EasyCat event type with its when-emitted
semantics. The catalog below is kept honest by
`tests/docs/test_reference_sync.py::test_events_reference_tracks_public_event_types`,
which compares it against the event classes in `easycat.events`.

Run `uv run easycat explain events` for a terminal summary of this page.

The `EventBus` drives application behavior — it is NOT an observability sink.
For durable, replayable records use `session.journal` or
`export_debug_bundle()`; see [observability](../observability.md) for the
four-layer model.

## Two Event Layers

EasyCat has two event layers, and only one of them is meant for your code:

- **EasyCat-level events** (this catalog) are emitted on the session
  `EventBus`. Subscribe with `session.on(STTFinal, handler)`. Every event carries optional `session_id` /
  `turn_id` correlation fields (injected by `Session`) and a monotonic
  `timestamp`.
- **Provider-scoped events** (`STTEvent`, `TTSEvent`) are produced by STT/TTS
  provider async iterators and are internal to provider implementations.
  `Session` maps them to EasyCat-level events: an `STTEvent` with type
  `FINAL` becomes `STTFinal`, a `TTSEvent` with type `AUDIO` becomes
  `TTSAudio`, and so on. Application code should not consume provider-scoped
  events directly.

Handlers may be sync or async; `EventBus.emit()` dispatches inline in
subscription order and also invokes handlers registered for parent classes,
so subscribing to `Event` receives everything. Pass a tuple of event types to
give several of them one handler.

`Session.on(EventType, handler)` links the event class to the handler parameter for type checkers. For example, an `STTFinal` subscription
infers `event` as `STTFinal` in a lambda and rejects a callback annotated for an
unrelated event type. Keep the returned subscription and call its idempotent
`unsubscribe()` method when the listener's owner shuts down.

## Event Catalog

### Audio

- `AudioIn` — raw audio chunk received from the transport, before noise
  reduction and echo cancellation.
- `AudioOut` — an outbound audio chunk passed EasyCat's last retractable
  transport buffer; what the listener will actually hear. Buffered
  transports may defer emission until the chunk crossed their own clearable
  queue.
- `TransportAudioDelivered` — a transport-level delivery acknowledgement
  emitted when a chunk crosses a clearable outbound buffer. The session uses
  it to establish ownership before publishing `AudioOut`; most applications
  should subscribe to `AudioOut`.

### Voice Activity Detection

- `VADStartSpeaking` — the VAD detected the start of user speech.
- `VADStopSpeaking` — the VAD detected the end of user speech.

### Speech-to-Text

- `STTPartial` — a partial (still-changing) transcript from the STT
  provider.
- `STTFinal` — a settled piece of transcript. One turn can contain several,
  and EasyCat joins them; `TurnEnded` is what sends the turn to the agent.
  (With an STT provider that does its own endpointing, a final also ends the
  turn.)

### Agent

- `AgentRequestStarted` — the runtime confirmed and took the turn for agent
  output. This is the confirmation/take timestamp, not always the start of
  model work: with preemptive generation, the model request may already be in
  flight.
- `AgentDelta` — a streaming text update from the agent while it generates a
  reply. Ordinary events append `text`. Indexed bridge streams set
  `part_index`; when `replacement` is true, consumers replace that complete
  part instead of appending it.
- `AgentFinal` — the agent's final complete response for the turn; carries
  `structured_output` when the agent uses a typed `output_type`.

### Text-to-Speech

- `TTSAudio` — an audio chunk produced by the TTS provider, before transport
  playback.
- `TTSMarkers` — best-effort, provider-native alignment markers from TTS
  (word- or char-level depending on the provider; recorded opaquely).

### Turn Lifecycle

- `TurnStarted` — a new user turn began (VAD triggered or push-to-talk
  opened).
- `TurnEnded` — the user turn ended; speech capture for the turn is
  complete.
- `BotStartedSpeaking` — the bot began playing TTS audio.
- `BotStoppedSpeaking` — the bot finished playing TTS audio. Fires when the
  listener should have heard the whole reply, not when synthesis finished:
  until then, speech is an interruption. In a session whose STT ends the turns
  and that has no working VAD, nothing can notice an interruption. The event
  then does not wait for playback that is only estimated: it fires once all
  audio has been sent and the buffer a transport reports is empty. Not emitted
  for a reply that was interrupted; that is `Interruption`.

### Playback And Interruptions

- `Interruption` — the user barged in while the bot was speaking; pending
  TTS for the turn is cancelled.
- `PlaybackMarkAck` — a previously queued mark (for example a Twilio Media
  Stream mark) was acknowledged by the far end or retired locally by the
  transport. It does not by itself prove the audio before the mark was
  heard: Twilio also returns pending marks when a `clear` discards buffered
  audio, for example a barge-in while a DTMF fence is pending. It also fires
  for the marks EasyCat sends around in-band DTMF tones
  (`easycat_dtmf_fence_N` before a burst, `easycat_dtmf_N` after it), which
  belong to no turn. A transport that retires a pending mark locally with no
  far-end response (Telnyx after a `clear`, a stream stop, or a close) emits
  it with `retired=True`. EasyCat reports an in-band DTMF burst whose
  completion mark was retired as `"disconnected"`, not `"played"`.

### Agent Tools

- `ToolCallStarted` — an agent tool invocation began; carries its tool name
  and call id.
- `ToolCallDelta` — a streaming argument/output delta arrived for an
  in-progress tool call.
- `ToolCallResult` — the tool invocation completed and produced its recorded
  result.

### Provider Reconnection

- `ReconnectAttempt` — a reconnecting provider is starting the numbered
  retry attempt.
- `ReconnectSuccess` — the provider re-established its connection.
- `ReconnectFailure` — the reconnect sequence exhausted or failed; carries
  the provider's error text.

### Transport Diagnostics

- `TransportDegraded` — a transport dropped data or tore down abnormally;
  carries a transport-owned reason code, bounded detail, and a `fatal` flag.

### Telephony Lifecycle

- `DTMF` — one DTMF digit was detected. On Twilio, inbound `dtmf` messages
  that arrive while EasyCat's own in-band tones play, and for
  `TwilioTransportConfig.dtmf_echo_suppress_tail_ms` (500 ms) afterwards, are
  dropped as echo unless `suppress_inbound_dtmf_during_tones=False`.
- `DTMFAggregated` — the DTMF aggregator completed a multi-digit sequence.
- `VoicemailDetected` — voicemail/answering-machine detection resolved to
  `human`, `machine`, or `unknown`. `greeting_ended=True` means that the phone
  provider heard the machine's greeting to its end.
- `CallInitiated` — EasyCat placed an outbound call; carries the call id and
  destination/source numbers.
- `CallRinging` — the outbound call entered the remote-ringing state.
- `CallAnswered` — a call was answered (by a human, machine, or screener);
  on a phone, the bot speaks its greeting now. `direction` says which side placed it: the
  media transports emit this event too, so consumers that only apply to
  calls this session placed — the outbound call-state machine and its
  classification gate — check for `direction="inbound"` and skip. The Twilio
  and Telnyx transports mark it with the direction they parsed from the
  `start` frame, so an outbound leg on a media stream is `"outbound"`. It
  defaults to `None` ("unspecified"), which those consumers treat as outbound.
- `CallScreening` — a platform or carrier call screener was detected.
- `ScreeningResponse` — the screening detector requested the configured
  static or agent-generated response.
- `ScreeningTimedOut` — screening exhausted its maximum turns without
  resolving.
- `IVRAction` — the IVR navigator chose a DTMF, speak, wait, hangup, hold, or
  human-detected action.
- `CallStateChanged` — the outbound call controller moved between two call
  states.
- `CallEnded` — the call terminated, with duration and disposition when
  known. `direction` carries the same parsed marker as `CallAnswered` so a
  never-used outbound call-state machine does not adopt an unrelated inbound
  call's hangup; it defaults to `None` ("unspecified"), treated as outbound.
- `CallFailed` — the call failed (busy, no answer, rejected, or error).

### Supervisor Audio Taps

- `SupervisorListenerAttached` — a passive supervisor listener subscribed to
  session audio.
- `SupervisorListenerDetached` — a passive supervisor listener detached from
  session audio.

### Session Actions

- `SessionActionRequested` — an agent-requested session action left the
  queue and is about to be matched to an executor.
- `SessionActionStarted` — a matching session-action executor began running.
- `SessionActionCompleted` — the executor completed successfully and
  returned a `SessionActionResult`.
- `SessionActionFailed` — the action had no supporting executor or its
  executor raised.

### Errors

- `Error` — wraps an exception from a pipeline stage; carries the
  `ErrorStage` (stt/agent/tts/pipeline), the provider name when known, and a
  stable `EASYCAT_Exxx` code when available so journal records correlate
  with `easycat explain`.

## Event Groups And Provider Events

Every event in the catalog is available from both `easycat` and
`easycat.events`. Bulk-subscription groups such as `STT_EVENTS`,
`LIFECYCLE_EVENTS`, `TELEPHONY_EVENTS`, `TRANSPORT_EVENTS`, and `ALL_EVENTS`
remain in `easycat.events`, along with provider-scoped `STTEvent` and
`TTSEvent` types used by provider implementations.

## Related Pages

- [Architecture](../architecture.md) — where each event is emitted in the
  pipeline.
- [Session lifecycle](session-lifecycle.md) — how events relate to start,
  stop, and postmortem journal reads.
- [Observability](../observability.md) — the journal, bundles, and the
  debugger UI.
