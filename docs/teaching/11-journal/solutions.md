# Chapter 11 — Solutions

[← Back to chapter](./README.md) · [Ladder index](../)

**Do not read this until you have written down one sentence for each investigation.**

. . .

. . .

. . .

. . .

. . .

. . .

. . .

. . .

. . .

. . .

. . .

. . .

## 1. "It ignored my first question"

**Cause.** None of the caller's audio reached the recogniser in turn 1.

**Evidence.** The VAD reported 1,100 ms of speech. With 450 ms of pre-roll that is 1,550 ms of audio,
or 49,600 bytes. Turn 2 has exactly that number. Turn 1 has `pending_commit_bytes: 0`, and an empty
`stt_final` follows.

**Why it is not the caller.** Mumbled or noisy speech still arrives as bytes. The recogniser then
returns wrong words or none, and the byte count is normal. A lost first syllable looks different too:
the count is a little low and the words are nearly right ([chapter 4](../04-vad-preroll/)). Zero means
that the path between the VAD and the recogniser was broken.

**Where to look next.** `provider_versions` names the recogniser `acme-stt`, an adapter this team wrote
itself. Its `start_stream()` returned before the connection was open, and `send_audio()` quietly dropped
whatever arrived until then. By the second turn the connection was up.

**Fix.** Open the connection before returning from `start_stream()`, or keep the early audio and send it
once the connection is ready. Also make it loud: an adapter that drops audio should raise an error. Not
every provider can count its bytes. `pending_commit_bytes` is then `None`, which means unknown and not
zero.

## 2. "I thought the line had dropped"

**Cause.** The connection to the voice service broke after the first sentence. Getting it back took
three attempts.

**Evidence.** The last piece of "Good question." arrives at 4,260 ms and the next piece at 7,800 ms, a
wait of 3,540 ms. The turn's own records show nothing in there except the agent finishing its text at
4,335 ms, so the text was ready and the voice was not. With `--include-session-context` you also get

```text
 # 26    4310 ms  -                  ws_reconnect_attempt           {'provider': 'cartesia_tts', 'attempt': 1}
 # 31    5420 ms  -                  ws_reconnect_attempt           {'provider': 'cartesia_tts', 'attempt': 2}
 # 32    7480 ms  -                  ws_reconnect_attempt           {'provider': 'cartesia_tts', 'attempt': 3}
 # 33    7640 ms  -                  ws_reconnect_success           {'provider': 'cartesia_tts'}
```

The waits between attempts grow, from 1.1 to 2.1 seconds. Retrying at once would put more load on a
service that is already struggling, so each wait is about twice as long as the one before.

**What the caller heard.** The first sentence is five pieces of 200 ms, one second of sound. It started
playing at 4,100 ms and ran out at 5,100 ms. The silence lasted from 5,100 to 7,800 ms, which is 2.7
seconds. The other 840 ms of the stall were covered by sound that was already waiting.

**Fix.** The code did what it should. What is left are choices: fewer attempts or shorter waits before
giving up, a second voice provider to fall back on, or a longer first sentence, which leaves more sound
in reserve. The journal also gives you something to count. One reconnect a day is the internet. Fifty an
hour is a message to your provider.

`easycat inspect --issues` reports nothing. Its `dead_air` rule warns about a silence inside a reply
when it is longer than three seconds, and this one lasted 2.7. `easycat latency` looks healthy because
all of its columns end at the first sound.

## 3. "It keeps interrupting itself"

**Cause.** The microphone picks up the loudspeaker. EasyCat hears a voice while the bot is speaking and
does what it should do when a user interrupts.

**Evidence.**

- `vad_start_speaking` at 4,310 ms, about half a second after the first sound of the reply. It is
  followed by `turn_state_changed` from `bot_speaking` to `user_speaking` with the reason `barge_in`,
  and by `interruption`.
- The next transcript is `it is ten`. The bot had just said "It is ten past three in the afternoon." In
  the turn after that it is `yes ten past`, again the bot's own words.
- `provider_versions`, the first record, says `echo_canceller: passthrough`. That is the stand-in which
  returns the audio unchanged. The transport is `local`, so the sound came from a loudspeaker near the
  microphone.

**Why it is worse than being cut off.** The echo becomes the user's next message. The bot answers its
own words, and that answer is cut off as well.

**Fix.** Install the real echo canceller, or use headphones. When LiveKit's audio module is missing,
EasyCat uses the passthrough by default. With
`EasyConfig(echo_cancellation=EchoCancellationConfig(enabled=True, fallback_policy="error"))` it refuses
to start instead. [Chapter 10](../10-cleaning-signal/) builds the fix.

`easycat inspect --issues` finds nothing here. Each reply was stopped quickly after speech began, which
is the right behaviour for a real interruption. Only the words show that nobody was there.
