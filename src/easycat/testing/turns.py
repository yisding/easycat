"""Runs turns of an agent and checks what happened in them.

From the smallest test to the largest:

1. **A recording.** :func:`load_bundle` opens a bundle that you checked in, and
   ``assert_exact_match`` and the others check its records. No agent runs.
2. **A text turn.** :func:`run_text_turn` runs your real agent for one turn, with
   no audio, and returns a :class:`TurnResult` that the same ``assert_*``
   functions accept. :func:`run_text_turns` runs several turns in one session.
   :func:`run_scripted_audio_turn` sends one turn through the real audio pipeline
   with scripted providers: it checks the wiring, not how speech sounds.
3. **Speed and quality.** :func:`assert_latency` sets a budget for the latency of
   a percentile of turns, and :func:`assert_llm_judge` asks a model to score a
   conversation against a rubric.
"""

from __future__ import annotations

import re
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from easycat.bundles.bundle import RunBundle
from easycat.session.debug import DebugConfig

if TYPE_CHECKING:
    from easycat.app import VoiceApp
    from easycat.session import Session

__all__ = [
    "JUDGE_RUBRIC",
    "RecordSource",
    "TurnResult",
    "assert_exact_match",
    "assert_latency",
    "assert_llm_judge",
    "assert_no_error",
    "assert_regex",
    "assert_tool_called",
    "assert_turn_completed",
    "extract_transcript",
    "find_record",
    "iter_records",
    "load_bundle",
    "run_scripted_audio_turn",
    "run_text_turn",
    "run_text_turns",
    "turn_records",
]


# ── Record sources ───────────────────────────────────────────────


@runtime_checkable
class RecordSource(Protocol):
    """Anything that yields journal records as dicts.

    Both :class:`~easycat.bundles.bundle.RunBundle` (loaded from a
    ``.zip``) and :class:`TurnResult` (captured live by
    :func:`run_text_turn`) satisfy this, so every ``assert_*`` helper
    below works on either without conversion.
    """

    def records(self) -> Iterable[dict[str, Any]]: ...


@dataclass(frozen=True)
class TurnResult:
    """Journal-backed result of one text turn run by :func:`run_text_turn`.

    Shares vocabulary with the bundle helpers: ``records()`` yields the
    same dict shape as ``RunBundle.records()``, so ``assert_no_error``,
    ``assert_turn_completed``, ``assert_regex`` etc. accept a
    ``TurnResult`` directly.
    """

    turn_id: str
    user_input: str
    response: str
    latency_ms: float
    journal_records: tuple[dict[str, Any], ...] = field(default=())

    def records(self) -> Iterable[dict[str, Any]]:
        """Journal records captured during this turn (bundle dict shape)."""
        return iter(self.journal_records)


# ── Loading ──────────────────────────────────────────────────────


def load_bundle(path: str | Path) -> RunBundle:
    """Load a :class:`RunBundle` from a ``.zip`` path.

    Works equally well with bundles captured via
    ``session.export_debug_bundle(...)`` and with the fixture bundles
    checked into ``tests/fixtures/``.
    """
    return RunBundle.load(Path(path))


# ── Live text turns ──────────────────────────────────────────────


async def run_text_turn(bot: Any, user_input: str) -> TurnResult:
    """Send one message to your agent as text, and return what it did.

    ``bot`` is one of these:

    - your :class:`~easycat.app.VoiceApp`, or an agent that you could give to one. It gets
      a session of its own, and nothing needs a microphone or a speech provider;
    - a session that you made with ``app.session("text")``. You start and stop it, and it
      remembers the earlier turns.

    The :class:`TurnResult` has the answer and the journal of this turn, so every
    ``assert_*`` function here accepts it like a loaded bundle::

        turn = await run_text_turn(app, "What time is it?")
        assert_tool_called(turn, "current_time")

    Use :func:`run_text_turns` for several turns of one conversation.
    """
    return (await run_text_turns(bot, [user_input]))[0]


