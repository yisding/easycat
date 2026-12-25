# Chapter 9 Exercises

You need no key and no microphone. Predict first, change one thing, then restore it.

## 1. Forget to make it fresh

In `three_callers.py`, build the agent once for all callers. Add this line above `app = VoiceApp(`, and pass
`shared` in place of `next_receptionist`:

```python
shared = Receptionist(0)
```

```bash
uv run python docs/using-easycat/09-multi-caller/three_callers.py
```

EasyCat sees one object where it needs one per caller. What does it do? Now hide the mistake from it: pass
`lambda: shared`. Predict the output of the "Two slots" part before you run it. Then imagine that `Receptionist` stored the caller's name when they said it. What would caller B hear?

## 2. Change the limit

Raise `max_sessions` in `show_admission` to 3. Which two lines change, and to what? Then set it to 1. How
many callers are refused, and does "later" still get through?

## 3. Fix the blocking call without making it async

`blocking_lookup` uses `time.sleep(1)`, which stands for a library that has no async version. Keep
`time.sleep` and change the function so that caller B hears no gap. You need one line:

<details markdown="1">
<summary>Hint</summary>

`asyncio.to_thread` runs an ordinary function in another thread and gives you something to await.

</details>

<details markdown="1">
<summary>Answers to 1 to 3</summary>

1. The server refuses to start, because one agent cannot serve several callers. With the function it starts,
   and A, B and "later" all say "This is conversation 0." If `Receptionist` had stored A's name, B would
   hear it.
2. With 3 slots, C gets conversation 3 and "later" gets conversation 4. With 1 slot, B and C are refused.
   "Later" still gets through, because the first caller has hung up by then.
3. `await asyncio.to_thread(time.sleep, 1)`. The longest silence goes back to a little over 20 ms.

</details>

## 4. Read the refusals

Give `dial` the token `"wrong"` instead of `None` for the stranger. Is the answer different? Should a
client be told whether its token was missing or incorrect? Who would find that useful?

Then run the parts one at a time:

```bash
uv run python docs/using-easycat/09-multi-caller/main.py
```

Find the lines in `LocalSupervisor.connect` that run when `session.start()` fails. What would happen
after ten failed starts if `self.gate.release()` were missing?

## 5. Sort your own objects

Take the agent you built in an earlier chapter. List everything it uses: model client, prompt,
history, tool state, database connection, configuration. Mark each as safe to share, or one per
caller. For each one you share, say how you know it is safe.

## 6. Plan a deploy

You run four processes with `max_sessions=20`. Calls last 4 minutes on average and at most 15. You
deploy one process at a time.

1. How many callers can you serve normally, and how many during the deploy?
2. A process should lose no call. What do you wait for before you stop it, and where do you read it?
3. What does the process manager need to know?
4. How long does the whole deploy take in the worst case?

<details markdown="1">
<summary>One set of answers</summary>

1. 80, and 60 while one process is out of rotation. 2. Until `active_sessions` in `/metrics` is 0, at most 900
seconds, or less if you accept cutting off the longest calls. 3. A termination period longer than that wait
plus `drain_timeout_s` plus `force_shutdown_timeout_s`. 4. Up to an hour, 15 minutes per process. If that is
too slow, start the new process before you take the old one out.

</details>

## Done when

You can say:

- what must be created for each caller and what may be shared;
- how one caller's tool can damage another caller's audio, and two ways to prevent it;
- why a full server says no instead of asking callers to wait;
- what callers experience when the server stops, and how to let them finish first.
