# Changelog

All notable changes to EasyCat are recorded here. The project uses
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) structure; the
versioning contract that begins at 1.0.0 is documented in
[docs/public-api.md](docs/public-api.md#deprecation-removal-policy).

## Unreleased

### Added

- `Session.run()` runs one conversation from start to stop in your own event
  loop, and `SessionManager.run(session)` does the same for one of many.
  `Session.wait_ended()` returns when the caller leaves, when the bot ends the
  call, or when `stop()` has finished. It replaces `wait_closed()`, which did
  not notice a caller hanging up.
- Release-readiness checks, including installed version metadata and strict
  release-tag validation.
- In-band DTMF output. `Session.play_dtmf_tones(digits, ...)` renders ITU-T
  Q.23 key tones (`easycat.telephony.DTMFToneConfig`, `render_dtmf_pcm16`,
  `render_dtmf_mulaw`) and plays them on the live media stream after any queued
  bot speech, returning a `DTMFTonePlayback` handle whose `wait()` reports
  `played`, `timeout`, `disconnected` or `estimated`. The session keeps
  running. The journal records `dtmf_tones_sent` / `dtmf_tones_completed`
  without the digits, and tone audio is masked under `"pii"` redaction.
  An optional `should_continue` predicate calls the burst off before its
  first frame (raising `DTMFPlaybackCancelled`, a `RuntimeError`), so an IVR
  navigator that hands off to a human mid-fence never presses the key.
- The optional `ProtectedPlayback` transport capability
  (`easycat.runtime.capabilities.protected_playback`). Twilio Media Streams
  implement it: a playout fence mark before the tones, a barge-in `clear`
  deferred until the tones are acknowledged (at most the tone length plus
  5 s), no guard armed on a stream that replaced the fenced one, and inbound
  `dtmf` events suppressed during the tones and a short tail as echo of the
  bot's own key presses (`TwilioTransportConfig.suppress_inbound_dtmf_during_tones`,
  `dtmf_echo_suppress_tail_ms`). A real caller key press in that window is
  dropped too; disable suppression to receive every inbound key.
  A transport may also expose an optional `protected_playback_stream_id()`
  hook (Twilio returns its `streamSid`); a burst queued behind earlier audio
  is then called off before any fence or tone if the stream was replaced.
- `PlaybackMarkAck.retired`, `True` when a transport retired a pending mark
  locally instead of receiving a far-end response (Telnyx after a `clear`,
  stop or close). An in-band DTMF burst whose completion mark was retired
  reports `"disconnected"`, not `"played"`.
- Opt-in in-band delivery for Twilio `SendDTMFAction`:
  `TwilioSessionActionConfig(dtmf_mode="in_band")` (or `"auto"`, or the
  `TWILIO_DTMF_MODE` env var for `TwilioAppSettings`) plays the digits on the
  media stream and leaves the session running, with `delivery: "in_band"` and
  the playback outcome in the result metadata. The default stays `"rest"`.
  `"auto"` falls back to REST only when no tone can have been sent: the
  session has no callable `play_dtmf_tones`, or the sequence exceeds the tone
  config's `max_total_ms`. That fallback ends the stream like `"rest"`. An
  error raised by `play_dtmf_tones` itself (for example a session whose audio
  output is not running) fails the action without a REST retry.
  `TWILIO_DTMF_MODE=in_band` needs no REST credentials.
- `InBandDTMFDelivery` and the `IVRDTMFSender` protocol for IVR navigation,
  plus the keyword-only `OutboundCallConfig.ivr_dtmf_mode` (`"auto"`,
  `"in_band"`, `"rest"`) and `ivr_dtmf_tones`. `InBandDTMFDelivery` does not
  retry a failed key press, since part of the sequence may already have
  played. A configured `InBandDTMFDelivery` (or subclass) is a template: each
  session gets its own unbound shallow copy, which keeps the subclass's
  overrides. A sender method that returns a non-awaitable raises a
  `TypeError` naming the async contract.
- A billable live loopback test,
  `tests/telephony/test_twilio_inband_dtmf_live.py`, that checks a Twilio
  `<Gather>` hears EasyCat's in-band tones and that the stream survives them.
  In-band DTMF has not yet been verified on live carrier routes; run this test
  before relying on it, with a dedicated non-production destination number
  that uses webhook voice routing, since the test repoints its voice URL.

### Changed