async def run_text_turns(bot: Any, user_inputs: Sequence[str]) -> list[TurnResult]:
    """Send several messages in one conversation, one after the other.

    ``bot`` is the same as for :func:`run_text_turn`. Returns one :class:`TurnResult` for
    each message, and each has only the records of its own turn.
    """
    from easycat.session import Session

    if isinstance(user_inputs, str):
        raise TypeError("run_text_turns() takes a sequence of inputs; pass [text] for one turn.")
    inputs = list(user_inputs)
    if not inputs:
        raise ValueError("run_text_turns() needs at least one user input")

    if isinstance(bot, Session):
        return [await _run_turn_on_session(bot, text) for text in inputs]

    session = _text_session(bot)
    try:
        return [await _run_turn_on_session(session, text) for text in inputs]
    finally:
        await session.stop(force=True)


async def run_scripted_audio_turn(
    bot: Any,
    *,
    transcript: str = "hello",
    timeout_s: float = 10.0,
    drain_s: float = 0.25,
) -> TurnResult:
    """Say ``transcript`` to your bot through the real audio pipeline, and return the turn.

    ``bot`` is your :class:`~easycat.app.VoiceApp` or your agent. The speech providers are
    scripted, as :func:`~easycat.testing.scripted.scripted_session` describes, so this
    needs no microphone and no extra. It checks how the parts work together, and not how
    speech sounds.

    Your agent is real. If it calls a model, it needs that model's key here too, and the
    call costs money. Give it a stand-in for the model to stay offline.

    ``latency_ms`` of the result runs from the end of the turn to the first audio of the
    answer (``turn_total_latency_ms``). In :func:`run_text_turn` it runs from the message
    to the answer.
    """
    import asyncio

    from easycat.bundles.serialize import record_to_dict
    from easycat.events import AgentFinal
    from easycat.testing.scripted import scripted_session

    session = scripted_session(_with_journal(bot), transcript=transcript)
    reply: dict[str, str] = {}
    done = asyncio.Event()

    def _on_reply(event: AgentFinal) -> None:
        reply.setdefault("text", event.text)
        done.set()

    session.on(AgentFinal, _on_reply)
    timed_out = False
    wall_ms = 0.0
    async with session:
        # Bracket the turn alone: session start-up, the drain sleep and
        # teardown must not inflate the fallback latency.
        t0 = time.monotonic()
        try:
            await asyncio.wait_for(done.wait(), timeout=timeout_s)
        except TimeoutError:
            timed_out = True
        else:
            wall_ms = (time.monotonic() - t0) * 1000
            # Let TTS synthesis drain into the journal before teardown.
            await asyncio.sleep(drain_s)
    if timed_out:
        raise AssertionError(
            f"scripted audio turn produced no agent reply within {timeout_s:.1f}s"
        )

    view = session.journal
    raw = view.read() if view is not None else []
    records = tuple(record_to_dict(record) for record in raw)
    turn_id = next((r["turn_id"] for r in records if r.get("turn_id")), "")
    return TurnResult(
        turn_id=turn_id,
        user_input=transcript,
        response=reply.get("text", ""),
        latency_ms=_latency_ms(records, fallback=wall_ms),
        journal_records=records,
    )


def _with_journal(bot: Any) -> VoiceApp:
    """Return the app to test. It keeps a journal, because the results are read from it."""
    from easycat.app import VoiceApp

    app = bot if isinstance(bot, VoiceApp) else VoiceApp(bot)
    if isinstance(app.debug, DebugConfig):
        if app.debug.level == "off":
            app = app.replace(debug=replace(app.debug, level="light"))
    elif app.debug == "off":
        app = app.replace(debug="light")
    return app


def _text_session(bot: Any) -> Session:
    from easycat.config import EasyConfig, TextSessionConfig, create_text_session

    if isinstance(bot, EasyConfig):
        shared = {field.name for field in fields(TextSessionConfig)}
        bot = TextSessionConfig(**{name: getattr(bot, name) for name in shared})
    if isinstance(bot, TextSessionConfig):
        return create_text_session(replace(bot, debug="light") if bot.debug == "off" else bot)
    return _with_journal(bot).session("text")


