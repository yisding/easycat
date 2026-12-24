# Chapter 0 Exercises

The first exercise needs nothing. The others need the live app and a phone with a
stopwatch.

## 1. Watch a turn without a microphone

```bash
uv run python docs/teaching/one_turn.py
```

This prints the time of every step in a scripted turn. Find `user goes quiet`,
`VADStopSpeaking`, `TurnEnded`, and the first `AudioOut` of the first turn. Which of the
three gaps between them is the longest, and what is EasyCat waiting for?

## 2. Hear endpointing

Start the app and time the pause before the answer, three times each:

1. Ask a complete question: "What is the capital of France?"
2. Trail off: "So I was wondering about, um…" and then say nothing.

Predict which pause is longer, and by about how much, before you measure.

## 3. Short answer, long answer

Ask "Tell me about the moon in one sentence", then "Tell me about the moon in ten
sentences". The second answer is about ten times longer. Time the pause *before* each
one.

## 4. Interrupt early, interrupt late

1. Ask for a long story, and speak over it after a few seconds.
2. Ask for another. Wait until the terminal prints all of it after `Assistant:`, and
   speak over it then.
3. Ask for one short sentence, and start to speak on its very last word.

Match what you hear to the terminal lines. Which attempts print `Interruption detected.`,
and which print `Your turn — you can speak now.`?

## Self-check

- Exercise 1: the longest gap runs from `VADStopSpeaking` to `TurnEnded`. Nothing is
  being computed in it. This script runs without smart turn, so EasyCat gives the user a
  fixed time to go on: 0.2 seconds when the transcript ends in a full stop, a question mark
  or an exclamation mark, and 0.5 seconds otherwise. Your live app has smart turn, which
  replaces that wait with a quick check when you sound finished.
- Exercise 2: trailing off should cost up to about half a second more. The agent and the
  voice are as fast as before; EasyCat gave you time to go on.
- Exercise 3: the two pauses should be close. Speaking starts with the first clause,
  however long the rest is. If the long answer does take much longer to start, the model
  took longer to begin.
- Exercise 4: the first two are interruptions, although in the second the agent had
  already written everything. What counts is that you were still listening.
  `Your turn — you can speak now.` is printed when an answer has been played to its end,
  so an interrupted answer never prints it. The last attempt can go either way: if the
  voice ends before EasyCat has heard 250 ms of you, there is nothing left to interrupt
  and your words are an ordinary new turn.

One default is worth seeing written out. `VoiceApp(agent=agent)` and
`VoiceApp(agent=agent, stt="openai-realtime")` are the same app. Chapter 2 changes that
argument for real.
