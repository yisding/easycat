# Chapter 10: Answer the Phone

The bot that worked in your browser now answers a phone number, and it seems to have become worse. It
writes down "Fam" when the caller says "Sam". Some calls never reach it, because your server refuses
them. The calls that it places leave half a sentence on answering machines.

The agent has not changed. A phone line carries less sound, another company sits between you and the
caller, and you often do not know who picked up. This chapter takes those three in turn. The examples
use Twilio. EasyCat supports Telnyx in the same way, and the differences are near the end.

## Prerequisites

- Complete [chapter 9](../09-multi-caller/). A phone server is a server for many callers.
- If you followed the earlier chapters, you have everything you need. Otherwise run `uv sync --group dev`
  from the repository root.
- You need no account, key or phone number until the last section.

## What is different about phone sound

A phone line carries roughly 300 to 3,400 Hz
([Wikipedia](https://en.wikipedia.org/wiki/Voice_frequency)). The hiss that tells an "s" from an "f"
is strongest near 7,000 Hz, so most of it never arrives. People fill the gap from context. That is why they
say "S as in Sam", and why a spelled name or the order number `F6S` is among the hardest things for
a speech recogniser on a call.

Converting the audio to a higher sample rate does not bring the sound back. These things help:

- read important values back: "I have F, six, S. Is that right?"
- ask for digits on the keypad when a mistake would be expensive;
- choose a speech model that handles phone audio, and test it with real calls. A laptop microphone
  sounds far better than any caller will.

## A call you can watch

`one_call.py` connects EasyCat's real Twilio transport to a small stand-in for Twilio on your own
machine. The stand-in plays audio at normal speed, as a phone must.

```bash
uv run python docs/using-easycat/10-telephony/one_call.py
```

It first shows one message with 20 ms of the caller's voice:

```text
20 ms of the caller's voice
  from Twilio     {"event": "media", "streamSid": "MZ1", "media": {"payload": "/////...
                  160 bytes once decoded: 8000 samples a second, 8 bits each
  inside EasyCat  640 bytes: 16000 samples a second, 16 bits each
```

Audio crosses a WebSocket as text messages like this one. At 20 ms each, that is fifty a second.
Twilio's format is called mu-law: 8,000 small numbers a second. EasyCat converts it to the format its
other stages use, and converts the bot's voice back.

## Interruptions must clear provider playback

Sending audio to Twilio is quick. Playing it takes as long as the sentence is. The rest waits in
Twilio's buffer. In the next part of the run, the caller interrupts about half a second into a
five-second answer:

```text
The caller interrupts about half a second into a five-second answer
  voice made as fast as it plays  sent 0.5 s, clear threw away 0.0 s
  voice made 4 times faster       sent 2.0 s, clear threw away 1.4 s
  voice made all at once          sent 5.0 s, clear threw away 4.4 s
```

Speech services make sound faster than it plays, so real calls look like the last two rows. This is
the middle one:

```text
the answer   0 s     0.5 s               2.0 s                               5.0 s
             |heard  |waiting at Twilio  |never made                         |
                     ^ caller speaks
```

Stopping the speech service only saves the last part. EasyCat also sends Twilio a `clear` message,
which means "throw away what you have not played". Without it, the caller would talk against 1.4
more seconds of bot.

In the last row, the whole answer had left EasyCat before the caller said a word, and it was still an
interruption. EasyCat knows how much audio it sent, when it sent it and how long it takes to play. Until
that time is over, it treats the bot as speaking. Twilio helps to keep the count right: EasyCat sends
`mark` messages between the pieces of audio, which ask "tell me when you have played up to here".
Twilio also answers them when the audio was cleared
([Twilio](https://www.twilio.com/docs/voice/media-streams/websocket-messages)), so EasyCat ignores the
answers that arrive after an interruption. The scratch chapter on [interruption](../../teaching/09-interruption/)
explains what the count is good for afterwards: telling the agent how much of its answer the caller heard.

### A hang-up must wait for the same buffer

When you tell Twilio to hang up, it does so at once and drops what it has not played. The last part of the
run is a goodbye:

```text
The bot says a three-second goodbye and hangs up
  voice made as fast as it plays  sent after 3.1 s, hung up after 3.2 s, cut off 0.0 s
  voice made 4 times faster       sent after 0.8 s, hung up after 3.0 s, cut off 0.0 s
  voice made all at once          sent after 0.0 s, hung up after 3.0 s, cut off 0.0 s
```

A bot that hung up as soon as it had sent its goodbye would lose more than two seconds of it in the middle
row, and all of it in the last. `end_call()` waits until the goodbye has been played. A transfer
waits in the same way. So your agent asks for the hang-up while it still has something to say, and
returns the farewell as its reply, as `Desk.run` does in the script. The caller cannot interrupt that
farewell unless you pass `no_interrupt=False`.

## A Twilio call crosses two planes

Requests about the call travel over HTTP. The sound travels over a WebSocket. For an incoming call:

1. Twilio sends `POST /twiml` to your server: "somebody is calling, what should I do?"
2. Your server checks Twilio's signature on that request.
3. It answers with TwiML, a short XML reply, that says "connect the sound to this `wss://` address" and
   contains a token that works once.
4. Twilio opens the WebSocket. That request is signed too, and your server checks it before accepting.
5. The first message, `start`, carries the token, the call's identity and the audio format. EasyCat uses
   up the token and starts one session.
6. Sound flows until either side hangs up. Then the session stops.

Each check stops something different. The signatures prove that Twilio is talking to you. The token
proves that this stream belongs to a call you accepted a moment ago, and using it up stops someone from
replaying it.

`main.py` checks this handoff, and the callbacks and call control described below:

```bash
uv run python docs/using-easycat/10-telephony/main.py
```

```text
PASS handoff: signed webhook minted one-use media authorization
PASS callbacks: DTMF, status, screening, and IVR inputs classified
PASS actions: DTMF, transfer, and hangup mapped to Twilio updates
```

*DTMF* is the name for the tones of a phone's keys. *Screening* means that a phone or a service asks who is
calling before the person picks up. An *IVR* is a company's phone menu, "press 1 for sales". All three are
explained below.

## Inbound media is one session per call

`VoiceApp` runs both listeners for you, HTTP on port 8000 and the media WebSocket on 8766:

```python
from easycat import VoiceApp

app = VoiceApp(build_agent, greeting="Hello, this is the support desk. How can I help?")
app.run(
    "twilio",
    stream_url="wss://voice.example.com/media",
    twilio_auth_token=twilio_auth_token,
    trust_proxy_headers=True,  # see the next section
)
```

**Speak first.** A caller who hears nothing says "hello?" and then hangs up. `greeting=` is spoken once,
when the call is answered. On a microphone or in a browser it is spoken when the session starts.
Callers can talk over it, and many will, so put nothing in it that they must hear.

The server takes 64 calls by default (`max_sessions`). An extra call is refused only when its audio
connects. By then Twilio has already picked up, so the caller hears the line drop. For a proper busy signal,
write your own `/twiml` route, starting from `examples/twilio_app.py`, and return `twiml_reject("busy")`.

### Validate the public URL Twilio signed

Twilio signs the address it called, such as `https://voice.example.com/twiml`. Your server usually sits
behind a proxy that handles HTTPS, and sees `http://10.0.0.7:8000/twiml`. The signatures then do not
match, and **every genuine call is refused with 403**. If your first deployment never answers, look here
first. Fix it in one of two ways:

- `trust_proxy_headers=True` (or `TRUST_PROXY_HEADERS=true`), if your proxy always overwrites
  `X-Forwarded-Proto` and `X-Forwarded-Host`. Otherwise a stranger could set them.
- `public_twiml_url="https://voice.example.com/twiml"` (or `TWILIO_PUBLIC_TWIML_URL`), which ignores
  the headers. This is the safer one.

If you write your own routes, validate every Twilio request and pass `public_url=` to
`twilio_form_items_from_request(...)`. Without it, that helper believes the forwarded headers.

### Preserve call identity across callbacks and media

Twilio's `CallSid` names the phone call. `StreamSid` names one audio connection inside it. Use `CallSid`
to connect status messages, sessions and logs.

The caller's number is personal data, and callers can fake it, so it identifies nobody by itself. With
the default `caller_id_exposure="tools_only"`, your tools can read it and the model does not see it.
The other choices are `"system_message"` and `"off"`.

## Status callbacks drive call lifecycle

Twilio reports the progress of a call to an address you choose. `emit_call_status` turns each report into
an event:

| Twilio says | EasyCat event |
|---|---|
| `initiated` | `CallInitiated` |
| `ringing` | `CallRinging` |
| `in-progress` | `CallAnswered` |
| `completed` | `CallEnded` |
| `busy`, `no-answer`, `failed`, `canceled` | `CallFailed` |
| who answered a call that you placed (`AnsweredBy`) | `VoicemailDetected` |

These requests can arrive twice or out of order. Write handlers that can run twice without harm, such
as "set the status of this `CallSid`", and never "add one to the counter".

## Call control stays provider-neutral at the session boundary

A tool asks for an action, and the configured provider carries it out:

| Action | What the caller experiences | Does the session go on? |
|---|---|---|
| `EndCallAction` | the line drops | no |
| `TransferCallAction` | ringing, then another person | no |
| `SendDTMFAction` | key tones | depends, see below |
| `SendSMSAction` | a text message | yes |

```python
from easycat import TelephonyConfig
from easycat.telephony import TwilioSessionActionConfig

telephony = TelephonyConfig(
    twilio_actions=TwilioSessionActionConfig(
        account_sid=account_sid, auth_token=auth_token, sms_from_number=sms_from_number
    )
)
```

An action that succeeds means that Twilio accepted the request. Whether the other person picked up
arrives later, in a status callback. Never build TwiML from the model's own text. The actions check
and escape their values.

### DTMF has input and output paths

DTMF is the name for key tones. When a caller presses a key, a `DTMF` event arrives. With
`TelephonyConfig(enable_dtmf_aggregator=True)`, single digits are collected into one `DTMFAggregated`
event, for example an account number ended with `#`.

The bot can press keys too, in two ways. The default (`dtmf_mode="rest"`) asks Twilio to play them,
which **ends the conversation**, so use it only as a last step. `dtmf_mode="in_band"` plays the tones
as sound, and the bot can go on talking. It has not been tested on real phone networks yet. The
[details](#key-tones-in-detail) are at the end of this page.

## Screening, voicemail, and IVR are different states

When your bot places the call, it does not know who will answer. It may be a person, voicemail, a phone
that screens calls ("please say your name"), or a company menu (an IVR: "press 1 for sales").

There is no perfect moment to speak. Speak at once and you talk over a voicemail greeting. Wait to find
out and a real person hears nothing, and hangs up. EasyCat waits, but not for long:

```text
dial -> ringing -> answered. Who is it?  (the bot's voice is held back)
                     a person                  speak
                     a screening service       give a name and a reason
                     voicemail                 hang up, or leave a message first
                     a menu                    press a key
                     still unknown after 5 s   speak anyway
```

Switch this on with `outbound`, and say what to do when a machine answers:

```python
from easycat import TelephonyConfig
from easycat.telephony import LeaveMessage, OutboundCallConfig

telephony = TelephonyConfig(
    outbound=OutboundCallConfig(
        on_voicemail=LeaveMessage("Hi, this is the clinic. Please call us back."),
    ),
)
```

The bot stops talking, waits for the end of the greeting, speaks the message and hangs up. Without
`on_voicemail` it hangs up at once. With `on_voicemail=None` the agent goes on talking and your app decides
in a handler for `CallStateChanged`, when `new` is `OutboundCallState.VOICEMAIL`. Do not act on
`VoicemailDetected`. That is only one of the clues, and it can be about a person.

This is for calls that your bot places. A Twilio stream does not say which way the call went, unless you
pass that on: `twilio_stream_parameters_from_form` does it in the TwiML that you return.

The clues come from the phone provider's answering machine detection, from the words that are heard, and
from timing. Give the provider's reports to the session, or only the words are left: for Twilio, pass every
request to your `status_callback_url` to `emit_call_status`, as
[`examples/twilio_app.py`](../../../examples/twilio_app.py) does. For Telnyx, pass every webhook about
the call to `emit_telnyx_call_event`. A server with several calls finds the right session with
`CallSessionIndex.emit`, as [`examples/telnyx_app.py`](../../../examples/telnyx_app.py) does.

All clues can be wrong, so plan for both mistakes. Taking a person for a machine means hanging up on them,
or reading them the message. Taking a machine for a person puts your agent's first words on the recording,
so choose an opening line that also makes sense there. The 5 seconds are `classification_gate_timeout_s`.
`greeting=` does not wait for the answer to this question, so leave it out for outbound calls.

Nobody has tested this against a real voicemail system yet. Call your own voicemail before you call a
customer's.

`IVRNavigator` recognises menus and asks your code what to press. It decides only: give it a sender, or
set `ivr_dtmf_mode="in_band"`, before it presses anything.

## Outbound calling is a policy boundary

One line of code places a call. Before that line, your product has to know that it may:

- Did this person agree to be called, and are they on a do-not-call list?
- What time is it where they are?
- May this user of your product place this call, and how many today?
- Do the rules where they live require you to say that this is a bot, or that you are recording?

`SQLiteDNCList`, `check_calling_hours`, `NumberHealthMonitor` and `RetryStrategy` in
`easycat.telephony` help with the checks. The decisions, and legal advice, are yours. Protect the
route that places calls with your own login. A failed call is not always worth repeating: "busy" is,
"blocked" is not. And limit the cost of a stuck call: outbound calls end after `max_call_duration_s`, 300
seconds by default.

## Telnyx on the same ladder

`app.run("telnyx", ...)` works the same way. Four things differ:

1. Telnyx signs its webhooks with a public key (Ed25519), so you configure `TELNYX_PUBLIC_KEY`.
2. A one-time token is the only check that EasyCat makes on the WebSocket, so treat it as a password.
3. It sends 16,000 samples a second by default. That does not add back what the phone network removed.
4. A call stays open when its audio stream closes. EasyCat hangs up when the session stops, and needs your
   API key for that. In a server of your own, set `TelephonyConfig.telnyx_actions`, and end the calls that
   get no session with `CallSessionIndex`.

[Telnyx setup](../../reference/telnyx-setup.md) lists the settings, and shows how to place a call.

## Graduate to a live phone last

You need an account, a phone number, and a public HTTPS and WSS address. This part costs money.
Install one of these. `uv sync` removes what you do not name, so the second replaces the first:

```bash
# both providers
uv sync --extra openai --extra twilio --extra telnyx --extra openai-agents --group dev
# or Telnyx alone
uv sync --extra openai --extra telnyx --extra openai-agents --group dev
```

```bash
uv run easycat doctor --env-file .env
uv run easycat doctor --env-file .env --json
uv run --env-file .env uvicorn examples.twilio_app:create_app --factory --host 0.0.0.0
```

For Telnyx, start the other example:

```bash
uv run --env-file .env uvicorn examples.telnyx_app:create_app --factory --host 0.0.0.0
```

Call it yourself and check in this order: it answers, both voices are clear, an interruption stops the
bot, the goodbye is complete, the session ends when you hang up. Fix each before you go on.

## What you should be able to answer now

> Calls reach my server and get 403. Why?

The address that Twilio signed is not the one that your server sees. Set `public_twiml_url`.

> The bot stopped generating, and the caller still hears it. How?

The audio was already at Twilio. Only `clear` removes it.

> The goodbye has been sent. Why does EasyCat not hang up yet?

Twilio is still playing it, and a hang-up would drop the rest.

> A transfer action succeeded. Did the caller reach a person?

Unknown. The status callback tells you.

## What's next

Do [the exercises](./EXERCISES.md). [Chapter 11](../11-production-ops/) keeps the service running
while people depend on it.

## Key tones in detail

<details markdown="1">
<summary>Key tones, a live test for them, number health, and your own token check</summary>

`TwilioSessionActionConfig.dtmf_mode` (or `TWILIO_DTMF_MODE`) decides how `SendDTMFAction` works:

| Mode | Behavior |
|---|---|
| `"rest"` (default) | Twilio plays the digits. This replaces the call's instructions, so the stream and the session end. |
| `"in_band"` | EasyCat plays the tones on the stream. The session continues. Fails if the session cannot play tones. Needs no Twilio REST credentials. |
| `"auto"` | In-band. Falls back to REST, with a warning, when the session cannot play tones or the sequence is longer than 60 s (`max_total_ms`). An error during playback is not retried, because some keys may already have been pressed. |

`DTMFToneConfig` sets the sound: 100 ms tones, 100 ms gaps, and pauses of 0.5 s (`w`) and 1 s (`W`). What to
expect on Twilio while the bot sends tones:

- **Earlier speech finishes first.** The tones wait for it, for up to 10 s (`fence_timeout_s`).
- **The caller speaks.** The interruption takes effect after the last tone. It waits for the length of the
  tones plus 5 s at most.
- **The caller presses a key.** It is lost until 500 ms after the last tone, because EasyCat cannot tell it
  from an echo of its own tones (`suppress_inbound_dtmf_during_tones` and `dtmf_echo_suppress_tail_ms` in
  `TwilioTransportConfig`).
- **Twilio does not confirm the tones in time.** EasyCat reports `"timeout"` and counts it as success, so that
  nothing presses the keys twice.

Telnyx sends keys with its own command, and its stream always continues.

For menus, `OutboundCallConfig.ivr_dtmf_mode` makes the same choice. The
[configuration reference](../../reference/easyconfig.md) describes it, with the rules for a custom
sender.

In-band tones need a route that carries them as sound. Some phone routes compress the audio too much, or
accept keys only as separate signals. This billable test calls one of your Twilio numbers from another
and checks that the digits arrive:

```bash
TWILIO_ACCOUNT_SID=... TWILIO_AUTH_TOKEN=... \
EASYCAT_DTMF_LOOPBACK_FROM=+15550000001 EASYCAT_DTMF_LOOPBACK_TO=+15550000002 \
EASYCAT_DTMF_LOOPBACK_PUBLIC_URL=https://your-tunnel.example \
uv run pytest tests/telephony/test_twilio_inband_dtmf_live.py -m integration_live -v
```

The public URL must reach local port 8766 (`EASYCAT_DTMF_LOOPBACK_PORT`). Use a number that is not in
production. The test points its voice URL at itself and restores it afterwards. Write down the URL
and method first. If a run fails or is interrupted, check that the number no longer points at
`/loopback/answer`, and restore it by hand if it does. If the digits are not heard, stay with
`"rest"`, or use Elastic SIP Trunking, which can carry keys as signals.

**Number health.** Start one `NumberHealthMonitor(event_bus)` for your app, on the event bus where your
calls are reported. Its `can_place_call(from_number)` answers no when your number makes too
many calls at once or too quickly, when carriers have blocked it `block_count_threshold` times (SIP 607
and 608), or when too few people answer: a rate below `answer_rate_threshold` over at least
`answer_rate_min_calls` calls. It looks only at calls within `record_ttl_s`.

**Your own token check.** For several customers on one media server, `stream_token_validator` can accept a
`StreamTokenContext` (from `easycat.transports`). Annotate the parameter with that type, and it receives
the token, `CallSid`, `StreamSid` and custom parameters. Without the annotation it receives only the
token text. A mapping that it returns is added to `session.call_identity.custom_fields`.

</details>