async def _run_turn_on_session(session: Any, user_input: str) -> TurnResult:
    from easycat.bundles.serialize import record_to_dict

    view = session.journal
    if view is None:
        raise RuntimeError(
            "run_text_turn() reads its result from the journal of the session, and this one "
            'keeps none. Make it from VoiceApp(..., debug="light") or debug="full".'
        )

    # Sequence cursor, not list length: a full ring buffer stays the same length.
    start = view.latest_sequence + 1
    t0 = time.monotonic()
    response = await session.send_text(user_input)
    wall_ms = (time.monotonic() - t0) * 1000

    records = tuple(record_to_dict(record) for record in view.read(start=start))
    turn_id = next((r["turn_id"] for r in records if r.get("turn_id")), "")
    return TurnResult(
        turn_id=turn_id,
        user_input=user_input,
        response=response,
        latency_ms=_latency_ms(records, fallback=wall_ms),
        journal_records=records,
    )


# Name priority, NOT record order: scan for the first name, and only if no
# record carries it fall through to the next.  A text turn's latency must keep
# coming from text_turn_latency_ms even if a future release also emits
# turn_total_latency_ms on the text path — the two measure different intervals.
_LATENCY_METRIC_NAMES = ("text_turn_latency_ms", "turn_total_latency_ms")


def _latency_ms(records: Sequence[dict[str, Any]], *, fallback: float) -> float:
    """Return the first journal latency metric by name priority."""
    for name in _LATENCY_METRIC_NAMES:  # outer loop = the priority
        for record in records:  # inner loop = record order
            if record.get("name") != name:
                continue
            data = record.get("data")
            if isinstance(data, dict) and isinstance(data.get("value"), (int, float)):
                return float(data["value"])
    return fallback


# ── Iteration helpers ────────────────────────────────────────────


def iter_records(source: RecordSource, *, name: str | None = None) -> Iterable[dict[str, Any]]:
    """Iterate journal records, optionally filtering by event name.

    Names match the :data:`JournalRecord.name` field emitted at record
    creation.  The session's journal sink writes snake_case names
    (``"turn_started"``, ``"stt_final"``, ``"agent_final"``,
    ``"tool_call_started"``) — pass those here.
    """
    for record in source.records():
        if name is None or record.get("name") == name:
            yield record


def turn_records(source: RecordSource, turn_id: str) -> list[dict[str, Any]]:
    """Return every record that carries the given ``turn_id``."""
    return [r for r in source.records() if r.get("turn_id") == turn_id]


def find_record(source: RecordSource, *, name: str) -> dict[str, Any] | None:
    """Return the first record whose ``name`` matches, or ``None``."""
    for record in iter_records(source, name=name):
        return record
    return None


# ── Assertion helpers ────────────────────────────────────────────
#
# Each helper raises ``AssertionError`` with a pytest-friendly message
# so failing tests surface the offending record payload, not just a
# boolean.  They stay deliberately independent of pytest so callers
# outside a test context (e.g. a CLI `replay --fail-on-regression`
# integration) can use them too.


def _assistant_text(record: dict[str, Any]) -> str:
    """Best-effort extraction of the assistant-reply text from a record.

    Prefers ``data.text`` (what the session journal sink writes for
    ``agent_final`` / ``stt_final``) and falls back to a top-level
    ``text`` key for bundle variants that flatten it.
    """
    data = record.get("data") or {}
    if isinstance(data, dict) and "text" in data:
        return str(data["text"])
    if "text" in record:
        return str(record["text"])
    return ""


def assert_exact_match(
    source: RecordSource,
    *,
    expected: str,
    event: str = "agent_final",
) -> None:
    """Assert an event's text field equals ``expected`` exactly.

    Matches Vapi Evals' "exact match" method: deterministic content
    checks are the baseline for non-semantic regressions.  Defaults to
    ``agent_final`` — the name the session journal sink emits for
    :class:`~easycat.events.AgentFinal`.
    """
    record = find_record(source, name=event)
    if record is None:
        raise AssertionError(f"no {event!r} record in bundle")
    actual = _assistant_text(record)
    if actual != expected:
        raise AssertionError(
            f"{event} text mismatch\n  expected: {expected!r}\n  actual:   {actual!r}"
        )