- Both teaching ladders are rewritten: [`docs/teaching/`](docs/teaching/) builds a
  voice agent by hand, and [`docs/using-easycat/`](docs/using-easycat/) builds one with
  EasyCat. Each chapter now starts from something you can hear, explains it, and says how
  EasyCat handles it. Both open with
  [How a voice agent works](docs/teaching/how-voice-agents-work.md), and
  `docs/teaching/one_turn.py` shows one real turn, and one interruption, without a key or
  a microphone. Several probe scripts were merged, moved or removed, so links to
  individual files in the old chapters may break.
- `BotStoppedSpeaking` now fires when the listener should have heard the whole
  reply, as documented. It used to fire when synthesis finished, which with a
  fast TTS service could be seconds earlier. Until then `session.turn_state`
  stays `bot_speaking`, a spoken `prompt_agent()` returns only once it has been
  heard (an interruption until then raises `CancelledError`, as it did during
  synthesis), and a new one replaces the reply in progress instead of
  queueing behind it. A custom transport can report its exact remaining playout
  with `pending_playout_ms()`; `WebRTCTransport` now does. Where the STT ends the
  turns and there is no VAD to notice an interruption, the event does not wait
  for playback that is only estimated, so that the caller's next words start a
  turn.
- `await session.stop()` lets the reply in progress finish, for up to 10
  seconds, as documented. It used to cancel the reply and drop its queued audio.
  The same bound now holds for a running `prompt_agent()`, whose speech was cut
  off too. Playback is not waited for once the caller has hung up. `VoiceServer`
  keeps `/ws` connections open while it drains, so those callers hear the end of
  the reply as well.
  `stop(force=True)`, which `async with session:` uses, still cuts it off.
- A caller who talks over the configured `greeting` interrupts it. The greeting
  keeps playing while outbound answering-machine detection is still deciding.
- Python 3.15 is supported and tested: PR CI runs the quick slice on 3.11 and
  3.15, and the nightly full-local matrix covers 3.11 through 3.15. The
  onnxruntime-backed extras (`quickstart`, `silero-vad`, `smart-turn`,
  `ten-vad`, `funasr-vad`, `all`) still need Python 3.14 or older until
  onnxruntime ships 3.15 wheels, so the Docker image stays on Python 3.14.
- The uv toolchain moves to 0.13: CI pins uv 0.13.15, contributors may use uv
  0.12.x or 0.13.x (`[tool.uv] required-version = ">=0.12.0,<0.14.0"`), and
  the build backend requires `uv_build>=0.13.15,<0.14.0`.
- The core `websockets` dependency now accepts 17.x (`websockets>=14.0,<18`).
- Locked dependencies, the docs toolchain (`mkdocs-material` 9.8.2,
  `pymdown-extensions` 12.3), pre-commit hooks (codespell 2.4.3, actionlint
  1.7.12, zizmor 1.33.1), `astral-sh/setup-uv` (10.4.2), the pinned `just`
  CI tool, and the Docker base-image digests are upgraded.
- Internal modules are reorganized around shared implementations. Every import
  documented in [docs/public-api.md](docs/public-api.md) is unchanged. Code
  that imported private names from deep modules may need new paths:
  `easycat.config.easy` (validators, provider lookup, and telephony settings
  moved to siblings; `OutboundCallConfig`, `TelephonyConfig`, and
  `VoicemailDetectionConfig` still import from `easycat.config`),
  `easycat.smart_turn` (now a package), `easycat.runtime.journal_sql` (each
  backend has its own module; import them from `easycat.runtime`),
  `easycat.stages.base` (artifact and capture-consent helpers moved),
  `easycat.server.transports`, `easycat.debugger.server`, and
  `easycat.cli.diagnose.doctor`.
- The LangChain and LangGraph bridges both treat dict messages whose type is
  `ai` or `human` as assistant and user messages.
- When a Telnyx voice server is cancelled while shutting down, it reports the
  cancellation rather than an earlier listener error, as the Twilio server
  already did.

### Fixed

- Bundle diagnostics report interruptions and long replies correctly. The
  barge-in cutoff (`user_speech_start_to_bot_stopped_ms`) was blank for real
  barge-ins, `slow_turn` flagged turns whose reply was merely long, `dead_air`
  could only fire on `debug="full"` recordings, `empty_stt_final` claimed the
  agent had run, and records written outside any turn counted as a turn (a slow
  one, after ten seconds). [docs/latency.md](docs/latency.md) now says where the
  end-of-turn wait shows up.
