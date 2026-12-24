# Chapter 0 — Hello, Audio

<!-- BEGIN auto:navigation -->
**Progress: 1 of 16** · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Exercises](./EXERCISES.md) · [Chapter 1 — Echo →](../01-echo/)
<!-- END auto:navigation -->

> Record your voice, look at the numbers, and play it back right and wrong. By the end you can look
> at a pile of audio bytes and say how long it lasts, how loud it is, and what is missing.

## What a microphone gives you

Speech is air pressure going up and down. A microphone turns the pressure into a voltage, and the
sound card measures that voltage at a fixed pace, for example 16,000 times a second. Each
measurement is one **sample**: a whole number that says how far the pressure was from rest at that
moment. Zero is rest, positive is above, negative is below.

Here is one swing of a 1,000 Hz tone (1,000 swings a second) measured 16,000 times a second:

```text
  3000 |          *  *  *
       |       *           *
       |    *                 *
     0 | *                       *                       *
       |                            *                 *
       |                               *           *
 -3000 |                                  *  *  *
```

```text
0  1148  2121  2772  3000  2772  2121  1148  0  -1148  -2121  -2772  -3000  -2772  -2121  -1148
```

A recording is that list of numbers and nothing else. This way of storing sound is called **PCM**
(pulse-code modulation), and it is what every voice pipeline works on. Each sample here is a 16-bit
integer, so it takes 2 bytes and lies between -32,768 and 32,767.

That makes the size of any recording a multiplication:

```text
3 seconds × 16,000 samples/s × 2 bytes × 1 channel = 96,000 bytes
```

The same sum works backwards. Someone hands you 32,000 bytes of 16 kHz, 16-bit, mono audio: that is
one second. You will use this constantly, because the first question about any audio bug is "how
long is this piece?".

## Prerequisites

- Python 3.11+
- `uv sync --extra local --group dev`, which installs `sounddevice` (microphone and speaker) and
  `numpy`. On Linux you may also need the PortAudio library: `sudo apt install libportaudio2`.
- A working microphone and speakers. Without a microphone, read on: the checkpoint and exercises 2
  to 4 do not need one.

No API key and no account. Nothing in this chapter leaves your machine.

## Run it

```bash
uv run python docs/teaching/00-hello-audio/main.py
```

Say a sentence with some hiss in it, such as "she sells six fish for fifty cents". You will hear it
six times: as recorded, the way an old phone line would carry it, at the wrong speed, and then in
chunks of 10, 50 and 200 ms. The script prints something like this. Your numbers will differ.

```text
Recording 3s... speak now.

What you recorded:
  Math:     3 s × 16000 samples/s × 2 bytes/sample × 1 channel = 96000 B
  Actual:   96000 B
  10 samples in a row: [15, -37, -1, -69, 21, -13, 5, 27, 26, -2]
  Peak:     5115 of 32768
  Loudness: -28.1 dBFS on average over the recording
  Loudest 20 ms: -21.7 dBFS   Quietest 20 ms: -62.8 dBFS
```

The rest of the chapter explains that output and then the three kinds of playback.

## Loud, quiet, clipped

One sample tells you nothing about loudness, because the numbers cross zero hundreds of times a
second. So you take a stretch of samples, square them, average, and take the root. That is the
**RMS**, a fair measure of how far the numbers swing.

People hear loudness in ratios, so audio software writes the RMS on a ratio scale: **dBFS**,
decibels relative to full scale, where full scale is 32,768.

```python
dbfs = 20 * math.log10(rms / 32_768)
```

Zero is the ceiling and everything real is below it. Every 6 dB down halves the numbers, and every
20 dB down divides them by ten:

| dBFS | RMS | What it might be |
|---:|---:|---|
| 0 | 32,768 | the ceiling |
| -20 | 3,277 | clear speech close to the microphone |
| -40 | 328 | speech from across the room |
| -60 | 33 | a quiet room |
| -90 | 1 | the smallest step there is; the script prints this for complete silence too |

The right-hand column is a rough guide, since the levels depend on your microphone and its gain.
The script's last line gives you your own two: the loudest 20 ms is your voice, the quietest is
your room. The distance between them is what chapter 4 will use to decide whether anyone is
speaking.

