# Chapter 8: Test the Experience

You reworded the prompt on Monday to make the bot friendlier. On Thursday you learn that it has also
started reading web addresses aloud, asking two questions at once, and taking an extra second to
begin. No exception was raised. Every request returned 200. The only failing part was the
conversation, and nothing was checking it.

This chapter builds checks for that, starting with the ones that run in a second on every commit.

## Prerequisites

- Complete [chapter 7](../07-observability/), or know that EasyCat keeps a record of each turn. The
  checks here read that record.
- If you followed the earlier chapters, you have everything you need. Otherwise run `uv sync --group dev`
  from the repository root.
- The chapter's script needs no key, microphone or network. The live checks near the end call real
  services and cost a little money.

## Run the suite

```bash
uv run python docs/using-easycat/08-testing-evals/main.py
```

```text
PASS hours: Support is open from nine to five Pacific time.
PASS refund: I can help with a refund. What is your order number?
PASS misheard: I can help with support hours or refunds. Which one do you need?
PASS voice turn: first sound 30 ms after the turn ended
PASS judge wiring: a stand-in returned fixed scores
PASS latency: p95 <= 5000.0 ms across 3 turns
```

(A log line about the journal, EasyCat's record of the turn, may appear among them.) The agent is a few
`if` statements, so it gives the same answers every time. Swap in your own agent and the structure stays.

## The testing ladder

A voice app can go wrong in the words, in the machinery that moves audio, or at a provider. Each kind
of test covers a different part:

| Test | What is real | What is faked | Catches |
|---|---|---|---|
| Text turn | your agent, its adapter, tools, timeouts | no audio at all | wrong answers, wrong tools, errors |
| Scripted audio turn | the above, plus turn-taking, sentence splitting and queueing | the microphone, STT, VAD and voice | turns that never finish, replies that are never spoken |
| Saved recording | what one real call contained | nothing runs | whether a past failure is described correctly |
| Live check | everything, over the network | nothing | bad credentials, provider changes, true delay |

Write most of your tests as text turns. They run in milliseconds and point at the cause. A live test
that fails tells you something is wrong somewhere between the microphone and the model.

## Eval cases separate input from oracle

An *eval case* is something a caller might say, plus a way to recognise a good reply. That second half
is called the *oracle*. Keep both outside the agent:

```python
EvalCase(name="refund", prompt="I need a refund.", pattern=r"refund.*order number\?")
```

`run_text_turn(agent, prompt)` puts the prompt through a real text session and returns a
`TurnResult` with the reply, the time it took and the records it left. Then the assertions check it.

Use an exact match when there is one right answer, such as opening hours. For everything a model
phrases itself, pin the part that matters and leave the rest free.

Three oracles are specific to speech, and a chatbot's test suite will not have them:

- **It has to survive being misheard.** The prompt is what the recognizer produced, so give your cases
  its mistakes. The `misheard` case says "I need a refined", and the agent has to offer a choice
  instead of guessing. The best source for these is the recordings of your own bad calls.
- **It has to be short.** Nobody can skim a voice. `assert_speakable` in the script allows 25 words,
  which is roughly ten seconds. Pick your own limit.
- **It has to sound right.** A link, a bullet or `**bold**` looks fine in a log. The script rejects
  them, and rejects a reply that asks two questions, because callers answer one of them.

In your project, make each case a normal pytest test. There is no separate `easycat eval` CLI command:

```python
@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_support_case(case):
    result = asyncio.run(run_text_turn(SupportAgent(), case.prompt))
    assert_no_error(result, turn_id=result.turn_id)
    if case.exact is not None:
        assert_exact_match(result, expected=case.exact)
    if case.pattern is not None:
        assert_regex(result, pattern=case.pattern)
```

### One pass proves little with a real model

A model can answer the same question differently each time. If a case goes wrong in one run out of
ten, a single run passes nine times out of ten. Run it 20 times and the chance of missing the problem
falls to about 12%. So for a real agent, repeat each important case:

```python
passed = 0
for _ in range(20):
    result = await run_text_turn(agent, case.prompt)
    passed += bool(re.search(case.pattern, result.response))
assert passed == 20, f"{case.name}: only {passed} of 20"
```

The 12% belong to this strict version. If you let one failure through (`passed >= 19`), an agent that
fails one time in ten passes 39% of the time. To allow some failures and still notice such an agent, run
the case more often.

## Assertions work on turns and bundles

| If you are afraid that | Use |
|---|---|
| a fixed answer will change | `assert_exact_match(result, expected=...)` |
| a required part will go missing | `assert_regex(result, pattern=...)` |
| the turn will hang half-way | `assert_turn_completed(result, turn_id)` |
| something fails and the reply hides it | `assert_no_error(result)` |
| the agent talks about a refund and never issues it | `assert_tool_called(result, tool_name="issue_refund")` |
| it gets slower | `assert_latency(results, max_ms=..., percentile="p95")` |

Each raises an ordinary `AssertionError` that says what it found. They also read the bundles from
chapter 7:

```python
bundle = load_bundle("tests/fixtures/refund.bundle")  # replace with one of yours
assert_no_error(bundle)
```

A saved bundle never changes, so this tests the recording. It is useful for working out an assertion
against a real failure. To test the agent, take what the caller said and add it as a case. Before you
commit a bundle, remove anything a caller would not want in your repository.

## Test a voice turn without audio

`run_scripted_audio_turn(agent, transcript="I need a refund.")` runs one turn through the real voice
pipeline. A scripted caller "speaks", a scripted recognizer returns your transcript, your agent
answers and a scripted voice makes silence. The script checks that the steps came in order: caller
stopped, turn ended, reply complete, last sound made.

A pass means the parts are connected. It says nothing about how well anything is recognised or
pronounced, because no speech was involved.

## Report latency or gate latency deliberately

The suite measured two different waits, and neither is quite the one a caller sits through:

| Number | Starts | Ends |
|---|---|---|
| `run_text_turn` latency | your text is sent | the full reply has been written |
| `run_scripted_audio_turn` latency | EasyCat decides the turn is over | the first sound has been made |
| What the caller feels | the caller's last sound | the bot's first sound reaches them |

The last one also contains the end-of-turn wait (about 600 ms with EasyCat's plain defaults), your
speech services and the network. Only a live run shows it.
[Scratch chapter 12](../../teaching/12-evals-and-latency/) works through the whole budget.

EasyCat never fails a call for being slow. You decide where a slow result should stop something:

- `assert_latency` fails a test. The script's budget of 5 seconds is far above the millisecond this
  agent needs, so it catches a hang and ignores a busy build machine.
- `easycat latency BUNDLE --json` prints percentiles for a recording and fails nothing.
- `easycat validate latency --smoke --json` is a low-sample live integration check. It confirms that
  the services answer and does not judge the tail.
- `easycat validate latency --sweep --require-samples --json` collects enough live samples to hold
  against a budget, and fails if it is exceeded. Add `--baseline PATH` to compare with an earlier run
  made under the same conditions.

P95 is the time that 95% of turns stay under. With fewer than 20 samples it is simply the slowest one,
which is what the script's three turns give you. To see the gate fail:

```bash
uv run python docs/using-easycat/08-testing-evals/main.py --max-ms 0
```

```text
AssertionError: latency p95 1.0 ms exceeds budget 0.0 ms (samples=3, p50=0.835..., p95=1.008...)
```

And to read percentiles from a chapter 7 recording:

```bash
uv run easycat latency .easycat/tutorial/ch07/baseline.bundle --json
```

That one was typed, so its audio columns are empty. Use `good.bundle` for a spoken turn.

## Judges are one oracle, not ground truth

Some qualities resist a pattern: was that polite, was it relevant? `assert_llm_judge(result)` sends the
exchange to a model with a scoring guide and fails if any score is under `min_score` (4 of 5 by
default). It calls OpenAI unless you pass your own `judge=`.

The script passes a stand-in that always returns 5. It shows that the plumbing works, and it would
give a rude reply full marks.

A judge is good at sorting hundreds of replies so that you read the right twenty. Before you let one
block a release, score some replies yourself and see how often it agrees with you. Fix the model and
the scoring guide, or your scores will move when nothing else has.

## Measure what a text test cannot

| Measure | Question it answers |
|---|---|
| Word error rate | how much of the speech was transcribed wrongly? |
| False cutoffs | how often did the bot start while the caller was still talking? |
| Barge-in accuracy | did it stop when interrupted, and only then? |

All three need recordings of real people. [Scratch chapter 12](../../teaching/12-evals-and-latency/)
builds the measurements.

## Go live last

Check the environment first, then run one cheap live pass:

```bash
uv run easycat doctor --json
uv run easycat validate latency --smoke --json
```

If the keys are in `.env`:

```bash
uv run easycat doctor --env-file .env --json
uv run --env-file .env easycat validate latency --smoke --json
```

Run the text and scripted turns on every commit, the smoke check nightly or before a release, and the
sweep when you change a model, a region or a provider.

## What you should be able to answer now

> Our text tests pass. Can a caller still have a bad call?

Yes. They cover what the agent says, and nothing about hearing, timing or audio.

> Why is P95 useless with three samples?

It is the slowest of the three. You need at least 20 samples before one slow turn can be left out.

> A stand-in judge gave everything 5 out of 5. Is the bot good?

You know the check is connected. You know nothing about the bot.

## What's next

Do [the exercises](./EXERCISES.md). So far one person has been talking at a time.
[Chapter 9](../09-multi-caller/) lets several call at once.
