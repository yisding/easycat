# Chapter 13 — Swap Providers AND Transports

<!-- BEGIN auto:navigation -->
**Progress: 14 of 16** · [← Chapter 12 — Evals + the Latency Budget](../12-evals-and-latency/) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Exercises](./EXERCISES.md) · [Chapter 14 — Bring your own agent →](../14-bring-your-own-agent/)
<!-- END auto:navigation -->

> Exchange the parts that hear, think and speak, or the line the sound travels over, and predict
> what the caller will notice. At the end, a map from everything you built to the EasyCat module
> that does it for real.

<!-- BEGIN auto:spaced-retrieval -->
<details markdown="1">
<summary>Warm-up from Chapter 11 — The Journal as Mental Model (optional, one minute)</summary>

Answer from memory, then run the check:

The transcript is ready about 200 ms after the user goes quiet, and the agent is asked about
300 ms later. What is EasyCat doing in between, and which record says so?

```bash
uv run python docs/teaching/11-journal/real_turn.py
```

</details>
<!-- END auto:spaced-retrieval -->

## Two swaps, two surprises

Your bot takes about a second to answer. The STT needs 300 ms to deliver its final text, and you
find another one that needs 30 ms. You change one line, call the bot, and it answers exactly as
slowly as before.

A week later you put the same bot on a phone number. You change one line again. Now it needs longer
to notice that people have finished, callers with a noisy line get odd transcripts, and the voice
sounds dull.

Both results are predictable. The first follows from which waits run at the same time. The second
follows from everything a transport brings along besides the sound.

## Prerequisites

- [Chapter 12](../12-evals-and-latency/), for reading latency numbers.
- `uv sync --extra quickstart --extra deepgram --extra elevenlabs --group dev`. Leave out the last
  two extras if you only want the OpenAI mix. Add `--extra browser` for the browser or
  `--extra twilio` for the phone.
- `OPENAI_API_KEY`, and for the second mix `DEEPGRAM_API_KEY` and `ELEVENLABS_API_KEY`. Check them
  with `uv run easycat doctor`, or `uv run easycat doctor --env-file .env` if they live in `.env`;
  in that case also add `--env-file .env` after `uv run` in the commands below. A script can read
  the result of `uv run easycat doctor --env-file .env --json`.
- Live runs may incur charges and send your audio and transcripts to those providers: review your
  billing and usage limits and their provider data-handling policies, and use non-sensitive test
  content.

Without keys you can still do the checkpoint, the three other probes and two of the exercises.

## Run it

Use the same prompt every time, for example "What time is it in Lisbon?", and take several turns.

```bash
uv run python docs/teaching/13-swap-providers-and-transports/main.py --provider-mix openai
uv run python docs/teaching/13-swap-providers-and-transports/main.py --provider-mix deepgram-eleven
```

Then keep the providers and change the line. Start this and open
`http://localhost:8080/webrtc_client.html`:

```bash
uv run python docs/teaching/13-swap-providers-and-transports/main.py --transport webrtc
```

`--transport twilio` works too, but a phone call also needs a public address and a webhook that
tells Twilio where to connect. [`examples/twilio_app.py`](../../../examples/twilio_app.py) has both.

This is the first script in the ladder without its own pipeline code. `create_session(config)`
builds the whole thing, and the rest of `main.py` chooses the parts. Each run saves a bundle and
prints the command that measures it.

## Which swap makes the bot faster?

Start the clock when the VAD reports that the caller went quiet. Two things now happen **at the same
time**:

- EasyCat waits, in case the caller goes on. With the default settings that is 500 ms, or 200 ms
  once the transcript ends in a full stop, question mark or exclamation mark. This is the **endpoint
  wait** from [chapter 8](../08-smart-turn/).
- The STT finishes its final text.

The agent can start when both are done. After that, everything happens in a row: the agent produces
its first words, and then the TTS produces its first sound.

```text
ms            0               300        500                   900     1050
endpoint wait |==========================|
STT final     |===============|
agent                                    |=====================|
TTS                                                            |=======| sound
```

As a sum:

```text
first audio  =  max(endpoint wait, STT final)  +  agent first token  +  TTS first byte
       1050  =  max(500, 300)                 +  400                +  150
```

With a 30 ms STT the first term is `max(500, 30)`, which is still 500. The transcript sits there
longer. Every millisecond you take off the agent or the TTS reaches the caller, because nothing else
is running beside them.

The next script runs a real EasyCat session with fake providers that take exactly as long as they
are told. It changes one of them at a time.

