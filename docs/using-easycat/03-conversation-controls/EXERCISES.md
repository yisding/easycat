# Chapter 3 Exercises

Exercise 1 needs no key and no microphone. For the others, say sentences with a real
pause in them, such as "Book me a table for… let me check… Friday."

## 1. Predict a new row

In `main.py`, `profile_config("vad-only")` uses a 700 ms clock and 250 ms after
punctuation. Before you run anything, write down the four numbers `timeline` would print
for `fast` if you changed

- the smart-turn `threshold` from 0.3 to 0.5;
- then also `end_of_turn_silence_ms` from 400 to 900.

Make each change, run `timeline`, and compare. Which columns moved, and what would a
caller notice? Undo the changes afterwards.

## 2. Pause in the middle

Say the same two-part sentence to `vad-only` and to `fast`, pausing between the parts
for half a second, then for a full second. Note which profile answers the first part.
Then say a short complete question to both. Which profile was better at each?

## 3. Interrupt it four ways

Run `balanced` with headphones and ask for a long story.

1. Speak while it is still thinking: "No wait, a short one."
2. Speak a few seconds into the story.
3. Say a quiet "mm-hm" while it talks.
4. Ask for a one-sentence answer, and speak over its last few words.

Predict before each one whether the voice stops.

## 4. Add noise

Play steady noise near the microphone, such as a fan or a recording of traffic. Compare
`balanced` with `clean`. Count two things separately: turns that start although nobody
spoke, and words that come out wrong. (`clean` needs `--extra rnnoise`. Without it, look
for the warning in the log.)

## 5. Take the guess away

Run `push_to_talk.py`, press Enter, and stop for three seconds in the middle of your
sentence. Then press Enter to finish. What did you gain, and what did you have to do
that a phone caller cannot?

## Self-check

- Exercise 1: the threshold changes only the "unsure" column, from 30 to about 430. The
  clock then changes every column where the model was not sure, to about 930. Finished
  sentences stay at 30. The caller gets the same quick answers and more room to think.
- Exercise 2: by the sum in the README, `vad-only` should just survive the half-second
  pause (0.1 + 0.7 - 0.25 is a little over half a second). `fast` has a clock of only 0.4
  seconds, so it answers into that pause even when smart turn hears that you are not done.
  Neither survives a full second. After a complete question `fast` is
  quicker, because smart turn does not wait for the clock. To get both, keep smart turn on
  and raise the clock, as in exercise 1.
- Exercise 3: in the first case there is no voice yet, and the old answer is dropped. In
  the second and the fourth the voice stops, although in the fourth the whole answer had
  been made long before. An "mm-hm" stops the bot if it lasts long enough. If you were so
  late in the fourth that the voice ended before VAD was sure of you, the terminal shows
  `Your turn — you can speak now.` instead of `Interruption detected.`
- Exercise 4: the two counts can move in opposite directions. Noise reduction is worth
  keeping only if the transcripts do not get worse.
- Echo cancellation removes the bot. Noise reduction removes the room. Neither replaces
  the other.
