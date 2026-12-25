# Testing

A bot can go wrong in its words, in the machinery that moves sound, or at a provider. Test each where it is cheapest.
Everything here is in `easycat.testing`. Chapter 8 of the tutorial, [Test the
Experience](using-easycat/08-testing-evals/README.md), explains how to choose good cases.

| Test | What is real | Needs a key | Finds |
|---|---|---|---|
| [A text turn](#text-turns) | your agent and its tools | only your agent's | wrong answers, wrong tools, errors |
| [A scripted voice turn](#a-voice-turn-without-sound) | the whole pipeline, without sound | only your agent's | answers that are never spoken |
| [A recording](#recordings) | one call that happened | no | what went wrong in it |
| [A live call](#live-calls) | everything | yes | bad keys, slow providers, bad recognition |

Your agent is real in the first two. If it calls a model, the test costs money. Give it a scripted model to stay
offline, as the tests of an `easycat init` project do.

## Text turns

```python
from easycat.testing import assert_no_error, assert_regex, assert_tool_called, run_text_turn

from bot import app


async def test_a_refund() -> None:
    turn = await run_text_turn(app, "I want my money back for order 7.")

    assert_no_error(turn)
    assert_regex(turn, pattern="refund")
    assert_tool_called(turn, tool_name="lookup_order")
```

`run_text_turn` takes your `VoiceApp`, your agent, or a session from `app.session("text")`. The `TurnResult` that it
returns has `response`, `latency_ms`, and `journal_records`, which hold everything that happened. `run_text_turns(app,
["Hello", "And tomorrow?"])` has a whole conversation and returns one result per turn.

| Check | Passes when |
|---|---|
| `assert_turn_completed(turn)` | the turn reached its end |
| `assert_no_error(turn)` | nothing failed |
| `assert_exact_match(turn, expected="...")` | the answer is exactly this |
| `assert_regex(turn, pattern="...")` | the answer contains this |
| `assert_tool_called(turn, tool_name="...")` | the agent called this tool |
| `assert_latency(turns, max_ms=800, percentile="p95")` | the turns were fast enough |
| `await assert_llm_judge(turn, min_score=4)` | a model gives the answer at least this score, by `JUDGE_RUBRIC` or your `rubric=` |

`assert_llm_judge` asks OpenAI. `judge=` takes a function of yours instead, `async (transcript, rubric) -> scores`.

## A voice turn without sound

`run_scripted_audio_turn` sends one turn through the real pipeline, with scripted parts in place of the microphone and
the speech providers:

```python
from easycat.testing import assert_turn_completed, run_scripted_audio_turn


async def test_the_answer_is_spoken() -> None:
    turn = await run_scripted_audio_turn(app, transcript="Hello")
    assert_turn_completed(turn)
```

`scripted_session(app, transcript="Hello")` gives you the same session to steer yourself, for example to subscribe to its
events. Use the parts alone to run a server without keys:

```python
from easycat import VoiceApp
from easycat.testing import ScriptedAgent, ScriptedSTT, ScriptedTTS, ScriptedVAD

VoiceApp(ScriptedAgent, stt=ScriptedSTT, tts=ScriptedTTS, vad=ScriptedVAD).run("browser")
```

`ScriptedTransport` is a caller who sends a few chunks and leaves, and `silent_pcm16_chunk()` makes one chunk.
`scripted_turn_providers()` returns a `ScriptedTurnProviders` with all of the parts.

## Recordings

The checks also read a [debug bundle](observability.md). Export one from a call that went wrong, or cut one turn out of
it with `easycat promote PATH TURN_ID --out tests/refund.zip`:

```python
def test_what_the_caller_met(easycat_bundle) -> None:
    call = easycat_bundle("tests/refund.zip")
    assert_no_error(call)
```

The fixture `easycat_bundle` comes with EasyCat. `load_bundle(path)` does the same without pytest. A recording never
changes, so this tests your understanding of the failure, not your agent. Put what the caller said into a text turn for
that. A recording has the caller's words and voice, so think before you commit one.

For checks of your own, `iter_records`, `find_record`, `turn_records` and `extract_transcript` read the records of a
`TurnResult` or a bundle. Both are a `RecordSource`. [Journal records](reference/journal-records.md) lists the kinds.

## Live calls

Record a few real conversations with `VoiceApp(agent, record_to="runs")`, and look at them:

```bash
uv run easycat list --path runs
uv run easycat latency PATH
```

[Chapter 12 of the scratch course](teaching/12-evals-and-latency/README.md) measures recognition errors and
interruptions in such recordings.

## A provider of your own

The contract suites hold a provider to the protocol that EasyCat's own follow. Subclass the one for your part:
`STTProviderContractSuite`, `TTSProviderContractSuite`, `VADProviderContractSuite`, `TransportContractSuite` or
`AgentBridgeContractSuite`. The [extending guides](extending/README.md#test-it) show how. For another kind of
part, `ProviderContractSuite` and `ContractSuite` have what they share.

`RecordingAgentRecorder` collects what a bridge writes, `AGENT_BRIDGE_EVENT_KINDS` lists the events that it may send, and
`contains_unredacted_sensitive_text` tells whether a key slipped into a text.
