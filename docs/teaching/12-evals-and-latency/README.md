# Chapter 12 — Evals + the Latency Budget

<!-- BEGIN auto:navigation -->
**Progress: 13 of 16** · [← Chapter 11 — The Journal as Mental Model](../11-journal/) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Exercises](./EXERCISES.md) · [Chapter 13 — Swap Providers AND Transports →](../13-swap-providers-and-transports/)
<!-- END auto:navigation -->

> Learn to put numbers on a voice bot: how long callers wait, how often it mishears them, how often it
> talks over them, and whether last week's change made any of that worse.

<!-- BEGIN auto:spaced-retrieval -->
<details markdown="1">
<summary>Warm-up from Chapter 10 — Cleaning the Signal (optional, one minute)</summary>

Answer from memory, then run the check:

An echo canceller is told what the speaker plays, and has to find out by itself that the sound
comes back 30 ms later. How long does it need? What if it is told 20 ms too early, or half a
second too early?

```bash
uv run python docs/teaching/10-cleaning-signal/echo_canceller_probe.py
```

</details>
<!-- END auto:spaced-retrieval -->

## The dashboard says 700 ms, the caller says it is slow

A caller asks your bot "what is on my calendar today". Your dashboard shows that turn at 700 ms, well
inside the target. The caller says the bot is slow. Here is what happened after her last word:

```text
     0 ms   she goes quiet
       |        EasyCat waits, in case she is only pausing            501 ms
   501 ms   the turn is declared over, the agent is asked
       |        the agent works on its first word                     450 ms
   951 ms   the first word is written
       |        the first sentence is finished, the voice reads it    250 ms
 1,201 ms   the first sound of the reply
```

The dashboard starts its clock at the second line, because that is when the software gets to work. She
started hers at the first. She waited 1,201 ms, and the longest part of it is the one that nobody
showed you.

The time from the user's last sound to the bot's first sound is the **voice-to-voice gap**. It always has
these three parts:

- **End of turn.** Nobody announces that they have finished speaking, so the bot listens to the silence
  for a while. EasyCat waits 500 ms, or 200 ms when the transcript already ends in a full stop or a
  question mark. [Chapter 8](../08-smart-turn/) is about this wait.
- **First word.** The language model reads the whole conversation and starts to answer.
- **First sound.** The voice needs something to say, usually one sentence, and then a moment to turn it
  into audio.