- Long replies are no longer cut short on microphone and WebRTC sessions. A TTS
  service that ran more than about 10 seconds ahead of playback (2 seconds on
  WebRTC with 20 ms chunks) overran the transport's queue, and the rest of the
  reply was dropped. Audio is now sent about 5 seconds ahead and waits in the
  session's own queue, which holds two minutes of 20 ms chunks.
  `easycat.recipes.speak()` had the same fault.
- Barge-in works for the whole reply. When synthesis had finished but the phone
  provider or browser was still playing the reply, caller speech started a new
  turn without clearing that audio, so the bot kept talking over the caller and
  the agent remembered the whole reply as heard.
- Ending or transferring a call, or sending DTMF through the phone provider's
  API, now waits until the caller has heard the reply, so the hang-up no longer
  cuts off the goodbye.
- A barge-in while a sentence is still being synthesized counts the part the
  caller heard. The agent used to be told that none of that sentence was heard.
- An interrupted agent remembers its own words. With an output processor that
  respells names or digits for the voice, it used to remember the respelled text
  ("shi-vawn" for "Siobhan"). `session.cancel_turn()` now shortens the agent's
  memory to what was heard at any point of the reply, not only while it is still
  being synthesized.
- `EasyConfig(mcp_servers=[...])` works with OpenAI Agents SDK agents. The URIs
  reached the SDK as plain strings, so every turn failed with an
  `AttributeError`. EasyCat now opens each server once per session and closes
  it when the session stops. A server that cannot connect fails the turn with
  a `BridgeConfigurationError` that names it.
- MCP servers set on an OpenAI Agents SDK `Agent`, or passed to
  `OpenAIAgentsBridge` or `PydanticAIBridge`, are no longer dropped when the
  session has no `mcp_servers`. The session's servers are added to them.
- Raising `TimeoutConfig.agent_timeout` above 30 seconds takes effect.
  `AgentRunnerConfig.timeout` follows it unless you set one. `TextSessionConfig`
  now accepts `timeouts`, of which a text session uses `agent_timeout`.
- `session.stop()` releases what an agent replaced through `session.agent = ...`
  still holds open.
- `TwilioSessionActionExecutor` now requests session stop after a
  `SendDTMFAction`. Twilio plays outbound DTMF by replacing the call's TwiML,
  which ends the session's `<Connect><Stream>` media stream and then the call,
  so the result no longer claims the session can keep talking. The result
  metadata carries `media_stream_replaced: true`. Telnyx DTMF is unchanged.
  This REST path stays the default; set `dtmf_mode="in_band"` (or `"auto"`,
  when the session can play the tones) to keep the session running instead.
- Twilio IVR navigation no longer ends the media stream on the first key
  press, so multi-level menus work. With the default
  `OutboundCallConfig.ivr_dtmf_mode="auto"`, a stock Twilio `DTMFDelivery` is
  replaced by a per-session `InBandDTMFDelivery` that plays the tones and the
  speak fallback on the live stream instead of replacing the call's TwiML. Set
  `ivr_dtmf_mode="rest"` to keep the old behaviour. A custom sender,
  including a `DTMFDelivery` subclass, is used as given, and Telnyx is
  unchanged.
- `EasyConfig(mcp_servers=...)` raises `EasyConfigError` for a bare string,
  a non-iterable, or a non-string item, instead of a raw `AttributeError` or a
  misleading per-character URI error.
- `with_agent_timeout` and `with_tts_timeout` close the wrapped coroutine or
  stream when they reject an invalid `timeout`, instead of leaking it.
- `LiveKitAEC` drops a buffered sub-frame remainder when a stream's channel
  count or sample width changes, instead of swapping stereo channels for the
  rest of the stream.
- `easycat journal grep --regex` and the debugger's `/api/records?regex=1`
  now reject patterns that chain variable-width repeats with nothing mandatory
  between them (such as `a+a+a+!`), which could backtrack for minutes. Repeats
  separated by a required token, such as `\d+\.\d+`, are still accepted.
- `VoiceServerConfig` rejects non-integer and out-of-range ports, and port
  65535 while the raw WebSocket listener (which binds `port + 1`) is enabled,
  instead of failing at startup with an `OverflowError`.
- The debugger's waveform PNG route reduces mono PCM peaks at C speed instead
  of a per-sample Python loop that could block the debugger for seconds.
- Plain-mode agent streaming no longer re-runs the sentence segmenter over the
  whole pending text on every delta when no sentence boundary is possible.
- `SendDTMFAction` and `TransferPlan.post_dial_digits` now reject characters
  outside the DTMF alphabet instead of silently playing pauses on Twilio.
- Interruption estimation caps each SSML `<break>` at 10 s, so one huge `time`
  value can no longer allocate an unbounded pause timeline.