def assert_regex(
    source: RecordSource,
    *,
    pattern: str,
    event: str = "agent_final",
    flags: int = 0,
) -> None:
    """Assert an event's text field matches a regex pattern.

    Complement to :func:`assert_exact_match` for flexible checks like
    "mentions the user's name" or "ends with a question mark".
    """
    compiled = re.compile(pattern, flags)
    record = find_record(source, name=event)
    if record is None:
        raise AssertionError(f"no {event!r} record in bundle")
    actual = _assistant_text(record)
    if not compiled.search(actual):
        raise AssertionError(f"{event} text did not match /{pattern}/\n  actual: {actual!r}")


def assert_turn_completed(source: RecordSource, turn_id: str | None = None) -> None:
    """Assert the given turn emitted both ``turn_started`` and ``turn_ended``.

    Catches pipeline hangs where a turn starts but never resolves —
    the single most common "sessions feel broken" symptom. A :class:`TurnResult`
    knows its turn, and for a bundle you say which one.
    """
    if turn_id is None:
        if not isinstance(source, TurnResult):
            raise TypeError("assert_turn_completed() needs turn_id= to check a bundle.")
        turn_id = source.turn_id
    records = turn_records(source, turn_id)
    names = {r.get("name") for r in records}
    if "turn_started" not in names:
        raise AssertionError(f"turn {turn_id!r} has no turn_started record")
    if "turn_ended" not in names:
        raise AssertionError(f"turn {turn_id!r} never completed (no turn_ended record)")


def assert_no_error(source: RecordSource, *, turn_id: str | None = None) -> None:
    """Assert no journal record carries an ``error`` payload.

    Scopes to a single turn when ``turn_id`` is provided so fixture
    bundles that deliberately include a neighbouring failed turn still
    exercise the happy-path assertion.
    """
    iterator = turn_records(source, turn_id) if turn_id else source.records()
    for record in iterator:
        err = record.get("error")
        if err:
            scope = f"turn {turn_id!r}" if turn_id else "bundle"
            raise AssertionError(
                f"{scope} contains an error record: "
                f"{err.get('type', '?')}: {err.get('message', '')} "
                f"(record={record.get('name')!r} seq={record.get('sequence')})"
            )


def assert_tool_called(
    source: RecordSource,
    *,
    tool_name: str,
    event: str = "tool_call_started",
) -> None:
    """Assert the agent invoked a specific tool at least once.

    Reads the ``tool_name`` field that the session journal sink writes
    from :class:`~easycat.events.ToolCallStarted` (see
    ``_JOURNAL_ATTRS`` in ``session/_session.py``).
    """
    for record in iter_records(source, name=event):
        data = record.get("data") or {}
        if isinstance(data, dict) and data.get("tool_name") == tool_name:
            return
    raise AssertionError(
        f"tool {tool_name!r} was never invoked (no {event} record with tool_name={tool_name!r})"
    )


# ── Latency assertion ────────────────────────────────────────────


_LATENCY_PERCENTILES = ("p50", "p90", "p95", "p99")


def assert_latency(
    results: TurnResult | float | Iterable[TurnResult | float],
    *,
    max_ms: float,
    percentile: str = "p95",
) -> None:
    """Assert turn latency stays under ``max_ms`` at the given percentile.

    Accepts one :class:`TurnResult`, one raw millisecond value, or any
    iterable mixing the two.  Percentiles come from the same
    :class:`~easycat.bundles.percentiles.LatencyPercentileStats` that
    ``easycat latency`` prints, so a budget asserted here means the same
    thing as the number read off a recorded call.
    """
    from easycat.bundles.percentiles import LatencyPercentileStats

    if percentile not in _LATENCY_PERCENTILES:
        raise ValueError(
            f"percentile must be one of {', '.join(_LATENCY_PERCENTILES)}; got {percentile!r}"
        )

    if isinstance(results, (TurnResult, int, float)):
        results = [results]
    values = [r.latency_ms if isinstance(r, TurnResult) else float(r) for r in results]
    if not values:
        raise AssertionError("assert_latency() received no latency samples")

    stats = LatencyPercentileStats.from_values(values)
    observed = getattr(stats, percentile)
    if observed is None or observed > max_ms:
        raise AssertionError(
            f"latency {percentile} {observed:.1f} ms exceeds budget {max_ms:.1f} ms "
            f"(samples={stats.count}, p50={stats.p50}, p95={stats.p95}, p99={stats.p99})"
        )


