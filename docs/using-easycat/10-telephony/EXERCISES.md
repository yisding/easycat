# Chapter 10 Exercises

Exercises 1 to 6 need no account and no phone. Predict first, change one thing, then restore it.

## 1. Where is the audio?

A reply is 5 seconds long. The voice is made 8 times faster than it plays, and the caller interrupts
after about half a second. Work out on paper:

- how many seconds EasyCat has sent;
- how many the caller has heard;
- how many `clear` must throw away.

Then add `"8 times faster": 8` to `SPEEDS` in `one_call.py` and run it:

```bash
uv run python docs/using-easycat/10-telephony/one_call.py
```

Try 20 as well. Why does the first number stop at 5.0? By then EasyCat has nothing left to send. How can it
know that the caller is interrupting?

<details markdown="1">
<summary>Answer</summary>

On paper it is 4 s sent, 0.5 s heard and 3.5 s to clear. The script measures a little less, about 3.4
and 2.8 s, because small waits add up. At 20 times, the whole answer has been sent after a quarter of a
second, and an answer of 5 s has no more to send. EasyCat knows how long that audio takes to play, so it
still treats the bot as speaking, and `clear` throws away about 4.4 s.

</details>

## 2. Say goodbye

Look at the last block of the output. If the bot hung up as soon as its goodbye had been sent, how many
seconds would the caller miss in each row?

The scripted caller also speaks during the goodbye, 0.8 seconds into the call. Nothing happens. Change
the call in `Desk.run` to `end_call(reason="caller is done", no_interrupt=False)` and run the script
again. What is different? When would you want that?

<details markdown="1">
<summary>Answer</summary>

Next to nothing in the first row, about 2.2 s in the second and all 3 s in the third: the time of the
hang-up minus the time when everything was sent.

With `no_interrupt=False` the goodbye stops after about half a second, and every row ends with "did not
hang up". The caller had something to add, so the call goes on. That suits a bot that only guesses
that the caller is done. Keep the default when the caller must hear the last words, such as a reference
number.

</details>

## 3. Break the public address

In `check_signed_media_handoff` in `main.py`, the signature is made for
`https://voice.example.test/twiml`. Check it against `http://10.0.0.7:8000/twiml` in the first
`validate_twilio_webhook_signature` call, then run:

```bash
uv run python docs/using-easycat/10-telephony/main.py
```

Which part of a real deployment causes this difference? Which two settings fix it, and which one still
works when a stranger sends you made-up `X-Forwarded-Host` headers?

## 4. Two checks, two attacks

For each attacker, name the check that stops them:

1. Somebody finds your `/twiml` address and sends a fake "incoming call".
2. Somebody finds your `wss://` address and connects to it directly.
3. Somebody copies a valid token from a log and connects a minute after the call.

With Telnyx, which of the three has one check less?

## 5. Guess who answered

Run this in `uv run python`, after you have written down your own answer for each line:

```python
from easycat.telephony.ivr import classify_ivr_prompt
from easycat.telephony.screening import match_screening_platform
from easycat.telephony.voicemail import classify_greeting

for heard in [
    "Hello?",
    "Hi, you've reached Sam. Please leave a message after the tone.",
    "Please record your name and reason for calling",
    "Press 1 for sales, 2 for support.",
    "Your call is important to us. Please hold.",
]:
    print(
        classify_greeting(heard),
        match_screening_platform(heard),
        classify_ivr_prompt(heard),
        heard,
    )
```

Which line does nobody recognise? What will your bot do about it after five seconds, and is that all
right? Add a greeting that you think will fool the classifiers.

## 6. Before you dial

Your sales team wants a button that calls a customer. Write the list of questions your server must answer
"yes" to before `place_call`. For each one, say where the answer is stored, and what happens when two
workers ask at the same moment. Which of these failures would you retry: busy, no answer, blocked, number
does not exist?

## 7. Make one real call

Only with your own account and your own phone. Follow the last section of the chapter, then call and
write down what you hear:

- how long it takes from your last word to the bot's first;
- what happens when you interrupt in the middle of a long answer, and near the end of one;
- whether the goodbye is complete;
- how it writes down your surname when you spell it.

Try the same surname in the browser version. Compare the transcripts in the two journals.

## Done when

You can say:

- why names suffer more than whole sentences on a phone line;
- what "sent" and "played" each mean, what `clear` removes, and why a hang-up has to wait;
- what each signature and token protects;
- why a bot that places calls must wait before it speaks, and why it must not wait long.
