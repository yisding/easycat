# Chapter 7 Exercises

None of these need a key or audio hardware. Record the four calls once before you start:

```bash
uv run python docs/using-easycat/07-observability/main.py incidents .easycat/tutorial/ch07
```

## 1. Predict the row, then make it

In `main.py`, class `Voice` waits 0.15 seconds before the first sound. Change that to 1.2 seconds.
Which one column of the latency table will grow, and what will `vad→tts` be, roughly? Write both down,
record again, and check with:

```bash
uv run easycat bundles show .easycat/tutorial/ch07/good.bundle
```

<details markdown="1">
<summary>What you should see</summary>

Only `agent→tts` grows, to about 1,200 ms, and `vad→tts` becomes about 2,100: 500 for the end-of-turn
wait, 400 for the agent and 1,200 for the voice.

</details>

Now pretend you had only the caller's complaint, "it was slow". What would you have done differently
for this call and for `slow.bundle`?

## 2. Tell four complaints apart

For each complaint, name the first command you would run and what in its output would settle it:

1. "I asked my question and nothing happened, so I hung up."
2. "It keeps answering before I finish." (No single command shows this. What would you read?)
3. "It takes ages, but only sometimes."
4. "It told me the wrong opening hours."

<details markdown="1">
<summary>One set of answers</summary>

1. `inspect --issues`: an error on that turn, or an empty transcript. 2. The conversation. A question
split over two turns, or a reply to half a sentence, means the turn ended too early
([chapter 3](../03-conversation-controls/)). 3. `latency`: compare P50 with P95, then open a slow
turn and see which column differs. 4. The conversation again. If the transcript is right, the agent
is wrong. If the transcript is wrong, listen.

</details>

## 3. Find out what `light` leaves out

In `record_call`, change `debug="full"` to `debug="light"` and record again. Run `bundles show` on
`good.bundle`. Which of these survive: the latency columns, the `spans`, the artifact count, the
conversation from `read`? Which of the three complaints in the README could you no longer settle?

## 4. Follow one word

```bash
uv run easycat journal grep .easycat/tutorial/ch07/wrong.bundle --query offers
```

The matches show where the word is stored without showing the text around it. Which record is the
earliest? What does that tell you about where the mistake was made: before the agent, or in it?

## 5. Explain a diff

```bash
uv run python docs/using-easycat/07-observability/main.py pair .easycat/tutorial/ch07
uv run easycat diff .easycat/tutorial/ch07/baseline.bundle .easycat/tutorial/ch07/candidate.bundle
```

Most columns are empty. Why does a typed conversation have no `vad_endpoint_to_stt_final`? Both
transcripts are marked "changed". Is that a regression? What would you need to know to decide?

## 6. Replay one part

```bash
uv run easycat replay .easycat/tutorial/ch07/baseline.bundle --fidelity artifact --tool-policy deny --json
```

Add `--stage agent` and compare the number of frames. Then answer: this command succeeded, so does the
agent still give good answers today? (What did the replay actually run?)

## 7. Record one variant by hand

```bash
uv run python docs/using-easycat/07-observability/main.py record .easycat/tutorial/ch07/one.bundle
```

In `record_bundle`, drop the explicit `export_debug_bundle(...)` call and pass `record_to=path.parent`
to `create_text_session(...)` instead. Look at the file name you get. When do you want that, and when
do you want to choose the name yourself?

## Done when

You can say:

- which column of the latency table points at the STT, the agent and the TTS;
- why a call with no reported issues can still have gone wrong;
- what you give up with `light`, and when that matters;
- why a bundle needs the same care as a voicemail.