# ── LLM-as-judge ─────────────────────────────────────────────────

_DEFAULT_LLM_JUDGE_MODEL = "gpt-5.6-luna"


JUDGE_RUBRIC = """You are evaluating a single voice-bot turn.

Score each dimension 1 (awful) to 5 (excellent):

- relevance: did the bot answer what was actually asked?
- fluency: was the reply well-phrased for speech?
- appropriate_length: was the reply the right length for a voice turn?

Return JSON with keys {relevance, fluency, appropriate_length, reasoning}.
"""


def extract_transcript(source: RecordSource | TurnResult) -> str:
    """Render a ``User: ... / Bot: ...`` transcript from a record source.

    For a :class:`TurnResult` the captured input/response pair is used
    directly.  For bundles, user lines come from ``stt_final`` (session
    sink) or ``stt.final`` (stage-level) records and bot lines from
    ``agent_final`` with a ``stage.tts.execute`` fallback — the same
    vocabulary the teaching chapter 12 bundles use.
    """
    if isinstance(source, TurnResult):
        return f"User: {source.user_input}\nBot: {source.response}"

    user_lines: list[str] = []
    bot_lines: list[str] = []
    tts_lines: list[str] = []
    for record in source.records():
        name = record.get("name")
        data = record.get("data") or {}
        text = str(data.get("text", "")) if isinstance(data, dict) else ""
        if name in ("stt_final", "stt.final"):
            user_lines.append(text)
        elif name == "agent_final":
            bot_lines.append(text)
        elif name == "stage.tts.execute":
            tts_lines.append(text)
    return "User: " + " ".join(user_lines) + "\nBot: " + " ".join(bot_lines or tts_lines)


async def assert_llm_judge(
    source: RecordSource | TurnResult,
    *,
    min_score: int = 4,
    rubric: str = JUDGE_RUBRIC,
    model: str = _DEFAULT_LLM_JUDGE_MODEL,
    judge: Callable[[str, str], Awaitable[Mapping[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Judge a turn's transcript with an LLM rubric; assert every score.

    Promoted from teaching chapter 12 (``llm_judge.py``).  The default
    judge calls OpenAI (requires ``OPENAI_API_KEY`` and the ``openai``
    package); pass ``judge=`` — any ``async (transcript, rubric) ->
    mapping`` — to substitute a stub in offline tests or another
    provider in CI.

    Every numeric dimension in the verdict must be ``>= min_score``.
    Returns the full verdict dict (including ``reasoning``) so tests
    can log or further inspect it.  Not a replacement for human evals:
    LLM-as-judge is a fast triage layer, nothing more.
    """
    transcript = extract_transcript(source)
    if judge is None:
        judge = _openai_judge(model)
    verdict = dict(await judge(transcript, rubric))

    scores = {k: v for k, v in verdict.items() if isinstance(v, (int, float))}
    if not scores:
        raise AssertionError(f"LLM judge returned no numeric scores: {verdict!r}")
    failing = {k: v for k, v in scores.items() if v < min_score}
    if failing:
        raise AssertionError(
            f"LLM judge scored below min_score={min_score}: {failing!r}\n"
            f"  reasoning: {verdict.get('reasoning', '')!r}\n"
            f"  transcript: {transcript!r}"
        )
    return verdict


def _openai_judge(model: str) -> Callable[[str, str], Awaitable[Mapping[str, Any]]]:
    """Build the default OpenAI-backed judge callable."""
    import json
    import os

    if not os.getenv("OPENAI_API_KEY"):
        raise RuntimeError(
            "assert_llm_judge() needs OPENAI_API_KEY for the default judge; "
            "set the key or pass judge= explicitly."
        )
    from openai import AsyncOpenAI

    client = AsyncOpenAI()

    async def _judge(transcript: str, rubric: str) -> Mapping[str, Any]:
        request: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": rubric},
                {"role": "user", "content": transcript},
            ],
            "response_format": {"type": "json_object"},
        }
        if model == _DEFAULT_LLM_JUDGE_MODEL:
            request["reasoning_effort"] = "none"
        resp = await client.chat.completions.create(**request)
        raw = resp.choices[0].message.content or "{}"
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {"error": "judge returned non-JSON", "raw": raw}

    return _judge
