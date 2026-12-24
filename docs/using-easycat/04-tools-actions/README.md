# Chapter 4: Add Tools Without Losing Control

> Let the agent look things up and end the call, fix how names and numbers are
> pronounced, and decide what a caller hears when something is slow or broken.

A chat window shows a spinner while an agent queries a database. A phone call has no
spinner. The caller asks "What's Siobhan's number?", the agent calls a tool, the tool
takes three seconds, and the line is silent. After two of them the caller says "Hello?"

Giving a voice agent tools is easy, because your agent framework already does it. The
work in this chapter is around the tool: the silence while it runs, the caller who
interrupts it, and the odd things a voice does with the result.

## Prerequisites

- Python 3.11+, a microphone, and headphones.
- `uv sync --extra quickstart --group dev` from the repository root.
- `OPENAI_API_KEY` for `run`. Check it with `uv run easycat doctor`, or
  `uv run easycat doctor --env-file .env` if it lives in `.env`; in that case also
  add `--env-file .env` after `uv run` in the commands below.
- In a script, `uv run easycat doctor --json` or
  `uv run easycat doctor --env-file .env --json` prints the same checks as JSON.
- Live runs send audio and transcripts to OpenAI and may cost money.

The `preview` command needs no key and no microphone.

## Run it

```bash
uv run python docs/using-easycat/04-tools-actions/main.py run
```

With the key in a project `.env`:

```bash
uv run --env-file .env python docs/using-easycat/04-tools-actions/main.py run
```

Ask "What is Siobhan Nguyen's phone number?" The directory is made up. The terminal
shows the tool at work, and the bot reads the number slowly, digit by digit:

```text
[tool started] lookup_contact (call_…)
[tool result] call_…: Siobhan Nguyen's phone number is +1 (555) 123-4567.
```

Now say goodbye. The bot answers, finishes its sentence, and the program ends by itself.

Then hear the problem from the top of the page:

```bash
uv run python docs/using-easycat/04-tools-actions/main.py run --tool-delay 3
```

## A normal tool returns information

`lookup_contact` is an ordinary OpenAI Agents SDK tool:

```python
@function_tool
async def lookup_contact(name: str) -> str:
    """Look up one fictional contact by name."""
    ...
```

The agent decides to call it, gets a string back, and puts the answer into its own
words. EasyCat has no part in that and needs no special tool format. A tool that works
in your text agent works here.

Two things are different on a call.

**The caller hears every second.** EasyCat does not synthesize filler speech
automatically, so a slow tool is silence. The simplest remedy is an instruction to the
agent: "Before you look something up, say so in a few words." If the model writes "Let
me check that" before it calls the tool, EasyCat speaks it while the tool runs. Models
do not follow this every time. [Tools](../../teaching/07-tools/) in the scratch ladder
compares it with cues that your code plays.

**The caller can interrupt a tool.** Speaking while the agent is busy cancels the turn,
and what happens to your tool depends on how you wrote it. An `async def` tool is
stopped at its next `await`. A plain `def` tool runs in a thread, finishes its work, and
nobody hears the result. In neither case is anything undone. If a tool charges a card or
books a room, the caller may interrupt after the charge and ask again, so make such
tools safe to call twice, for example by giving each booking an ID.

## A session action requests a controlled side effect

Hanging up is a different kind of request. It does nothing for the agent's answer. It
changes the call, and it has to wait until the caller has heard the goodbye.

For that, EasyCat gives the agent a queue called `SessionActions`:

```python
actions = SessionActions()

bridge = OpenAIAgentsBridge(agent=agent, context=actions)
config = EasyConfig.mic(agent=bridge, session_actions=actions)
```

Inside the tool, `ctx.context.end_call(reason=...)` puts a request into the queue. At
the end of the turn EasyCat waits until the goodbye has been played, then takes the
request out and stops the session. Both lines must get the *same* object. With two
different ones, the tool fills a queue that nobody reads.

The queue keeps the live session out of reach of a function that a language model calls.
The model can ask to end the call. When and how that happens stays with EasyCat.

Three details to know:

- After `end_call` or `transfer_call`, the caller cannot interrupt the rest of that
  answer, so the goodbye is always complete. Pass `no_interrupt=False` if you prefer to
  let them.
- If the caller interrupts before the turn ends, its other queued actions are dropped,
  and each one is reported as `SessionActionFailed`.
- The agent is never told whether an action worked. If the bot has to say "I've sent the
  text" and mean it, write a normal tool that sends it and returns the result.

The queue can also transfer a call, press phone keys, send a text message, and add a
number to a do-not-call list. [Chapter 10](../10-telephony/) uses those.

## Tool events observe; they do not act

The `[tool started]` and `[tool result]` lines come from two event handlers:

```python
session.on(ToolCallStarted, lambda event: print(event.tool_name, event.call_id))
session.on(ToolCallResult, lambda event: print(event.call_id, event.result))
```

Use them for logs, timing, or a "looking it up…" message on a screen. They cannot change
the tool's arguments or its result.

## Output processors change speech, not meaning