- `OpenAISTTConfig` and `ElevenLabsSTTConfig` reject NaN, infinite and
  non-positive timeouts, and ElevenLabs STT rejects unsupported
  `realtime_sample_rate` values when the config is built.
- `OpenAITTSConfig.speed` must be in [0.25, 4.0] and ElevenLabs TTS
  `stability`/`similarity_boost` in [0.0, 1.0]; bad values now fail when the
  config is built instead of on the first synthesis.
- `BoundedAudioQueue` rejects NaN, infinite, negative and non-numeric
  `block_timeout` values at construction, so a `BLOCK` queue can no longer
  wait forever or fail on its first full `put()`.
- Telnyx start frames negotiating L16 at a sample rate other than 8000, 16000,
  24000 or 48000 Hz are now rejected with close code 4003 instead of breaking
  or amplifying inbound audio later.
- `LocalTransport` packs outbound audio across chunk boundaries, so TTS chunks
  that are not a whole number of speaker frames no longer play with a burst of
  silence after each one.
- `ReadonlySqliteJournal` closes its SQLite connection after every query instead
  of leaving it to garbage collection, which warned on Python 3.13+.
- `run_text_turn` and `run_text_turns` find each turn's journal records by
  sequence number, so results stay correct after the in-memory journal wraps.
- `run_retention`, `SqliteJournal` and `create_journal` reject unknown retention
  modes, debug levels, backends and negative limits with `ValueError`, so a
  typo such as `mode="Archive"` no longer deletes journals instead of
  archiving them.
- Redaction removes the password of `scheme://user:password@host` URLs for
  every scheme (`sftp`, `s3`, `abs`, `postgres`, `redis`, ...) and with an empty
  user (`redis://:password@host`), and recognises bare `sk_` provider keys
  (ElevenLabs `sk_...`, Cartesia `sk_car_...`).
- `strip_markdown` drops GFM task-list checkboxes and setext `===` heading
  underlines, strips headings inside blockquotes, keeps the section number of
  `## 1. Setup`, and speaks `!==` in a code span as "not equals equals".
- Streaming TTS no longer stalls on a literal `__` / `**` (`test__one.py`,
  `2 ** 3`), and no longer splits a payload at a `host:port` colon, inside an
  email or hostname when a delta ends at its dot, or at a URL's query `?`.
  A delta ending exactly at such a separator waits for one more delta.
- Telephony: `classify_ivr_prompt` anchors "press"/"dial" at a word start and
  recognises spelled keys ("Press one for sales."); `classify_greeting` and the
  coherence checks handle typographic apostrophes and punctuated words;
  `RetryStrategy.get_delay` caps integer backoff at `max_delay_s`;
  `NumberHealthMonitor` evicts the least recently active number;
  `DTMFAggregator` no longer cancels an aggregate it is delivering; Telnyx
  premium AMD `fax_detected` maps to `"machine"`; foreign `+` numbers with 10
  digits get no US timezone; and with `phonenumbers` installed a bare 10-digit
  dial matches its E.164 DNC entry (stored 10-digit entries keep matching).
- `TelnyxCallControlClient`, `OpenAISTTConfig` stream-response caps, and
  `Session.play_dtmf_tones(fence_timeout_s=...)` reject non-finite, zero or
  oversized values with `ValueError`.
- Bearer auth accepts more than one space after `Bearer`; `require_env` treats
  whitespace-only values as missing; env-var name validators reject a trailing
  newline; `require_module("pkg.sub")` keeps the install hint when `pkg` is
  missing; `EASYCAT_DEBUGGER_DISABLE=0`/`false` no longer disables the
  debugger auto-launch.
- Audio: the linear streaming downsampler no longer fades in from zero or drops
  its last samples at `finish()`. TTS: default phone pauses cover `+`
  international numbers with 5+ digit groups, and chained SSML
  `PauseProcessor` / `PhoneticReplacementProcessor` keep earlier markup.
- The caller can interrupt the bot when the STT provider ends the turns itself
  (Deepgram Flux, Cartesia ink-2, ElevenLabs realtime). EasyCat built no VAD for
  these providers, so nothing noticed the caller speaking and the bot talked over
  them. It now runs the configured VAD to detect barge-in only; the provider
  still ends every turn. Without a VAD backend the session logs a warning and
  runs as before, and `easycat plan` reports the missing extra as a warning.

## 0.1.0 - Unreleased

### Added

- Initial pre-release implementation of the EasyCat voice-agent framework.
