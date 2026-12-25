"""Telephony helpers used standalone (no live Twilio required).

``twilio_app.py`` wires several telephony helpers together inside a live
Media Streams session.  This example exercises the same helpers against a
plain ``EventBus`` with synthetic events so you can understand them in
isolation — useful when you are writing tests, debugging, or deciding
which helper you need.

Covered here:

  * ``DTMFAggregator`` — accumulates individual DTMF digits and emits a
    single ``DTMFAggregated`` event on terminator, max length, or idle
    timeout.
  * ``classify_greeting`` — tells an answering machine from a person by the
    words of the greeting.
  * ``IVRNavigator.classify_ivr_prompt`` / ``detect_human_after_ivr`` —
    pure text classifiers used by the navigator to decide whether an
    incoming STT transcript is an IVR prompt or a human greeting.

Setup:
  uv sync --group dev
  uv run python examples/telephony_helpers.py

This example does NOT need any API keys or network access.
"""

from __future__ import annotations

import asyncio

from easycat.events import DTMF, DTMFAggregated, EventBus
from easycat.telephony.dtmf import DTMFAggregator, DTMFAggregatorConfig
from easycat.telephony.ivr import classify_ivr_prompt, detect_human_after_ivr
from easycat.telephony.voicemail import classify_greeting


async def demo_dtmf() -> None:
    print("── DTMFAggregator ──")
    bus = EventBus()

    emitted: list[str] = []

    async def on_aggregated(event: DTMFAggregated) -> None:
        emitted.append(event.sequence)
        print(f"  aggregated: {event.sequence!r}")

    bus.subscribe(DTMFAggregated, on_aggregated)

    aggregator = DTMFAggregator(bus, DTMFAggregatorConfig(timeout_ms=150))
    aggregator.start()

    # Caller types "1234#" — the terminator forces immediate emission.
    for digit in "1234#":
        await bus.emit(DTMF(digit=digit))

    # Caller later types "42" and pauses — idle timeout emits after 150 ms.
    for digit in "42":
        await bus.emit(DTMF(digit=digit))
    await asyncio.sleep(0.25)

    aggregator.stop()
    expected = ["1234#", "42"]
    if emitted != expected:
        print(f"  FAIL: expected {expected}, got {emitted}")
    print(f"  sequences: {emitted}\n")


def demo_greetings() -> None:
    print("── Who answered? ──")

    for text in ["Hello?", "You've reached Alex. Please leave a message after the tone."]:
        print(f"  {text!r} -> {classify_greeting(text)}")
    print()


def demo_ivr_text_classifiers() -> None:
    print("── IVR text classifiers ──")

    samples = [
        "Press 1 for sales or press 2 for support.",
        "Hello, this is Alex from accounting. How can I help you?",
        "Please hold while we connect you to an agent.",
    ]
    for text in samples:
        is_ivr = classify_ivr_prompt(text)
        is_human = detect_human_after_ivr(text)
        print(f"  {text!r}\n    is_ivr_prompt={is_ivr}  human_after_ivr={is_human}")
    print()


async def main() -> None:
    await demo_dtmf()
    demo_greetings()
    demo_ivr_text_classifiers()


if __name__ == "__main__":
    asyncio.run(main())