Text that looks right can sound wrong. A voice may read "Siobhan" as "Sio-ban", or a
phone number as "five hundred fifty-five". An *output processor* rewrites the text on
its way to the voice:

```python
output_processors = default_pronunciation_processors(
    name_pronunciations={"Siobhan": "shi-vawn", "Nguyen": "win"}
)
```

See what it does without a key:

```bash
uv run python docs/using-easycat/04-tools-actions/main.py preview
```

```text
Agent text: Siobhan Nguyen's phone number is +1 (555) 123-4567. Updated 2026-12-24.
Spoken text: shi-vawn win's phone number is 1 ... 5 ... 5 ... 5 ... 1 ... 2 ... 3 ... 4 ... 5 ... 6 ... 7. Updated 2026-12-24.
Careless rule: Updated 2 ... 0 ... 2 ... 6 ... 1 ... 2 ... 2 ... 4.
```

The first line is what the agent wrote. It stays that way in the transcript, in the
logs, and in the agent's memory. Only the voice gets the second line. The `...` make
most voices pause, which gives a listener time to write the number down.

The third line shows how such rules go wrong. It uses a home-made pattern, "at least
seven digits with separators", and a date has eight. The built-in rules know what a
phone number looks like. If you write your own with `PauseProcessor` or
`PhoneticReplacementProcessor`, preview them on text that should *not* change.

Two limits:

- While an answer streams, a processor gets it one piece at a time. Most pieces are whole
  sentences, but the first may end at a comma or after about 48 characters
  ([chapter 5](../05-agent-bridges/)). A phone number in a long first sentence can be cut
  in two, `+1 (555)` and `123-4567`, and then the rule does not recognise it. `preview`
  cannot show this, because it gets the whole text at once. That is why this agent's
  instructions ask for a short opening, "I found that contact."
- `PauseProcessor(style="ssml")` writes exact pauses as SSML, a markup language for
  speech. EasyCat removes the tags again before every built-in TTS provider, because it
  sends them plain text. Stay with `"ellipsis"` or `"emdash"`.

### Markdown

Models like to write `**bold**` and bullet lists, and a voice may read the asterisks
out. The best fix is in the agent's instructions: "Answer in plain spoken sentences,
without lists or formatting." As a safety net, add `strip_markdown=True`, which removes
the marks and keeps the words. Unlike an output processor, it also changes the text in
`AgentFinal` events and in the agent's history.

## When the agent fails

By default, a crash in the agent is silence as well: an `Error` event for you, nothing
for the caller. Give EasyCat a line to say:

```python
EasyConfig.mic(
    agent=agent,
    on_agent_failure="Sorry, something went wrong. Could you say that again?",
)
```

It can also be a function that receives the exception and returns the line. EasyCat
speaks it only if the caller has heard nothing yet in that turn. An answer that breaks
off in the middle stays broken off.

A stage that hangs is stopped by a timeout: 10 seconds for STT, 30 for the agent, and 5
until the first audio from TTS. Thirty seconds of silence is far longer than a caller
stays, so most apps lower it:

```python
from easycat.timeouts import TimeoutConfig

EasyConfig.mic(agent=agent, timeouts=TimeoutConfig(agent_timeout=8), on_agent_failure="...")
```

The agent's limit covers the whole run, tools included. If one of your tools really needs
longer than 30 seconds, raise the same setting.

## Tools on an MCP server

Some tools live on a server that speaks MCP, the Model Context Protocol.
`EasyConfig(mcp_servers=["https://tools.example/mcp"])` adds that server's tools to the
ones your agent already has. This works with OpenAI Agents SDK agents, such as the one in
this chapter, and with PydanticAI agents. LangChain, LangGraph, LlamaAgents, and Remote
Responses agents ignore the setting; give them their MCP tools in the framework.

For the caller, an MCP tool is a tool like any other, silent while it runs. It adds one
way to fail. If EasyCat cannot connect to the server, the agent does not answer at all in
that turn, and the caller hears your `on_agent_failure` line. The next turn tries again.

The [EasyConfig reference](../../reference/easyconfig.md#mcp-servers) lists the accepted
addresses and shows what to do when a server needs a header or a key.

In the source, `session/actions.py` holds the queue and `llm_output_processing.py` holds
the processors.

Continue with [the exercises](./EXERCISES.md).

## What you should be able to answer now

> Your booking tool takes four seconds. What does the caller hear, and what is the
> cheapest improvement?

Four seconds of nothing. Ask the agent to say what it is about to do before it calls the
tool.

> The caller interrupts just after your tool charged their card, then repeats the
> request. What must be true of the tool?

Calling it again must not charge twice. An interruption stops the conversation and does
not undo anything.

> Why does `end_call` go through a queue instead of the tool closing the session?

The tool runs before the goodbye has been spoken. Closing at that moment would cut it
off.

> A caller hears "twenty twenty-six" as single digits. Is the agent wrong?

No. Look at the output processors. The transcript shows what the agent wrote.

## What's next

[Chapter 5](../05-agent-bridges/) replaces the agent itself: another framework, or your
own code. It begins with the property that matters most for voice, whether the agent
streams.
