# Chapter 11 Exercises

Exercises 1 to 5 run on your own machine without keys. Predict first, change one thing, then restore it.
Exercises 6 and 7 need a staging server. Never practise failures on real callers.

## 1. Choose what a crash can cost

Run this twice:

```bash
uv run python docs/using-easycat/11-production-ops/crash.py
```

Then predict and test each change in `crash.py`:

1. `RECORD_EVERY_S = 0.0002`, so that records come very fast. How many of the 157 survive, and why that
   number?
2. Restore it, and set `RECORD_NAME = "turn_ended"`.

<details markdown="1">
<summary>Answer</summary>

1. 100. A batch is saved after 100 ms or 100 records. Here the 100 records come first, and the process
   dies before the next batch is saved. 2. All 157. The end of a turn is always saved at once, so a crash
   between two turns loses nothing.

</details>

## 2. Restart, redirect, or neither?

Decide for each situation what the platform should do with the process, and what `/health/live` and
`/health/ready` should answer:

1. All 20 sessions are in use.
2. The event loop has been blocked for a minute.
3. The speech service has an outage.
4. A deploy has begun, and 12 people are still talking.

Then look at what EasyCat reports. Run this in `uv run python`:

```python
from websockets.datastructures import Headers
from websockets.http11 import Request

from easycat.server import CapacityGate
from easycat.server.health import OperationalEndpoints

gate = CapacityGate(max_sessions=2)  # every server has one
endpoints = OperationalEndpoints(gate, auth=None)


def ask(path):
    answer = endpoints.answer_handshake(Request(path, Headers()))
    print(answer.status_code, answer.body.decode())


ask("/health/ready")
gate.try_acquire(), gate.try_acquire()  # two callers
ask("/health/ready")
ask("/health/live")
gate.start_draining()
ask("/health/ready")
ask("/metrics")
```

Which of your four situations does readiness not notice at all? What would tell you?

<details markdown="1">
<summary>Answer</summary>

1. Leave it alone. Live answers 200. Ready answers 503 with `at_capacity`, so new callers go elsewhere.
2. Restart it. A blocked loop answers nothing at all, so both addresses time out, and the platform counts a
   timeout as a failure.
3. Neither helps, and readiness does not notice: it knows nothing about a provider that breaks while you are
   serving. The provider error metric tells you (`easycat.provider.errors.total`).
4. Redirect, before the process gets its signal. Once it drains, ready fails with `draining`, but the
   listener closes right after that, so do not rely on a probe to see it.

</details>

## 3. Try to leak a phone number

```python
from easycat.server import metrics

metrics.record_request("/calls/+15551234567", duration_s=0.01, server_state="serving")
```

What happens? A colleague wants to know how often each customer calls. Where should that number come from,
if not from a metric label?

## 4. Do the arithmetic for a deploy

Your longest acceptable call is 8 minutes. The load balancer needs 15 seconds to stop sending callers.
You have 5 processes with 20 sessions each, and replace one at a time.

1. What does the `preStop` hook wait for, and for how long at most?
2. What is the smallest termination period for the process manager?
3. How long can the whole deploy take?
4. How many callers can you accept during it, if you stop old processes before starting new ones?

<details markdown="1">
<summary>Answer</summary>

1. 15 seconds or a little more for the load balancer, then until `active_sessions` is 0, at most 480 seconds.
2. 15 + 480 + 30 (`drain_timeout_s`) + 10 (`force_shutdown_timeout_s`) = 535 seconds, so set about 560. 3. About
45 minutes for five in a row. 4. 80.

</details>

## 5. Decide what to keep

Write down for your own service:

- which `debug` mode you run in production, and what you give up with it;
- how much of a call you may lose when the process, the machine or the disk fails;
- how long you keep journals, and who may open them;
- the exact steps to delete everything about one caller. Remember `archive/`, `crash-dumps/`, exported
  bundles, and copies elsewhere.

## 6. Deploy while you are talking

On staging, start a call and ask for something long. Deploy a new version during the answer, and note
the time of each:

1. new callers are sent to another process;
2. your call ends, by itself or not;
3. the old process ends.

Did the call survive? If not, which of the five steps in the chapter was missing? Repeat it without the
`preStop` hook, to hear what your callers would hear.

## 7. A bad afternoon

Pick one failure from the list in the chapter. Before you cause it, write down what the caller hears, which
metric moves, and what you will find in the journal. Cause it, and compare. If no signal told you about
it, add one.

## Done when

You can say:

- which numbers show that callers suffer, and which only show that a machine is busy;
- why a full server must fail readiness and pass liveness;
- the order of a deploy that cuts nobody off;
- what is left of a call after the process, the machine or the disk is gone.
