"""An OpenTelemetry that a test can look into, or none at all."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from easycat._internal import telemetry
from tests.observability._observability_helpers import _FakeMeter, _FakeTracer


def _forget_everything() -> None:
    telemetry._COUNTERS.clear()
    telemetry._HISTOGRAMS.clear()
    telemetry._GAUGES.clear()
    telemetry._GAUGE_VALUES.clear()
    telemetry._ACTIVE_SESSIONS = 0


@pytest.fixture(autouse=True)
def _no_opentelemetry(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Start each test without a tracer or meter, whether the package is installed or not."""
    monkeypatch.setattr(telemetry, "_get_tracer", lambda: None)
    monkeypatch.setattr(telemetry, "_get_meter", lambda: None)
    _forget_everything()
    yield
    _forget_everything()


@pytest.fixture
def tracer(_no_opentelemetry: None, monkeypatch: pytest.MonkeyPatch) -> _FakeTracer:
    fake = _FakeTracer()
    monkeypatch.setattr(telemetry, "_get_tracer", lambda: fake)
    return fake


@pytest.fixture
def meter(_no_opentelemetry: None, monkeypatch: pytest.MonkeyPatch) -> _FakeMeter:
    fake = _FakeMeter()
    monkeypatch.setattr(telemetry, "_get_meter", lambda: fake)
    monkeypatch.setattr(telemetry, "_make_observation", lambda value, attrs: (value, attrs))
    return fake
