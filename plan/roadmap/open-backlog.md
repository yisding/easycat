# Open backlog

Status: active backlog.
Date: 2026-12-25. Every item was checked against the code on that day. Check it again before you start.

This is the only list of open work. The list it replaces has the reasons in full, and the items that
were done or dropped: [2026-08-03-open-backlog.md](../archive/2026-08-03-open-backlog.md). Numbers in
brackets are its numbers.

## Privacy

1. **`easycat journal promote` copies a real call into your repository** (1.1). It writes the audio
   and the records of the turn as they are. Remove personal data from them, leave the audio out unless
   the user asks for it, and make keeping personal data an explicit choice. The code is in
   `src/easycat/cli/debug/promote.py` and `slice_bundle_by_turn` in `src/easycat/bundles/export.py`.
2. **An export cannot redact more than the recording did** (1.2). Give `export_debug_bundle` a stricter
   policy that applies to the copy. Item 1 needs the same function. Two later steps: replace a value
   by a short salted hash, so that "did it change between turns?" stays answerable, and named presets
   for development, production and regulated use.
3. **EasyCat sends its own metadata to every Responses API server** (2.2). After an interruption,
   `src/easycat/agents/responses_api.py` adds `easycat.*` keys to the next request, whether or not
   the server knows them.

## Behaviour

4. **A workflow that cannot be interrupted fails quietly** (2.3). `GenericWorkflowBridge` raises
   `ShallowModeInterruptionError`, and `src/easycat/session/interruption.py` only logs it at debug
   level. Record it in the journal.
5. **`require_env` raises `SystemExit`** (4.4), which `except Exception` does not catch. Decide whether
   a library function may do that.
6. **A bundle leaves out the artifacts of a store you wrote** (4.5). `_iter_artifacts` in
   `src/easycat/bundles/export.py` reads private attributes of the two built-in stores.
7. **A listener's "mm-hmm" interrupts the bot.** Nothing filters such words before turn taking.

## Phone calls

8. **A blocked call says little about why** (5.8). `OutboundCallManager` raises a plain `ValueError`,
   with no rule, place, local time or list. This matters most to people who must prove that they
   followed the rules.
9. **Phone audio is converted more often than needed.** Deepgram and Cartesia can send the 8 kHz μ-law
    that Twilio and Telnyx carry. Today EasyCat receives PCM and converts it, and does the reverse for
    speech recognition. Let a provider say which format it returns, and let the transport pass it on.

## Tests and measurements

10. **Only OpenAI has recorded exchanges to test against** (6.1): three files in `tests/cassettes/`.
11. **Nothing stops a shipped file from naming a document in `plan/`** (6.6), which users do not have.
12. **No benchmark covers resampling** (4.11). `just perf` runs the others.
13. **No latency numbers are published** (4.12). [latency.md](../../docs/latency.md) says how to
    measure, and compares nothing.

## Larger ideas from the developer-experience plan

The [plan](../archive/2026-09-05-next-level-developer-experience.md) has the details. DX1 to DX3 are done.

- DX4: give each part of a session only what it uses, and not the whole `SessionWiringContext`.
- DX5: turn a failed call into a test of your current code. Needs items 1, 2 and 6.
- DX6: prove with one external package that a provider outside this repository needs no change in it.
- DX7: measure how long the checks of a contributor take, and name the smallest useful one.

## Decided: do not revive

| Decision | Why |
|---|---|
| No cost or latency budgets at run time, and no `easycat cost` | Removed on purpose. See [peripheral-observability-and-cost.md](../archive/peripheral-observability-and-cost.md). |
| No speech-to-speech models | EasyCat is a chain of STT, agent and TTS. See [architecture.md](../../docs/architecture.md). |
| No Prometheus endpoint | OpenTelemetry can feed Prometheus. See [observability.md](../../docs/observability.md). |
| No `easycat run`, `dev`, `test`, `login`, `deploy` or `update`, and no CLI plugins | See the end of [peripheral-backlog.md](../archive/peripheral-backlog.md). |
