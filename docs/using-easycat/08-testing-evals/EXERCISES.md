# Chapter 8 Exercises

Exercises 1 to 6 need no key and no audio. Change one thing at a time and restore it before the next.

## 1. Make the agent worse, and see who notices

Edit `SupportAgent` in `main.py`. Try each change on its own. Before you run the suite, write down
which check will fail, or that none will:

1. The refund reply becomes `"Refunds are at https://example.com/refunds. What is your order number?"`
2. The hours reply becomes `"Support is open from nine to six Pacific time."`
3. The refund reply becomes `"I can help with a refund. What is your order number? And your email?"`
4. `run` gets `await asyncio.sleep(1)` as its first line.

```bash
uv run python docs/using-easycat/08-testing-evals/main.py
```

<details markdown="1">
<summary>What you should see</summary>

1. `assert_speakable`: a link would be read aloud. 2. `assert_exact_match` on `hours`. 3.
`assert_speakable` again, because of the second question. The pattern is content: the order number
question is still there. 4. Nothing fails. One second is far below the 5-second budget, and a caller
would certainly notice it.

</details>

What budget would have caught number 4 without failing on a slow build machine?

## 2. Add a misheard case

Say these out loud and write down what a recognizer might produce: "refund for order fifteen",
"are you open on Sunday". Add one of your misheard versions as an `EvalCase`. Decide what a good agent
should do with it before you look at what this one does.

Did you want to add an `if` to the agent for your exact sentence? That would make the case pass and
leave the caller no better off. What change would help the next misheard sentence too?

## 3. Find a case that fails one time in ten

Put this at the top of `SupportAgent.run`, with `import random` at the top of the file:

```python
if random.random() < 0.1:
    return "Sorry, what was that?"
```

Run the suite three times. Did it fail? Now wrap one case in the loop from "One pass proves little
with a real model" and run it again. Which pass rate would you accept for opening hours, and which for
"I can't breathe"?

## 4. Break the agent in both worlds

Make the agent raise a `RuntimeError` for refund questions and run the suite. The text turn hands you
your own exception, with the turn it belongs to.

Now comment out the `refund` case so that the suite reaches `run_voice_turn`, and run it again. What
does this failure say, and how long did it take to arrive? Which of the two is closer to what a
caller would experience?

## 5. Test what a recording says

If you have not already, record the calls from chapter 7. Then open the failed one:

```bash
uv run python docs/using-easycat/07-observability/main.py incidents .easycat/tutorial/ch07
```

```python
from easycat.debug.testing import assert_no_error, load_bundle

assert_no_error(load_bundle(".easycat/tutorial/ch07/silent.bundle"))
```

It fails, as it should. Suppose you fix the agent. Will this test pass tomorrow? What do you have to
write instead to check the fix?

## 6. Give the judge an opinion

Change `stand_in_judge` so that it returns `"relevance": 2` when the bot's line does not contain a
word from the user's line. Run the suite and read the failure. Then find a good reply that your judge
would mark down, and a bad one it would pass. What does that say about using a single score?

## 7. Decide what runs when

You have text cases, one scripted audio turn, a live smoke check and a live sweep. For each, choose
every commit, nightly or before a release. Then answer: which of them would have caught an expired API
key, and which a provider that became twice as slow overnight?

## Done when

You can say:

- which part of a voice app each kind of test covers;
- three checks a spoken reply needs that a written one does not;
- why one passing run of a real model proves little;
- which latency number is closest to what a caller feels, and why.
