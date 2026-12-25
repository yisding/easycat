# Why was that turn slow?

People notice when an answer takes longer than about a second. Most of that time is spent waiting on purpose, or in your
agent, and EasyCat can tell you which.

## See where the time went

Record a conversation with [`record_to=` or `debug="full"`](observability.md#recordings), and then:

```bash
uv run easycat show PATH       # one row per turn
uv run easycat latency PATH    # all turns together: the middle one and the slowest
```

`easycat debug PATH` draws the same numbers. An answer goes through these steps:

```text
silence noticed ──► transcript ──► agent starts ──► first words ──► first sound
    (VAD)             (STT)                           (agent)          (TTS)
```

The columns are the times between them, in milliseconds. `--json` has longer names for the same times. A step that did
not happen is `-`, or `null`.

| Column | With `--json` | From | To |
|---|---|---|---|
| `vad->stt` | `vad_endpoint_to_stt_final_ms` | The user has stopped speaking. | The transcript is there. |
| `stt->req` | `stt_final_to_agent_request_ms` | the transcript | The agent starts. This is mostly the rest of the wait for the user to go on. |
| `req->token` | `agent_request_to_first_token_ms` | the start of the agent | its first words |
| `token->tts` | `agent_first_token_to_tts_first_byte_ms` | the first words | the first sound |
| `vad->tts` | `vad_endpoint_to_tts_first_byte_ms` | The user has stopped speaking. | the first sound: the whole wait. The caller waits a little longer, because the VAD needs a moment to notice silence, and the sound has to travel. |
| `barge-in` | `user_speech_start_to_bot_stopped_ms` | The user interrupts. | The bot is silent. |

`easycat show` starts with `whole turn`, from the first record of the turn to the last, and that includes the time the
bot speaks.

If your STT provider decides when the user has finished, as Deepgram Flux does, its wait is part of the first number. The
settings for silence below then do nothing.

## Find the cause

| The big number is | Then |
|---|---|
| `stt->req`, about 200 to 500 | EasyCat is waiting in case the user goes on. Use `smart_turn=True` where it is off, which is everywhere but `"local"`. It lets a model judge the voice, and ends the turn at once when it is sure. Or set a shorter `end_of_turn_silence_ms`. |
| `vad->stt` | The STT provider is slow, or returns its text only after that same wait. Compare it with another provider. |
| `req->token` | The model or your tools are slow. Take a faster model, shorten the prompt, stream the answer, and call slow tools while the bot says something. |
| `token->tts` | The TTS provider is slow, or the first sentence is long. |
| Every one, now and then | Something blocks the event loop, such as a slow function without `await`. [Chapter 9](using-easycat/09-multi-caller/README.md) has an example. The records `pipeline_heartbeat` say how late the loop was, in `loop_lag_ms`. |

Aim for less than a second from silence to sound. EasyCat reports slow turns and does not act on them. To fail a build, use `assert_latency` from [`easycat.testing`](testing-and-evals.md).

## The settings that cost time

`turn_taking=`, `vad=`, `smart_turn=` and `agent_runner=` of [`VoiceApp`](reference/voice-app.md#settings) take these
objects. `easycat.transports.LocalTransportConfig` goes to `app.run()`.

| Setting | Default | What it does |
| --- | --- | --- |
| `TurnTakingConfig.end_of_turn_silence_ms` | `500` | How long a pause may be before it ends the turn. Usually the biggest wait of all. Below about 400, the bot interrupts people who are thinking. With Smart Turn, this is the wait only when the model says that the user is not done. |
| `TurnTakingConfig.punctuated_end_of_turn_silence_ms` | `200` | The same when the transcript ends a sentence, as with `.`, `?` or `!`. Three dots do not count. `None` turns it off. |
| `TurnTakingConfig.stt_segment_silence_ms` | `0` | An extra wait before the STT provider is asked for the final text. Raise it only if your provider cuts sentences apart. |
| `TurnTakingConfig.pre_roll_ms` | `450` | Costs no time. It is how much sound from before the VAD noticed speech goes to the STT, so that the first word is whole. Keep it 150 above `min_speech_duration_ms`. |
| `VADConfig.min_silence_duration_ms` | `50` | How long the VAD must hear silence before it says so. It comes before all other waits. 50 to 200 is useful. |
| `VADConfig.min_speech_duration_ms` | `250` | How long somebody must speak before the VAD believes it. A lower value lets the user interrupt faster, and lets coughs and echoes do it too. |
| `SmartTurnConfig.timeout_s` | `2.0` | When to give up on the Smart Turn model and use the pause instead. The model needs 30 to 200 ms, so this matters only on a very slow machine. |
| `AgentRunnerConfig.timeout` | `30.0` | The longest that an agent with a plain `run(text)` may take. Lower it if you prefer an apology to a long silence. |
| `LocalTransportConfig.output_preroll_frames` | `3` | How many pieces of sound the speaker collects before it starts, 60 ms at most. It prevents crackling. |

An agent with a plain `run(text)` can also start before the turn has surely ended:
`agent_runner=AgentRunnerConfig(preemptive_generation=True)`. If the user goes on, EasyCat cancels it and starts again. So
use this only if starting twice does no harm.

## When a provider is late with the transcript

EasyCat does not wait forever for the last words of a turn. After `final_transcript_timeout_s` it goes on with what it has:

| Setting | Default |
|---|---|
| `OpenAIRealtimeSTTConfig` | 0.9 s |
| `DeepgramSTTConfig` | 2 s |
| `CartesiaSTTConfig`, `ElevenLabsSTTConfig` | 5 s |

Raise it if the ends of sentences are missing, and lower it if single turns are much slower than the others.

## Benchmarks

`just perf` runs three on your machine, without keys:

- [`bench_endpoint_latency.py`](../perf/bench_endpoint_latency.py): how much sooner a turn ends when the transcript ends
  with a full stop.
- [`bench_journal.py`](../perf/bench_journal.py): how long it takes to record one thing.
- [`bench_smart_turn.py`](../perf/bench_smart_turn.py): how long the Smart Turn model takes.

The fourth compares EasyCat with LiveKit Agents and Pipecat, with the same stand-ins for the model and the TTS. It shows
what each framework adds, and says nothing about real providers. It installs the other two in environments of their own:

```bash
uv run python perf/bench_framework_latency.py
```