<!-- BEGIN auto:offline-checkpoint -->
> **Try it now, no microphone or API key needed.**
>
> **Predict:** A bot waits 500 ms to be sure the caller has finished. Its STT delivers the final
> text after 300 ms. If you buy an STT that needs only 30 ms, how much sooner does the bot
> answer?
>
> ```bash
> uv run python docs/teaching/13-swap-providers-and-transports/critical_path_probe.py
> ```
>
> **Look for:** `faster STT` starts speaking at the same time as `baseline`, while `faster agent`
> and `STT that writes punctuation` start earlier.
>
> **Then explain:** Say which two waits run side by side, and which waits always add up.
<!-- END auto:offline-checkpoint -->

Here is one run, in milliseconds. `rule` is the sum above, `first audio` is what the session did.

| Change | STT final | turn ended | first token | first audio | rule |
|---|---:|---:|---:|---:|---:|
| baseline | 304 | 503 | 905 | 1,059 | 1,050 |
| faster STT: 30 ms | 34 | 502 | 906 | 1,059 | 1,050 |
| slower STT: 900 ms | 903 | 502 | 1,305 | 1,457 | 1,450 |
| STT that writes punctuation | 303 | 304 | 705 | 858 | 850 |
| faster agent: 130 ms | 303 | 502 | 635 | 811 | 780 |

Read the third row again. An STT that needs longer than the endpoint wait does cost the caller time,
so "the STT does not matter" would be the wrong lesson. Its speed matters above 500 ms and is
invisible below.

The fourth row is the interesting one. This STT is no faster than the baseline, but it writes "What
time is it?" with a question mark. EasyCat takes that as a sign that the sentence is complete and
cuts the wait to 200 ms. The STT's 300 ms is now the longer of the two, and the caller gains 200 ms.
What an STT writes can matter more than how quickly it writes.

The sum leaves out three things:

- The TTS usually gets a whole sentence. A model that opens with forty words delays the first sound
  even if its first token is quick ([chapter 6](../06-streaming-agent/)).
- The clock starts when the VAD *reports* silence. That is almost 200 ms after the caller's last sound
  ([chapter 4](../04-vad-preroll/)), and the caller waits through it too.
- With Smart Turn on, the first wait is different. A model listens to how the sentence ends. If it
  is sure, the wait is over at once, and now a faster STT does help. If it is not, the full 500 ms
  apply, with or without a question mark.

## Swapping a provider

In `main.py` a provider is a string:

```python
if name == "openai":
    return {"stt": "openai-realtime", "tts": "openai"}
if name == "deepgram-eleven":
    return {"stt": "deepgram/nova-2", "tts": "elevenlabs"}
```

EasyCat looks up the part before the slash in a catalogue, turns the string into a config object and
builds the provider from that:

```text
"deepgram/nova-2"  ->  DeepgramSTTConfig(model="nova-2")  ->  DeepgramSTT
```

What makes the exchange possible is that every STT offers the same few methods. They are written
down as a `Protocol` in `src/easycat/providers.py`, and any class that has them will do, whether or
not it has ever heard of EasyCat:

```python
class STTProvider(Protocol):
    async def start_stream(self) -> None: ...
    async def send_audio(self, chunk: AudioChunk) -> None: ...
    async def commit_segment(self) -> bool: ...  # "that was a sentence, settle it"
    async def end_stream(self) -> None: ...
    def events(self) -> AsyncIterator[STTEvent]: ...  # partials and finals
```

The same methods do not mean the same behaviour. Three differences are worth asking about before you
choose.

**Does the STT work while the caller speaks?** A streaming STT has most of the sentence done when
the caller stops, and only the tail is left. In EasyCat `"openai-realtime"` streams. Plain
`"openai"` is a batch STT: EasyCat uploads the whole recording to it once the turn is over. Its time
runs after the endpoint wait and not beside it, so the first term of the sum becomes
`500 + STT final`. A question mark cannot shorten that wait either, because the text comes too late.

**Who decides that the caller has finished?** Usually EasyCat, with its VAD and the endpoint wait.
`"deepgram/flux"`, `"elevenlabs"` and `"cartesia"` decide it themselves: their final text ends the
turn, and the agent starts at once. The first term is then the time the provider takes to make up
its mind, and the settings from [chapter 8](../08-smart-turn/) have no effect. If such an STT cuts
your callers off, look for the remedy in the provider's own options. EasyCat keeps its VAD for one
job, noticing a caller who talks over the bot, so barge-in works with these three as well. To let
EasyCat decide, set `smart_turn=True`, or take an STT that leaves the decision to it:
`"deepgram/nova-2"`, `"openai-realtime"` or `"cartesia/ink-whisper"`.

**How does the TTS get its text?** OpenAI's TTS gets a new HTTP request for each sentence.
ElevenLabs, Cartesia and Deepgram keep one WebSocket open during the call, and each sentence goes
down it as a message. The difference is part of "TTS first byte", so measure it instead of guessing.

