"""Fakes of the parts of OpenTelemetry that EasyCat calls. They remember what they are given."""

from __future__ import annotations

from typing import Any


class _FakeSpan:
    def __enter__(self) -> None:
        pass

    def __exit__(self, *_exc: object) -> bool:
        return False


class _FakeTracer:
    def __init__(self) -> None:
        self.started: list[tuple[str, dict[str, Any]]] = []

    def start_as_current_span(self, name: str, attributes: dict[str, Any]) -> _FakeSpan:
        self.started.append((name, attributes))
        return _FakeSpan()


class _FakeCounter:
    def __init__(self) -> None:
        self.adds: list[tuple[float, dict[str, Any]]] = []

    def add(self, value: float, attributes: dict[str, Any]) -> None:
        self.adds.append((value, attributes))


class _FakeHistogram:
    def __init__(self) -> None:
        self.records: list[tuple[float, dict[str, Any]]] = []

    def record(self, value: float, attributes: dict[str, Any]) -> None:
        self.records.append((value, attributes))


class _FakeObservableGauge:
    def __init__(self, callbacks: list[Any]) -> None:
        self._callbacks = callbacks

    def collect(self) -> list[tuple[float, dict[str, Any]]]:
        return [value for callback in self._callbacks for value in callback(None)]


class _FakeMeter:
    def __init__(self) -> None:
        self.counters: dict[str, _FakeCounter] = {}
        self.histograms: dict[str, _FakeHistogram] = {}
        self.gauges: dict[str, _FakeObservableGauge] = {}

    def create_counter(self, name: str) -> _FakeCounter:
        self.counters[name] = _FakeCounter()
        return self.counters[name]

    def create_histogram(self, name: str) -> _FakeHistogram:
        self.histograms[name] = _FakeHistogram()
        return self.histograms[name]

    def create_observable_gauge(self, name: str, callbacks: list[Any]) -> _FakeObservableGauge:
        self.gauges[name] = _FakeObservableGauge(callbacks)
        return self.gauges[name]