People answer each other's questions after [about 200 ms on average](https://pmc.ncbi.nlm.nih.gov/articles/PMC2705608/).
Good voice bots are much slower than that. Twilio aims for
[1,115 ms in the median and 1,400 at most](https://www.twilio.com/en-us/blog/developers/best-practices/guide-core-latency-ai-voice-agents),
and a developer who measured 23 simple turns of one bot got
[1,392 ms in the median](https://huggingface.co/blog/dvalle08/voice-agent-latency-playbook).

Different tools start and stop this clock at different places. Before you compare two numbers, find out
which of these you are looking at:

| Number | Starts at | Leaves out |
|---|---|---|
| `turn.gap` in the scripts of earlier chapters | the final transcript | the part of the wait before it |
| `turn_total_latency_ms`, which EasyCat records | `turn_ended` | the whole end-of-turn wait |
| `vad->tts` in `easycat latency`, and this chapter's scripts | `vad_stop_speaking` | both ends of the line, see below |
| what the caller feels | their own last sound | nothing |

The journal cannot see the two ends. The VAD needs about 100 ms of silence before it reports a stop, and
the finished sound still has to travel to the caller and wait in a buffer. Together that is often another
200 to 300 ms. To measure it, record a call on the caller's side and look at the gap in the recording.

## Prerequisites

- `uv sync --group dev`. Everything except the language-model judge runs from recordings, without a key.
- [Chapter 11](../11-journal/), or some practice in reading a journal.
- Only for the judge: `OPENAI_API_KEY`. Check it with `uv run easycat doctor`, or with
  `uv run easycat doctor --env-file .env` if the key lives in `.env`
  (`uv run easycat doctor --env-file .env --json` makes the output parseable). In that case
  also add `--env-file .env` after `uv run` in the judge command. The call goes to a live provider and
  may incur charges, so review your billing and usage limits first. It sends the transcript, so use
  non-sensitive test data and review provider data-handling policies.

## Run it

The chapter comes with eight recorded turns in `bundles/`. Look at one:

```bash
uv run python docs/teaching/12-evals-and-latency/latency_budget.py \
    docs/teaching/12-evals-and-latency/bundles/turn_05_medium.bundle
```

```text
=== turn_05_medium.bundle ===
  waiting for the user to finish     501 ms   budget   550 ms   ok
  first word from the agent          600 ms   budget   550 ms   OVER
  first sound from the voice         310 ms   budget   300 ms   OVER
  the caller waited                 1411 ms   budget 1,400 ms   OVER
  (turn_total_latency_ms says        911 ms)
```

Nobody spoke these turns. `generate_bundles.py` wrote down what EasyCat would have journaled for them, in
its own record names, so `easycat latency` and the other commands read them too.

<!-- BEGIN auto:offline-checkpoint -->
> **Try it now, no microphone or API key needed.**
>
> **Predict:** You can take 200 ms off the agent, or 200 ms off the wait at the end of the turn.
> What does each do to the dashboard's number, and what does it do for the caller?
>
> ```bash
> uv run python docs/teaching/12-evals-and-latency/where_is_the_wait.py
> ```
>
> **Look for:** the caller gets 200 ms either way (1,201 to 1,001), and the dashboard shows only
> the agent's 200 (700 to 500).
>
> **Then explain:** Say which of the two changes can make the bot worse in another way, and what
> you would count to notice it.
<!-- END auto:offline-checkpoint -->

## Give each part a budget

A total tells you that a turn was slow. A **budget** per part tells you where:

| Part | Budget | Where it comes from | If it is over |
|---|---:|---|---|
| End of turn | 550 ms | EasyCat's default wait of 500 ms, plus a little | shorten the wait, or let a model judge the pause (chapter 8), and watch what happens to false cut-offs |
| First word | 550 ms | Twilio aims for 375 in the median and 750 at most | a faster model, less text in the prompt |
| First sound | 300 ms | 100 to 250 for the voice, plus the time to finish a first sentence | a shorter first sentence, a faster voice ([chapter 6](../06-streaming-agent/)) |
| **Total** | **1,400 ms** | the sum | |

The clock stops at the first sound, whatever the bot says. In `tools_01_weather` that is "Let me check the
weather in Paris", after 1,661 ms. The weather comes after 4,261. A line like this is worth having, because
the caller knows that something is happening, but it does not bring the answer any sooner. For a bot with
tools, look at both numbers, as [chapter 7](../07-tools/) does with its turn gap and answer gap.

Nothing stops when a budget is exceeded, and one turn that is 50 ms over means little. Budgets are for
noticing change. If "first word" was fine for months and is now over in half of the turns, somebody made the
prompt longer, or the model provider is having a bad week.

The measuring is short. Four records mark where one part ends and the next begins:

<!-- BEGIN auto:snippet src=latency_budget.py symbol=split_the_wait -->
```python
def split_the_wait(records: Iterable[Mapping[str, Any]]) -> dict[str, float]:
    """Milliseconds from the user's silence to the first sound, in three parts."""
    at: dict[str, float] = {}
    for record in records:
        name, ms = record["name"], record["timing"]["mono_ns"] / 1e6
        if name == "vad_stop_speaking" and "agent_request_started" not in at:
            at[name] = ms  # a user can pause more than once: keep the last pause
        elif name in MARKS:
            at.setdefault(name, ms)  # of everything else, keep the first

    missing = [name for name in MARKS if name not in at]
    if missing:
        raise ValueError(f"this turn never reached {missing[0]}")
    times = [at[name] for name in MARKS]
    lengths = [end - start for start, end in pairwise(times)]
    return dict(zip(BUDGET_MS, lengths, strict=True))
```
<!-- END auto:snippet -->

A turn that never produced a sound raises an error. It would be wrong to skip it, because for the caller
it was the longest wait of all.

## Many turns: say more than the average

`evals.py` reads the whole folder, together with a file of labels that we get to below:

```bash
uv run python docs/teaching/12-evals-and-latency/evals.py \
    docs/teaching/12-evals-and-latency/bundles/ \
    docs/teaching/12-evals-and-latency/ground_truth.csv
```

```text
8 turns, 8 labels

=== How long the caller waited (ms) ===
                             end of turn  first word  first sound   total
  tools_01_weather                   501         820          340    1661
  turn_01_fast                       201         350          230     781
  turn_02_slow_agent                 201        2100          250    2551
  turn_03_ghost_interrupt            201         400          240     841
  turn_04_real_interrupt             501         450          250    1201
  turn_05_medium                     501         600          310    1411
  turn_06_missed_interrupt           201         520          280    1001
  turn_07_cut_off                    501         420          230    1151

  mean                               351         708          266    1325
  P50                                351         485          250    1176
  P95                                501        2100          340    2551
  P95 without turn_02_slow_agent: 1661
```

The mean is 1,325 ms, and no turn was like that. One turn of 2,551 ms pulled it up, and the mean does not
tell you that such a turn exists. Percentiles describe both kinds. Sort the waits:

- **P50**, the median, is the middle. Half of the turns are faster. With eight turns it lies halfway
  between the fourth and the fifth.
- **P95** is the value that 95 of 100 turns stay below. It describes a bad turn that still happens
  regularly.

"One in twenty" sounds rare, but a caller does not make one turn. In a call of ten turns, with a 5%
chance of a bad one each time, 0.95 multiplied by itself ten times is 0.60, so 40% of the calls contain at
least one bad turn.

Two traps:

**Few turns give you no P95.** With eight turns, P95 is simply the slowest one, so a single recording
decides it. The last line shows the same set without that turn: 1,661. With 200 turns, ten of them lie
beyond P95, and one odd turn no longer moves it much. Until then, write "slowest of eight".

**Percentiles do not add up.** The three P95 values above sum to 2,941 ms, but P95 of the total is 2,551,
since the turn with the slowest agent was not the one with the slowest voice. The three medians sum to
1,086, and the median turn took 1,176. Some dashboards add medians anyway.
[Vapi's documentation](https://docs.vapi.ai/assistants/model-intelligence/understanding-latency.md) says so
about its own total, which also leaves out the end-of-turn wait and the network. Add up the parts of each
turn first, then take percentiles of the totals.

## Did it hear the right words?

To count mishearings you need to know what was really said, so somebody listens to the recording and types
it in. Then line up the two texts word by word:

```text
said   the meeting starts at three in the afternoon
heard  --- meeting starts at four  in the afternoon
       D                     S
```

There are three ways to be wrong. A word was **substituted** (S), **deleted** (D), or **inserted** (I)
when nobody said it. **Word error rate** is their number divided by the number of words really said:

```text
(1 substitution + 1 deletion + 0 insertions) / 8 words = 2 / 8 = 25%
```

Insertions count while the 8 stays the same, so a recogniser that invents words can score above 100%.
Usually there are several ways to line two texts up. `align` in `evals.py` finds one with as few
corrections as possible.

For the eight turns, the typed-in text is in `ground_truth.csv`, next to two more things that only a
listener can know:

```text
bundle,reference_transcript,had_real_barge_in,user_had_finished,had_tool_call
turn_05_medium.bundle,remind me to buy milk,0,1,0
turn_06_missed_interrupt.bundle,read me the news,1,1,0
```

Only two of the eight contain an error:

```text
=== Words misheard (after normalising) ===
  tools_01_weather            1 of 12   WER   8.3%
      said   what's the weather in paris and set a timer for five minutes
      heard  what's the weather in paris and set a timer for 5    minutes
                                                             S
  turn_05_medium              1 of  5   WER  20.0%
      said   remind me to buy milk
      heard  remind me to buy silk
                              S
  aggregate                   2 of 44   WER   4.5%
  aggregate, raw text        10 of 44   WER  22.7%
```

**The last two lines are the same transcripts.** The recogniser wrote "What time is it?" and the person
typed "what time is it". Comparing the text as it is, `What` and `it?` are both wrong, although nobody can
hear a capital letter or a question mark. So both sides are first *normalised*, here by dropping capitals
and punctuation. The rule is part of the result. The authors of Whisper found that normalising alone
lowered the rate [by up to 50% on some datasets](https://arxiv.org/pdf/2212.04356). Two error rates are
comparable only if the same rule was applied to both, and this one is still too simple: it counts `5` for
"five" as a mishearing.

**Errors are not equally bad.** `5` cost nothing. "Silk" for "milk" is also one word, and the bot went on
to promise a reminder about silk. In a ten-digit phone number, one wrong digit is 10% word error and a
number that reaches somebody else. Next to the overall rate, count how often the words your task depends
on came through: names, numbers, dates, "not".

What is a good rate? It depends on the sound more than on the software. Systems reach
[about 2% on audiobooks, 6 to 11% on conversations and up to 25% at a dinner table](https://web.stanford.edu/~jurafsky/slp3/16.pdf).
Compare your bot with itself last month, on the same kind of calls.

The counting needs a check too. `bundles/golden/` has three transcripts whose errors you can count by eye:
1 of 20 words, 1 of 10 and 2 of 8. Point `evals.py` at that folder and at the `ground_truth.csv` inside it
after every change to `align`. The aggregate must be 4 of 38, or 10.5%. That is not the average of the three
percentages, because a short sentence should not count as much as a long one.

## Did it take turns well?

**Interruptions.** For every turn, ask two yes-or-no questions. Did the bot stop talking? Had the user
really tried to interrupt? The first answer is in the journal, as an `interruption` record. The second
comes from the person who listened, as `had_real_barge_in`. That makes four cases. *Positive* means that the
bot stopped, and *true* means that it did the right thing:

```text
=== Interruptions ===
  TP  the bot stopped, and the user wanted it to    2  turn_04_real_interrupt  turn_07_cut_off
  FP  the bot stopped, and nobody had asked         1  turn_03_ghost_interrupt
  FN  the user tried, and the bot went on           1  turn_06_missed_interrupt
  TN  neither                                       4
  precision = 0.67   recall = 0.67   F1 = 0.67
```

In turn 3 a door slammed. In turn 6 the user said "wait", too softly for the VAD. You will find no trace of
that in the journal of turn 6, which is why listening cannot be skipped.

- **Precision**: of the 3 times the bot stopped, how often was it right? 2 of 3, or 0.67.
- **Recall**: of the 3 times a user tried, how often did it work? 2 of 3, or 0.67.
- **F1** combines them so that both must be good: `2·TP / (2·TP + FP + FN)` = 4 / 6 = 0.67.

You will mostly trade one for the other. Suppose you make the VAD more sensitive, so that it hears the soft
"wait". Now it hears more doors as well: all 3 real attempts work, along with 4 false stops. Recall is 1.0,
precision 3/7 = 0.43, F1 = 6/10 = 0.60. Or you make it stricter, and only the loudest attempt gets through.
Precision is 1.0, recall 0.33, F1 = 2/4 = 0.50. The two bots fail in opposite ways and F1 alone does not say
which, so report all three. The four turns where nothing happened are left out on purpose. Most turns have
no interruption, and a bot that never stops for anybody would otherwise score well.

Decide what counts before you label. When people talk over each other it is usually a small "mm-hm". In one
study, [73% of the overlaps examined](https://pmc.ncbi.nlm.nih.gov/articles/PMC4464110/) contained one, and
that person did not want the other to stop.

How fast the bot stops matters too. The VAD needs a quarter of a second of speech to be sure, and then the
sound already on its way to the caller must be thrown away ([chapter 9](../09-interruption/)). The journal
shows when EasyCat decided to stop, not when the caller's speaker went quiet. For that, use a recording of
the call.

**Replies that came too early.** Look at turn 7 again:

```text
user   my number is five five five ... (looks at the card)
bot    That number looks too short, could you ...
user   (over the bot) one two three four
```

The wait was 1,151 ms, inside every budget. The interruption worked, so it counts as a true positive. By
the numbers so far this is a good turn, and it is the worst conversation of the eight. It needs its own
count. `evals.py` takes it from the label `user_had_finished` and prints `1 of 8`.

Read this count together with the wait, because the same setting moves both. LiveKit published both sides
for its own turn detector: [9.9% false cut-offs when it may wait 300 ms, 4.5% when it may wait
600](https://livekit.com/blog/solving-end-of-turn-detection). If you watch latency alone, shortening the wait
looks like a pure win.

## Did it say the right thing?

Begin with what has a right answer. Did "five minutes" become a timer of 300 seconds? Was the order placed
once? Plain code can check that on every turn, for nothing. The journal has the name of the tool
(`tool_call_started`) and what it returned (`tool_call_result`). What it was asked to do is harder to check:
the arguments arrive in small pieces of text (`tool_call_delta`), and not every agent framework sends them.
So let your tools return what they did, such as "timer set for 300 seconds". A task that was completed says
more than any score of the wording.

For the rest, such as whether the reply answered the question and was short enough to listen to, you can
ask a language model to grade it. The instructions it grades by are called a *rubric*:

```bash
uv run python docs/teaching/12-evals-and-latency/llm_judge.py \
    docs/teaching/12-evals-and-latency/bundles/turn_01_fast.bundle
```

It sends the transcript and prints a score from 1 to 5 for `relevance`, `fluency` and
`appropriate_length`, with a reason. Know what it cannot see:

- **The sound.** Pauses, a wrong stress or a voice that breaks up are not in the text.
- **Mishearings.** In `turn_05_medium` the judge reads "remind me to buy silk" and "Sure, I'll remind you to
  buy silk", a perfect answer. Only the word error rate catches that one.
- **Its own mistakes.** It may prefer long answers, and it may give a different score tomorrow.

So grade twenty replies yourself first, then compare. If you and the judge mostly agree on which ones are
bad, use it to sort hundreds of turns, and read the worst ones. Repeat the comparison when you change the
model or the rubric.

## Can you trust these numbers?

**Complete.** `evals.py` prints nothing if a label is missing:

```text
Invalid eval set: coverage mismatch: missing labels for ['turn_02_slow_agent.bundle']
```

If it skipped that turn instead, P95 would fall from 2,551 to 1,661 ms, as if the bot had become faster. The
turns that are hard to label or have no answer are usually the bad ones.

**Large enough.** With 8 turns, one label changes F1 from 0.67 to 0.86. With 44 words, one word is 2.3% of
error rate. Say how many turns and words you counted, and ignore a change that one turn could have caused.

**Like your callers.** Twenty recordings of you, in a quiet room, measure you in a quiet room. Collect
phone calls, accents, children, a kitchen. Report the groups separately as well, since a good average can
hide that one group is not understood at all.

## Keep it from getting worse

Every change to the prompt, the model or a setting can break something you are not looking at. So turn each
failure into a test.

**1. Keep the turn.** You found a bad turn in a long call. Cut it out:

```bash
uv run easycat journal promote docs/teaching/12-evals-and-latency/bundles/turn_05_medium.bundle \
    turn_05_medium-turn --out .easycat/milk.zip
```

Besides the small bundle you get the start of a test. Read its last line before you keep it:

```text
    assert_exact_match(bundle, expected="Sure, I'll remind you to buy silk. When would you like the reminder?")
```

It expects what the bot *did* say, and here that was the mistake.

**2. Ask again.** A recording never changes, however badly you break the bot, so a test that only reads old
recordings stays green. It has to put the same question to today's bot. This asks an agent without any
audio:

```python
from easycat.debug.testing import assert_latency, run_text_turn


async def test_milk_reminder():
    result = await run_text_turn(my_agent, "remind me to buy milk")
    assert "milk" in result.response
    assert_latency(result, max_ms=1_000)
```

There is no end of turn and no voice in this test. The time it checks runs from the question to the agent's
complete reply. [Testing and evals](../../using-easycat/08-testing-evals/) has a whole suite of these, with a turn
through the audio pipeline.

**3. Measure the real thing regularly.** Speech recognition, the network and the voice only show themselves
in live calls. Collect fresh turns every week, label a sample, run the same script, and put the result next
to last week's. `easycat diff before.bundle after.bundle` compares two recordings of the same conversation
turn by turn.

Keep the numbers apart: the wait, the word errors, the interruptions, the early replies, the finished tasks.
In one combined "quality score", a faster agent can hide more mishearings.

## How EasyCat does it

| In this chapter | In EasyCat |
|---|---|
| `latency_budget.py` | `easycat latency BUNDLE` and `easycat bundles show BUNDLE` print the same spans for every turn of a call |
| P50 and P95 in `evals.py` | the same code, `LatencyPercentileStats`, is behind `easycat latency` and `assert_latency` |
| word error rate | nothing built in. It needs your labels |
| `llm_judge.py` | `assert_llm_judge` in `easycat.debug.testing`, with the same rubric. Pass your own `judge=` to use another model |
| a tool was called | `assert_tool_called` |
| measuring live | `easycat validate latency --smoke` calls real providers, so it needs keys and costs a little |

`easycat latency` splits the wait slightly differently. For `turn_05_medium` it prints

```text
 turn                 vad->stt  stt->req  req->token  token->tts  vad->tts
 turn_05_medium-turn     180.0     321.0       600.0       310.0    1411.0
```

The transcript was ready at 180 ms and the rest of the end-of-turn wait went by after it, so the first two
columns together are our 501. If `stt->req` looks large, look at the wait and not for a slow queue. With
some recognisers the whole wait is in `vad->stt` instead: those that send their text only when the turn is
over, and those that decide for themselves when it is over, such as Deepgram Flux. EasyCat's 500 ms do not
apply to that second kind.

The limits built into `easycat validate latency` are loose on purpose: 8,000 ms for a turn at P95, 2,500 for
the first word. They catch a provider that is broken. Your own budget catches a bot that is getting slower.

[Latency](../../latency.md) lists every setting that moves these numbers, and
[Testing and evals](../../testing-and-evals.md) describes the helpers.

## Try breaking it

Make the bot look better without touching the bot. Work on a copy of the labels:

```bash
mkdir -p .easycat && cp docs/teaching/12-evals-and-latency/ground_truth.csv .easycat/labels.csv
uv run python docs/teaching/12-evals-and-latency/evals.py \
    docs/teaching/12-evals-and-latency/bundles .easycat/labels.csv
```

1. Decide that the door in `turn_03_ghost_interrupt` was somebody saying "hey", and set
   `had_real_barge_in` to 1. Precision goes to 1.00 and F1 to 0.86.
2. In `tools_01_weather`, type `5` where the label says `five`. The word error rate halves to 2.3%.
3. Delete the row of `turn_02_slow_agent`. This one is refused. Delete the bundle from a copy of the folder
   as well, and it goes through: P95 is now 1,661 ms.

Each of these is sometimes right. A colleague who sees only the final numbers cannot tell, so keep the
labels in version control, next to the code that reads them.

<!-- BEGIN auto:practice-handoff -->
## Practice

Work through [the exercises](./EXERCISES.md), then answer the self-check at the end
of that page without looking back here.
<!-- END auto:practice-handoff -->

## What's next

You can now tell whether a change helped. [Chapter 13 — Swap providers AND transports](../13-swap-providers-and-transports/)
makes the biggest changes there are, and replaces the recogniser, the model, the voice and the line.

## What changed in the code

- **Added:** `latency_budget.py` splits one turn's wait into three parts.
- **Added:** `evals.py` reads a folder of turns and a file of labels, and prints percentiles, word error
  rate, interruptions and early replies.
- **Added:** `llm_judge.py` asks a language model to grade one reply.
- **Added:** `where_is_the_wait.py` compares what a dashboard shows with what the caller waited.
- **Added:** `generate_bundles.py` builds the eight turns in `bundles/` with their labels, and three known
  transcripts in `bundles/golden/`. For your own variants, change its list `TURNS` and write to an ignored
  folder:
  `uv run python docs/teaching/12-evals-and-latency/generate_bundles.py --output-root .easycat/teaching/12-evals-and-latency`.
  Maintainers who want to replace the checked-in recordings omit `--output-root`.
