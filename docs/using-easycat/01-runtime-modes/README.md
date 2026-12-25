# Chapter 1 — Run It Anywhere

> Move the same app from your laptop to a browser, a WebSocket, or a phone line, and
> learn what the caller hears differently in each place.

Chapter 0 ended with `app.run("local")`. Change that one word and the same agent answers
in a browser or on the phone:

```python
app.run("browser")
```

The agent does not change. The conversation does. A phone line removes part of the
sound, so the same caller gets misheard more often. A speaker in a room brings echo. And
only `local` mode has smart turn switched on, so the same bot can feel quicker on your
laptop than in the browser. This chapter helps you choose a mode and know those
differences before your users find them.

## Prerequisites

- Python 3.11+ and the app from [chapter 0](../00-first-voice-app/).
- `uv sync --extra quickstart --extra browser --extra twilio --group dev` from the
  repository root. `browser` adds browser mode and `twilio` adds Twilio.
- `OPENAI_API_KEY`. Check it with `uv run easycat doctor`, or
  `uv run easycat doctor --env-file .env` if it lives in `.env`; in that case also
  add `--env-file .env` after `uv run` in the commands below.
- For Twilio only: `TWILIO_STREAM_URL` and `TWILIO_AUTH_TOKEN`, explained
  [below](#twilio).
- In a script, `uv run easycat doctor --json` or
  `uv run easycat doctor --env-file .env --json` prints the same checks as JSON.
- Live runs send audio and transcripts to your providers and may cost money.

## What changes from place to place

This command needs no key and opens no device. It asks EasyCat which settings each mode
would use:

```bash
uv run python docs/using-easycat/01-runtime-modes/main.py inspect
```

```text
mode       voice                               EasyCat echo cancellation   smart turn
local      openai/gpt-4o-mini-tts at 24 kHz    on                          on
browser    openai/gpt-4o-mini-tts at 16 kHz    on                          off
websocket  openai/gpt-4o-mini-tts at 16 kHz    off                         off
twilio     openai/gpt-4o-mini-tts at 8 kHz     off                         off
telnyx     openai/gpt-4o-mini-tts at 16 kHz    off                         off
```

- **Voice** is the TTS model and the sample rate EasyCat asks it for, so that the voice
  fits the place it will be played. More samples per second keep more of the high
  frequencies, and the voice sounds clearer.
- **Echo cancellation** removes the bot's own voice from the microphone. It is off for a
  WebSocket because the client has to do it, and off for phones because EasyCat leaves
  it to the caller's phone.
- **Smart turn** is the small model from chapter 0 that hears whether a sentence sounds
  finished. Without it, EasyCat uses a fixed wait: 0.5 seconds of silence, or 0.2 when
  the transcript ends in a full stop, question mark, or exclamation mark.
  [Chapter 3](../03-conversation-controls/) explains the difference and how to change
  it.

The settings come from `app.check("browser")`. Put `print(app.check("browser"))` in your
own app when you want to know what you are about to run. It also lists every key, extra and
setting that is still missing.

### Which mode should I use?

| You want | Mode | Who builds what the caller sees |
|---|---|---|
| To develop at your own desk | `local` | nobody |
| Someone to try it from a web page | `browser` | EasyCat's bundled page |
| To connect your own app or device | `websocket` | you |
| To answer a phone number | `twilio`, or `telnyx` ([chapter 10](../10-telephony/)) | nobody; they dial |

## Run it

```bash
uv run python docs/using-easycat/01-runtime-modes/main.py local
uv run python docs/using-easycat/01-runtime-modes/main.py browser
uv run python docs/using-easycat/01-runtime-modes/main.py websocket
uv run python docs/using-easycat/01-runtime-modes/main.py twilio
```

With the key in a project `.env`:

```bash
uv run --env-file .env python docs/using-easycat/01-runtime-modes/main.py browser
```

### Local

One microphone, one pair of speakers, one conversation. It ends when you press
<kbd>Ctrl</kbd>+<kbd>C</kbd>.

### Browser

Open the printed address and press **Start**. The page shows the transcript and a
latency number for each turn.

Browser mode uses *WebRTC*, the technology behind video calls. On an ordinary web
connection, one lost packet holds back everything behind it, and the listener hears a
silence followed by a rush of late sound. WebRTC normally carries audio in a way that
lets it skip the lost piece and carry on. On hotel wifi, that is the difference between
a click and a stall. [Transports](../../teaching/13-swap-providers-and-transports/) in
the scratch ladder explains why.

Browsers allow microphone access only on `localhost` or over HTTPS. If the page works on
your laptop and finds no microphone from another machine, that is why.

### WebSocket

This starts a server with no page. Your own client connects, sends microphone audio, and
plays what comes back. The format is 16-bit PCM: one signed 16-bit number per sample, one
channel, no compression, 16,000 samples a second unless the client announces another rate in
its first message. This mode suits a mobile app, a kiosk, or another server on a good network.

Whoever writes the client takes on three jobs that the bundled browser page does for
you:

1. **Play the chunks without gaps.** They arrive in bursts, faster than they play.
2. **Cancel the echo.** In a browser, ask for it:
   `getUserMedia({audio: {echoCancellation: true}})`. Otherwise the bot hears itself and
   interrupts itself.
3. **Throw away unplayed audio when a `{"type": "clear"}` message arrives.** EasyCat
   sends it when the caller interrupts. If the client ignores it, the bot talks on for
   as long as its buffer lasts.

The [browser playground guide](../../browser-playground.md) documents every message.

### Twilio

Expect the bot to mishear more on a phone, and expect it to be nobody's bug. A phone
line carries sound
[up to about 3,400 Hz](https://en.wikipedia.org/wiki/Voice_frequency). The hiss that
makes an "s" an "s" and an "f" an "f" is strongest
[near 7,000 Hz](https://typeset.io/pdf/acoustic-characteristics-of-english-fricatives-4u4b0mbjvw.pdf),
so most of it never arrives. People solve this with "S as in Sam". For names and codes
your agent needs the same habit: read them back and ask. Telnyx hands EasyCat audio at
16 kHz, but sound that an ordinary line removed on the way does not come back.

Twilio runs on other people's computers, so it needs a public address for yours:

- `TWILIO_STREAM_URL` is the public `wss://` address where Twilio sends the call's
  audio.
- `TWILIO_AUTH_TOKEN` is your account secret. EasyCat uses it to check that a webhook
  request really came from Twilio.

Point the phone number's voice webhook at the public `/twiml` route.
[Chapter 10](../10-telephony/) covers the rest of telephony.

## One app does not mean one shared session

`local` holds one conversation. Every other mode serves many callers at once, so EasyCat
starts a fresh session per connection: its own transport, STT stream, agent bridge, and
memory of the conversation.

That works because what you passed to `VoiceApp` is a *description*. An `Agent(...)` or
`stt="deepgram/nova-2"` can be used to build something new for each caller. An object
that is already running, such as an open STT connection or an agent that remembers the
last caller, cannot be shared. Two callers would end up in one conversation, so
`VoiceApp` refuses such objects in the server modes.

When you do need a new object per caller, give `VoiceApp` a function that makes one, or
its class:

```python
app = VoiceApp(
    make_agent,  # called once for each caller
    smart_turn=True,  # off by default in browser mode
)
```

When a caller needs different settings, decide that in `per_session`. It gets the app and
the caller's transport, and returns the app to use:

```python
def per_session(app, transport):
    return app.replace(greeting="Welcome back!")


app.run("browser", per_session=per_session)
```

## `run()` versus `serve()`

`app.run(mode)` starts the event loop and blocks until you stop it. Use it in a script.
If your program already runs inside asyncio, for example next to a web server, use
`await app.serve(mode)`. Calling `run()` there would try to start a second event loop
and fail.

## Bind safely

Browser and WebSocket servers listen only on your own machine by default. Anyone who can
reach a voice server can spend your provider budget, so EasyCat rejects a non-loopback
browser or WebSocket bind without authentication:

```python
app.run("browser", host="0.0.0.0", serve_token="read-from-your-secret-store")
```

Keep the token out of source control, or set it as `EASYCAT_SERVE_TOKEN`. Twilio does
not use this token; its signed webhook does that job.

Continue with [the exercises](./EXERCISES.md).

## What you should be able to answer now

> The bot answers quickly on your laptop and more slowly in the browser, on the same
> machine and with the same agent. What is the first thing to check?

Smart turn. It is on in `local` and off in `browser`, so the browser version sits out a
fixed silence after every sentence.

> Your WebSocket client keeps talking for three seconds after the caller interrupts.
> Which side has the bug?

The client. It has three seconds of audio in its buffer and ignored the `clear` message.

> Why can callers share one `Agent(...)` description but not one open STT connection?

A description builds a fresh object for each caller. An open connection carries one
caller's audio.

## What's next

[Chapter 2](../02-providers-and-voices/) stays in one place and changes the speech
providers: who listens, who speaks, and how to tell which is better for you.
