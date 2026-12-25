"""What the spans and metrics may contain: never who called or what was said."""

from __future__ import annotations

import pytest

from easycat._internal import telemetry
from tests.observability._observability_helpers import _FakeMeter, _FakeTracer


def test_a_span_has_its_name_and_attributes(tracer: _FakeTracer) -> None:
    attributes = {"easycat.provider": "openai", "easycat.surface": "agent"}

    with telemetry.span("easycat.agent.invoke", attributes):
        pass

    assert tracer.started == [("easycat.agent.invoke", attributes)]


def test_each_kind_of_metric_has_its_value_and_attributes(meter: _FakeMeter) -> None:
    timing = {"easycat.stage": "agent", "easycat.result": "pass"}
    telemetry.record_histogram("easycat.stage.latency", 0.25, timing)
    telemetry.increment_counter("easycat.turns.total", attributes={"easycat.transport": "local"})
    telemetry.observe_gauge("easycat.queue.depth", 2, {"easycat.stage": "transport"})

    assert meter.histograms["easycat.stage.latency"].records == [(0.25, timing)]
    assert meter.counters["easycat.turns.total"].adds == [(1, {"easycat.transport": "local"})]
    assert meter.gauges["easycat.queue.depth"].collect() == [(2, {"easycat.stage": "transport"})]


@pytest.mark.parametrize(
    "forbidden",
    ["session_id", "turn_id", "transcript", "provider_request_id", "phone_number"],
)
def test_forbidden_observability_attributes_fail(forbidden: str) -> None:
    with pytest.raises(ValueError, match=f"forbidden observability attribute: {forbidden}"):
        telemetry.sanitize_attributes({forbidden: "secret"})


@pytest.mark.parametrize(
    "forbidden",
    [
        "easycat.transcript",
        "user_prompt",
        "message_content",
        "raw_text",
        "request_body",
        "client_secret",
        "auth_token",
    ],
)
def test_substring_forbidden_attributes_fail(forbidden: str) -> None:
    with pytest.raises(ValueError, match=f"forbidden observability attribute: {forbidden}"):
        telemetry.sanitize_attributes({forbidden: "secret"})


def test_allowed_keys_checked_before_substring_guard() -> None:
    result = telemetry.sanitize_attributes({"easycat.surface": "tts"})
    assert result == {"easycat.surface": "tts"}


def test_forbidden_keys_checked_before_allow_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(telemetry, "LOW_CARDINALITY_ATTRIBUTE_KEYS", frozenset({"prompt"}))
    with pytest.raises(ValueError, match="forbidden observability attribute: prompt"):
        telemetry.sanitize_attributes({"prompt": "secret"})


def test_no_allowed_key_contains_a_forbidden_substring() -> None:
    for key in telemetry.LOW_CARDINALITY_ATTRIBUTE_KEYS:
        low = key.lower()
        assert not any(substring in low for substring in telemetry._FORBIDDEN_SUBSTRINGS), key
