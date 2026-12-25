# Chapter 4 Exercises

Exercises 1 and 2 need no key.

## 1. Teach it a name

```bash
uv run python docs/using-easycat/04-tools-actions/main.py preview
```

Add a name that voices get wrong, your own if possible, to `CONTACT_RESULT` and to
`name_pronunciations`, and run it again. Which of the first two lines contains your
respelling? Why would you not want it in the other one?

## 2. Repair the careless rule

`CARELESS_PROCESSORS` paces dates. Change its `pattern` so that `2026-12-24` stays as it
is and `+1 (555) 123-4567` is still paced. `preview()` holds the sentence the rule is
tried on; put both numbers in it. Then try an order number, "Order 4471982". Should that
be paced?

## 3. Hear a slow tool

Run the live app with `--tool-delay 3` and ask for Siobhan Nguyen's number.

1. Count the silence. How long would you have waited before saying "Hello?"
2. Ask again, and interrupt during the silence: "Never mind." Which `[tool …]` line is
   missing?
3. Add this sentence to the agent's `instructions`: "Before you look something up, say
   so in a few words." Ask five times. How often does it do so?

## 4. End the call

Say goodbye and follow the request:

```text
agent tool -> SessionActions queue -> end of the turn -> goodbye plays -> session stops
```

Now delete the line `session_actions=SessionActions,`. Predict what the bot says and what it
does. Put it back afterwards.

## 5. Tool or action?

For each request, choose a normal tool or a session action, and say why:

- find out whether a table is free at eight;
- transfer the caller to a person;
- text the caller a confirmation, and tell them whether it was sent.

Then add a normal tool, `list_contacts()`, that returns the names in the directory, and
ask the bot who it knows.

## Self-check

- Exercise 1: the respelling belongs only in the spoken line. In the transcript,
  "shi-vawn" would be a spelling mistake, and the agent would search for it later.
- Exercise 2: making the `+` compulsory is enough here: `r"\+\d[\d\s().-]{5,}\d"`. It
  leaves the order number alone as well. If your callers write order numbers down, pace
  them with a rule of their own, for example one that looks for the word "Order".
- Exercise 3: after the interruption there is no `[tool result]`, because the tool was
  cancelled while it waited. If it had already changed something, that change would
  still be there.
- Exercise 4: the tool fails, because `ctx.context` is empty. The agent gets the error as the
  tool's result. It may still say goodbye, and it stays on the line.
- Exercise 5: a tool, an action, and a tool. The third needs the result, and actions do
  not report back to the agent.