## Swapping a transport

The transport decides how the sound gets to you and back. Along with it come a sample rate, a codec,
a way of handling lost packets, and an answer to who removes the echo.

| | Local | WebRTC | Twilio |
|---|---|---|---|
| Where the caller is | at this computer | in a browser | on a phone |
| On the wire | nothing, just the sound card | Opus, usually over UDP | mu-law over a WebSocket (TCP) |
| Rate on the wire | 24 kHz | 48 kHz | 8 kHz |
| Rate inside the session | 24 kHz | 16 kHz | 16 kHz in, 8 kHz out |
| Who cancels the echo | EasyCat | the browser, and then EasyCat | usually the phone; EasyCat's is off |
| Smart Turn by default | on | off | off |
| On barge-in, unplayed speech waits | in this process | in this process | at Twilio, which must be told to drop it |

### A late packet and a lost packet

Speech is sent in pieces of about 20 ms. Suppose one goes missing on a crowded wifi network.

A WebSocket runs on **TCP**, which promises that everything arrives in order. To keep the promise it
[holds back everything after the gap](https://www.rfc-editor.org/rfc/rfc9114.txt) until the missing
piece has been sent again. For a file that is what you want. In a conversation the listener hears a
pause and then a rush of old audio.

WebRTC normally uses **UDP**, which promises nothing. The piece stays lost, and the receiver covers
the hole: it holds a few packets in reserve,
[invents a short piece that fits the sound before it, and plays slightly faster or slower](https://webrtc.googlesource.com/src/+/refs/heads/main/modules/audio_coding/neteq/g3doc/index.md)
to keep its reserve at the right size. One lost packet is often inaudible.

So use WebRTC when the last stretch is somebody's wifi or mobile network. Between two servers with a
good connection hardly anything gets lost, and a WebSocket is simpler; that is how Twilio passes a
call to your program. WebRTC is not a guarantee either: on networks that block UDP it can
[fall back to TCP](https://www.rfc-editor.org/rfc/rfc8835.txt).

### Less sound on the phone

A phone line carries
[8,000 samples a second with 8 bits each](https://www.rfc-editor.org/rfc/rfc3551.txt). As you saw in
[chapter 0](../00-hello-audio/), that drops everything above 4,000 Hz, where most of an "s" or an
"f" lives. EasyCat converts the audio to 16 kHz for the pipeline, but the lost part does not come
back. Expect more transcription mistakes with names, codes and spelled letters, and test on real
phone audio rather than on your headset.

### Defaults that change along with it

Echo cancellation and Smart Turn are EasyCat settings, and yet their defaults depend on the
transport. `matrix_probe.py` builds the config of every combination in `main.py`, with placeholder
keys and without connecting anywhere, and prints what EasyCat chose:

```bash
uv run python docs/teaching/13-swap-providers-and-transports/matrix_probe.py
```

```text
                        vad_used_for        smart_turn  echo_cancellation  speech_sent_at_hz
openai-local            turns and barge-in  true        true               24000
openai-webrtc           turns and barge-in  false       true               16000
openai-twilio           turns and barge-in  false       false               8000
deepgram/flux-local     barge-in only       false       true               24000
```

(Shortened. The `deepgram-eleven` rows match the `openai` ones.)

This explains the slow phone bot from the beginning. On your laptop, Smart Turn often let the agent
start early. On the phone it is off unless you ask for it with `smart_turn=True`, so every turn
waits for the timer. If a bot behaves differently after a transport swap, compare the resolved
settings first.

## One call, several sample rates

A single phone call can use three rates: 8 kHz on the wire, 16 kHz in the pipeline, 24 kHz from the
voice. Somebody has to convert, at the right places and no more often than needed. See who wants
what:

```bash
uv run python docs/teaching/13-swap-providers-and-transports/format_boundaries.py
```

For the bot's voice, the best conversion is none. If the TTS can produce the rate the line needs,
EasyCat asks for it. If it cannot, EasyCat converts once, before sending. You do not have to set
anything: `EasyConfig` looks at the transport and fills in the rates of the TTS.

```bash
uv run python docs/teaching/13-swap-providers-and-transports/tts_alignment_probe.py
```

For a call over Twilio, that gives:

| TTS | EasyCat asks for | EasyCat sends | |
|---|---:|---:|---|
| Cartesia, Deepgram | 8,000 | 8,000 | nothing to convert |
| ElevenLabs | 16,000 | 8,000 | converted once |
| OpenAI | 24,000 | 8,000 | always delivers 24,000, converted once |

The `controls` at the top of the output are two cases in which EasyCat keeps its hands off: you
turned the alignment off with `auto_align_tts_output_to_transport=False`, or you set a rate
yourself. In both, matching the line is your job.

## Measure your swap

Each run of `main.py` leaves a bundle in `runs/`. One command reads the waits from it:

```bash
uv run easycat latency PATH
```

You get a row per turn and the percentiles from [chapter 12](../12-evals-and-latency/). The columns
are the pieces of the sum, except that `vad->stt` and `stt->req` cut the first term at the moment
the final text arrives. In the baseline above they would read 304 and about 199: the STT's time,
then the rest of the endpoint wait. If `stt->req` is large, a faster STT will not help you.

The numbers stop at the first byte of speech that EasyCat holds in its hands. They do not include
delivery to the browser or the phone, so they are fair for comparing providers on one transport and
say little about which transport is faster. For that you need evidence from the other end: the
browser's `getStats()`, or a recording of a real call.

## Where to start

| You are building | Try first | Because |
|---|---|---|
| A voice feature on a web page | `openai-realtime` + `openai` on WebRTC | one key, survives bad wifi, the browser cancels echo |
| A phone line | `deepgram/nova-2` or `openai-realtime` on Twilio, with `smart_turn=True` | Smart Turn works with both; compare their error rate on phone audio |
| A kiosk or a device in a room | the same on Local | the microphone and speaker are yours, and EasyCat cancels the echo |
| Something that may not send audio out | your own STT and TTS on Local | any class with the methods above works: see [extending EasyCat](../../extending/) |

These are starting points and not rankings. The ranking comes from your own twenty turns.

## How EasyCat does it

You now hand all the work to `create_session()`. None of it is new to you: every toy from chapters 4
to 11 has a grown-up counterpart in `src/easycat/`. When you debug a real bot, this is where to
look.

| You built | In chapter | EasyCat | What the real one adds |
|---|---|---|---|
| `MiniTurnDetector` | 4 to 10 | `TurnManager` in `session/turn_manager.py` | five states, the endpoint timer, barge-in detection |
| `run_turn` | 5 to 8 | `TurnRunner` in `session/_turn_runner.py` and `SpokenReply` in `session/_spoken_reply.py` | timeouts, failures, turns that overlap |
| `finish_stt_turn` | 9, 10 | `STTCommitter` in `session/_stt_committer.py` | several finals in one turn, a final that never comes |
| `stream_sentences_to_tts` | 6, 8 | `_SentenceStreamBuffer` in `session/_streaming.py` | abbreviations, decimals, markdown, text without punctuation |
| `drain_to_speaker` | 9, 10 | `TTSScheduler` in `session/_tts_scheduler.py` | output processors, timeouts, a queue with a limit |
| `route_barge_in` | 9, 10 | `TurnManager._handle_barge_in`, then `TurnCancellation.begin_barge_in` in `session/_cancellation.py` | first checks whether a queued hang-up forbids the interruption, then stops agent, TTS and playback together |
| `TurnLedger` | 9, 10 | `session/interruption.py` | uses confirmations from the far end when there are any |
| `clean_audio_pipeline` | 10 | `AudioStage` in `session/_stages/audio.py`, `EchoReference` in `session/_echo_reference.py` | feeds the canceller what was really played |
| the journal | 11 | `SessionJournalSink` in `session/_journal_sink.py`, `journal/` | redaction, storage on disk |

Between them runs an event bus. A provider reports "final text", the turn manager reports "turn
ended", and the next part reacts without knowing who sent it. That is why you can replace one part
and leave the rest alone, and why one journal can record them all. The
[architecture page](../../architecture.md) draws the whole picture.

## Try breaking it

1. In `critical_path_probe.py`, find the STT speed at which `faster STT` stops being free. Predict
   it from the formula, then set `stt_final_ms` just above and just below.
2. Run `main.py` with `"stt": "openai"` in the `openai` mix. Say one short and one long sentence and
   compare `vad->stt` in the two turns. Which wait has moved into that column?
3. In the `deepgram-eleven` mix, change the STT to `"deepgram/flux"`. Say "I would like to book
   a table for", think for a second, and finish the sentence. Do the same with `"deepgram/nova-2"`.
   How long did each wait before it answered, and did either cut you off?

<!-- BEGIN auto:practice-handoff -->
## Practice

Work through [the exercises](./EXERCISES.md), then answer the self-check at the end
of that page without looking back here.
<!-- END auto:practice-handoff -->

## What's next

The agent was the same in every combination, because it never sees sound. It gets text and returns
text, and so far it came from the OpenAI Agents SDK. [Chapter 14](../14-bring-your-own-agent/)
replaces it with plain Python and finds out what a voice runtime needs from an agent beyond text in
and text out.