Above the ceiling there are no numbers left. If the sound is too loud, each peak is cut flat at
32,767. That is **clipping**. It sounds like harsh crackle, and the shape of the peak is gone for
good: turning the volume down later gives you quiet crackle. So aim well below the ceiling.
Browsers that adjust the microphone themselves are told to aim for an
[RMS of 2,600](https://www.rfc-editor.org/rfc/rfc7874.txt), about -22 dBFS, which leaves room for a
laugh.

## How often to measure

The number of samples per second is the **sample rate**, and it limits which sounds you can
capture. To notice that something swings up and down you need at least one measurement on the way
up and one on the way down. So a rate of 16,000 can carry sounds up to 8,000 Hz, and in general
**half the sample rate is the highest pitch that fits**. That limit is called the Nyquist
frequency.

What do you need for speech? Vowels sit low: a voice buzzes at
[roughly 90 to 255 Hz](https://en.wikipedia.org/wiki/Voice_frequency), and what makes "ah" sound
different from "ee" sits low as well. Consonants such as "s" and "f" are hiss, and most of the hiss
is much higher. In one study of American English the
[strongest part of "s" was near 6,800 Hz](https://typeset.io/pdf/acoustic-characteristics-of-english-fricatives-4u4b0mbjvw.pdf).

An ordinary phone call has 8,000 samples a second, so nothing above 4,000 Hz gets through. The
vowels arrive and most of the hiss does not, which is why people spell their names on the phone: "F
as in Frank, S as in Sam". You heard this in the second playback.

| Rate | Highest pitch | Where you will meet it |
|---:|---:|---|
| 8,000 Hz | 4,000 Hz | phone lines |
| 16,000 Hz | 8,000 Hz | speech recognition; the hiss fits, and more would add little |
| 24,000 Hz | 12,000 Hz | synthetic voices, and EasyCat's default for microphone and speaker |
| 48,000 Hz | 24,000 Hz | browsers, WebRTC, music; everything you can hear |

You can convert between rates, which is called **resampling**, but going up never brings anything
back. Turn a phone call into a 16,000 Hz recording and you get twice the bytes and the same missing
hiss.

### Too high does not mean gone

You might expect a sound above the limit to simply vanish. It does something worse. In a film, a
wagon wheel can seem to turn slowly backwards, because the camera catches it only 24 times a second
and your brain joins the pictures with the slowest motion that fits. Sampling does the same to
sound. Take a 6,000 Hz tone and a 2,000 Hz tone, both measured 8,000 times a second:

```text
6,000 Hz:   0  -9830  0   9830  0  -9830  0   9830
2,000 Hz:   0   9830  0  -9830  0   9830  0  -9830
```

Apart from which way they set off, the numbers are the same. Whoever plays the first list hears
2,000 Hz. A high sound sampled too slowly comes back as a lower sound that was never in the room.
This is **aliasing**, and afterwards nothing can separate the fake sound from the real ones.

So the order matters when you lower a sample rate: first remove everything above the new limit (a
**low-pass filter**), then drop samples. Writing `samples[::2]` skips the first step.

## The bytes do not say what they are

Raw PCM carries no label. Nothing in those 96,000 bytes says "16,000 Hz, 16-bit, mono". If the
reader assumes something else, there is no error, only wrong sound.

- **Wrong rate.** Play 16,000 Hz audio as 24,000 Hz and it runs 1.5 times too fast and too high,
  like the third playback. The other way round you get a slow, deep voice. One second becomes 1.5.
  If a bot sounds like a chipmunk or a giant, compare the two rates before anything else.
- **Lost byte.** A sample is two bytes, and a network can cut a stream anywhere. If one byte goes
  missing, every later sample is glued together from half of one number and half of the next.
  Speech turns into a roar, much louder than the original.

A `.wav` file solves this with a short header that holds the rate, the sample size and the number
of channels, followed by the same raw bytes. Live audio usually travels without one, so the format
has to be agreed beforehand and carried alongside.

The next script computes all of this from artificial tones. Answer its question without scrolling
up, then run it.

<!-- BEGIN auto:offline-checkpoint -->
> **Try it now, no microphone or API key needed.**
>
> **Predict:** You halve the rate of a 6,000 Hz tone, from 16,000 to 8,000 samples a second, by
> throwing away every second sample. What do you hear? And how long does one second of 24,000 Hz
> audio last if you play it as 16,000 Hz?
>
> ```bash
> uv run python docs/teaching/00-hello-audio/pcm_lab.py
> ```
>
> **Look for:** the tone comes back at 2,000 Hz and just as loud unless it is filtered first; the
> mislabelled second lasts 1.5 s.
>
> **Then explain:** Say why the filter has to come before the skipping, and why no program can
> tell from the bytes alone that the rate is wrong.
<!-- END auto:offline-checkpoint -->

A few lines from its output, with what they mean:

```text
"skip_every_second_sample":  "you_hear_hz": 2000, "dbfs": -13.5     the fake tone, at full strength
"filter_first_then_skip":    "you_hear_hz": null, "dbfs": -90.3     silence, which is correct
"s":                         "before": -30.3, "after": -90.3        the phone swallows the hiss
"ah":                        "before": -20.0, "after": -20.0        and leaves the vowel alone
"6_one_byte_lost":           "before_dbfs": -21.4, "after_dbfs": -4.9
```

The script's "s" is pure noise above 5,000 Hz, so it disappears completely. A real "s" leaves a
faint trace below 4,000 Hz, which is why you can often still guess it.

## Audio travels in chunks

A program that waits for the whole recording cannot hold a conversation. Live audio is cut into
small pieces that are passed on as soon as each is full. In EasyCat's code a piece is a **chunk**,
and it is usually 20 ms long: 320 samples, 640 bytes at 16,000 Hz.

Collecting a chunk takes as long as the chunk itself. A 200 ms chunk cannot leave before 200 ms of
sound have happened, so everything after it is at least 200 ms late. That is what the last part of
`main.py` lets you hear: listen for the silence before each playback starts.

Why not go down to 1 ms? Every chunk costs some handling, a function call or a network packet with
its own header, and a thousand of those a second are mostly overhead. Twenty milliseconds is the
usual middle: short enough that nobody notices, and only 50 pieces a second.

Three neighbouring words cause trouble because people use them loosely. A **frame**, strictly, is
one sample for every channel, so 2 bytes for mono and 4 for stereo, and that is what
`AudioFormat.frame_size` means. Many libraries also say "frame" for a 10 to 30 ms piece of audio. A
**packet** is what goes over the network and typically holds one chunk.

Over a network the chunks are often compressed. 16,000 samples a second at 16 bits are 256 kbit/s.
Phone lines send [8 bits per sample](https://www.rfc-editor.org/rfc/rfc3551.txt), 64 kbit/s, using
**mu-law**: small steps for quiet sounds, large steps for loud ones, because that is where ears are
fussy. Browsers use **Opus**, which does well on speech at
[16 to 20 kbit/s](https://www.rfc-editor.org/rfc/rfc6716.txt). Both are turned back into PCM before
anything in this course looks at them.

## How EasyCat does it

EasyCat never passes bare bytes around. Every piece of audio is an `AudioChunk`, the bytes plus an
`AudioFormat`, so the label from a WAV header travels with each 20 ms:

```python
from easycat.audio.format import PCM16_MONO_16K, AudioChunk

chunk = AudioChunk(data=bytes(640), format=PCM16_MONO_16K)
print(chunk.duration_ms)  # 20.0
```

| This chapter | EasyCat | What it prevents |
|---|---|---|
| You remember that the recording is 16,000 Hz | `AudioChunk.format` says so | chipmunk voices when a 24,000 Hz voice meets an 8,000 Hz phone line |
| `keep_below(...)`, then skip samples | `PCM16StreamResampler` in `audio/convert.py` filters and converts, and remembers the end of the previous chunk | aliasing, and a click every 20 ms where two separately converted chunks meet |
| The whole recording is in one buffer, so no byte goes missing | `AudioFrameAligner` holds back an incomplete frame until the rest arrives | the roar from a slipped byte |

One call may use several rates at once: 8,000 on the phone line, 16,000 for the recognizer, 24,000
from the synthetic voice. [Chapter 13](../13-swap-providers-and-transports/) shows how EasyCat
lines them up.

## Try breaking it

1. In `main.py`, change `24_000` in the wrong-rate playback to `8_000`. Before you run it, work out
   how long your three seconds will last.
2. Record while speaking very close to the microphone, loudly. If the peak line reports clipping,
   listen for the crackle. Then find out how far back you have to move.
3. Add `8` and `400` to the chunk sizes in `main()`. Where does the pause start to bother you?

<!-- BEGIN auto:practice-handoff -->
## Practice

Work through [the exercises](./EXERCISES.md), then answer the self-check at the end
of that page without looking back here.
<!-- END auto:practice-handoff -->

## What's next

You now have sound as numbers, but only three seconds of it, recorded first and played later. A
conversation needs the microphone and the speaker running at the same time and never stopping.
[Chapter 1](../01-echo/) connects them and shows what can go wrong between two clocks that do not
wait for each other.
