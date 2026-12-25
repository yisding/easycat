# Chapter 5 Exercises

Exercises 1, 2, 4, and 5 need no key and no microphone.

## 1. Move the first sound

`latency` prints when the first audio is ready. In `main.py`, make one change at a time,
predict both numbers in both rows, and run it again. Undo each change before the next.

1. `slow_model()` thinks for 1.0 seconds and not 0.4.
2. `ANSWER` loses its first sentence, "Yes, we are open today."
3. `ANSWER` becomes three times as long.

```bash
uv run python docs/using-easycat/05-agent-bridges/main.py latency
```

Which change would a caller notice least if the agent streams, and which least if it
does not?

## 2. Block the loop

In `slow_model()`, replace `await asyncio.sleep(0.05)` with `time.sleep(0.05)` (and
import `time`). Both sleeps last 50 ms, so the model writes at the same speed as before.
Run `latency`. What happened to the "yields words" row, and why?

## 3. Swap the agent, keep the voice

Run the live workflow, ask for the support hours, and ask which turn this is. Then
replace `SupportWorkflow()` in `build_live_app` with:

```python
class ExerciseAgent:
    async def run(self, text: str) -> str:
        return f"The agent received: {text}"
```

Which row of the table applies now? What did you have to change about the microphone,
the STT, or the voice?

## 4. Choose a route

For each of these, name what you would pass to EasyCat, and say whether passing it
directly is enough or you need to construct the bridge yourself:

1. an OpenAI Agents SDK agent whose tools use `SessionActions`;
2. a compiled LangGraph graph with a checkpointer;
3. a PydanticAI agent whose tools need a database connection as a typed dependency;
4. your company's own class that calls three services and a model.

For each one, may a browser server use the same object for every caller?

## 5. Give your workflow a memory

Take this workflow and find what it will believe after a caller interrupts it in its
second sentence. Then add what is missing.

```python
class Planner:
    def __init__(self) -> None:
        self.said: list[str] = []

    async def on_user_turn(self, text: str):
        plan = "On Monday we paint. On Tuesday it dries. On Friday you pay."
        self.said.append(plan)
        for sentence in plan.split(". "):
            yield sentence + ". "
```

## Self-check

- Exercise 1: a slower start moves every number by the same 600 ms. Without its short
  first sentence, the streaming agent begins about 200 ms later, because it takes longer
  until there is a piece worth saying. A longer answer does not move the first audio of
  the streaming agent at all, and delays the other one the most.
- Exercise 2: the first audio of the streaming agent moves from about 610 ms to about
  2130, the same as the other row. The words arrive one by one, but EasyCat gets no
  chance to do anything with them until the model has finished. In a live call it would
  not read the microphone in that time either.
- Exercise 4: only 3 needs a constructed bridge, for the dependency. 1 can be passed
  directly, because `VoiceApp(agent, session_actions=SessionActions)` gives the tools their
  context. 2 can be passed directly, and 4 too if it has `on_user_turn`. Only plain
  framework objects can be shared. Constructed bridges and your own class need a new one
  for each caller.
- Exercise 5: it will believe that it mentioned Friday's payment. It needs
  `apply_interruption(self, delivered_text)` that sets `self.said[-1]` to
  `delivered_text`.
