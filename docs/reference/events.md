# Events

A [session](session.md) tells you what happens while it runs:

```python
from easycat.events import AgentFinal, Interruption, STTFinal

session.on(STTFinal, lambda event: print("caller:", event.text))
session.on((AgentFinal, Interruption), log_it)  # several types, and log_it may be async
```

Every event has a `timestamp`, and `session_id` and `turn_id` when it belongs to one. All of them are in
`easycat.events`, and none at the top level of `easycat`.

**Order.** One event is handled completely before the next. Handlers for its exact type run first, in the order in which
you added them, and handlers for a parent type run after those. A handler for `Event` gets everything.

**Keep handlers short.** They run on the loop that moves the audio. For slow work, start a task with
`asyncio.create_task(...)`. A handler that raises is logged, and the others still run. Both can be changed in
[`DebugConfig`](voice-app.md#debugconfig).

`session.on` returns a subscription. Call its `unsubscribe()` when you have heard enough.

To find out afterwards what happened, read the [recording](../observability.md) instead.

## Event Catalog

### The conversation

- `TurnStarted` — the caller began to speak, or pressed the button of push-to-talk.
- `STTPartial` — a guess at what they are saying, which can still change, in `text`.
- `STTFinal` — a finished piece of what they said, in `text`. One turn can have several, and EasyCat joins them.
- `TurnEnded` — the caller has finished. This is what sends the turn to the agent.
- `AgentRequestStarted` — the turn is confirmed and the agent's answer counts. With `preemptive_generation`, the
  agent may have started earlier.
- `AgentDelta` — a piece of the answer. Add its `text` to the rest. If `part_index` is set and `replacement` is true, it
  replaces that part instead.
- `AgentFinal` — the whole answer, and `structured_output` if the agent has a typed output.
- `BotStartedSpeaking` — the bot's voice starts.
- `BotStoppedSpeaking` — the caller should have heard the whole answer. This is when the sound has played, not when it
  was made. It does not come after an interruption.
- `Interruption` — the caller spoke while the bot was speaking, and the rest of the answer is thrown away.

### Tools

- `ToolCallStarted` — the agent called a tool, with `tool_name` and `call_id`.
- `ToolCallDelta` — a piece of the arguments or the output of that call.
- `ToolCallResult` — the tool returned `result`.
- `SessionActionRequested` — a tool asked for an action, such as ending the call.
- `SessionActionStarted` — something that can do it has begun.
- `SessionActionCompleted` — it worked, with a `SessionActionResult`.
- `SessionActionFailed` — it failed, or nothing could do it.

### Sound

- `AudioIn` — a chunk from the caller, before noise reduction and echo cancellation.
- `AudioOut` — a chunk that the caller will really hear, because it can no longer be thrown away.
- `TTSAudio` — a chunk that the voice provider made. An interruption can still throw it away.
- `TTSMarkers` — when each word or character is spoken, from the providers that say so.
- `VADStartSpeaking` — the voice detector heard speech begin.
- `VADStopSpeaking` — it heard speech end. The turn may still go on.
- `TransportAudioDelivered` — a transport has passed a chunk on. EasyCat uses it to send `AudioOut`, which is the one
  that you want.
- `PlaybackMarkAck` — a phone provider returned a mark that EasyCat put between the chunks. The sound before it was
  played or thrown away. `retired=True` means that EasyCat gave up on the mark itself.
- `SupervisorListenerAttached` — somebody began to listen to the call through `SessionAudioBroadcaster`.
- `SupervisorListenerDetached` — they stopped, with the number of `dropped_frames`.

### Trouble

- `Error` — something failed. It has the `exception`, the `stage` (`stt`, `agent`, `tts` or `pipeline`), the `provider`,
  and a `code` for `easycat explain`.
- `TransportDegraded` — a connection lost sound or broke, with a `reason`. `fatal=True` means that it cannot go on.
- `ReconnectAttempt` — a provider's connection was lost, and this is attempt number `attempt` to get it back.
- `ReconnectSuccess` — it is back.
- `ReconnectFailure` — it did not come back, with the `error`.

### Phone calls

[Phone calls](telephony.md) says how to use these.

- `CallAnswered` — somebody or something picked up. `direction` is `"inbound"`, `"outbound"`, or `None` if nobody knows.
  The greeting starts here.
- `CallEnded` — the call is over, with `duration_s` and `disposition` when they are known.
- `DTMF` — the caller pressed a key. The echo of keys that the bot itself plays is left out.
- `DTMFAggregated` — several keys together, in `sequence`.
- `CallInitiated` — the bot placed a call.
- `CallRinging` — it rings.
- `CallFailed` — busy, no answer, refused or an error, in `reason`.
- `CallStateChanged` — an outbound call went from `old` to `new`. `OutboundCallState.VOICEMAIL`, from
  `easycat.telephony.call_state`, is one of them.
- `VoicemailDetected` — one clue to who picked up: `result` is `"human"`, `"machine"` or `"unknown"`. Act on
  `CallStateChanged`, which weighs all clues.
- `CallScreening` — a call screener asks who is calling.
- `ScreeningResponse` — what the bot tells the screener.
- `ScreeningTimedOut` — the screener did not let the call through.
- `IVRAction` — what `IVRNavigator` decided to do in a phone menu.

## For providers

`STTEvent` and `TTSEvent` are what a speech provider yields. A session turns them into the events above, so an app does
not see them. The [extending guides](../extending/README.md) explain them.
