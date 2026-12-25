"""Driver handling shared by the lifecycle scenario suites."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable
from typing import Any, ClassVar, TypeVar

import pytest

from easycat.testing.contracts import ContractSuite

_ObservationT = TypeVar("_ObservationT")


class ScenarioSuite(ContractSuite):
    """A contract suite whose scenarios run against a fresh driver each time."""

    # Names the matrix in skip messages, e.g. ``"bridge lifecycle"``.
    scenario_matrix: ClassVar[str]
    driver_factory: ClassVar[Callable[[], Any] | None] = None
    applicable_scenarios: ClassVar[frozenset[Any]]

    @classmethod
    def build_driver(cls) -> Any:
        factory = inspect.getattr_static(cls, "driver_factory", None)
        if factory is None:
            pytest.fail(
                f"{cls.__name__} must set `driver_factory` to a zero-argument callable",
                pytrace=False,
            )
        if isinstance(factory, staticmethod | classmethod):
            assert cls.driver_factory is not None
            return cls.driver_factory()
        return factory()

    def _require_scenario(self, scenario: str) -> None:
        if scenario not in self.applicable_scenarios:
            pytest.skip(f"{self.scenario_matrix} matrix marks {scenario} not applicable")

    async def _observe(
        self,
        awaitable: Awaitable[_ObservationT],
        *,
        scenario: str,
    ) -> _ObservationT:
        try:
            async with asyncio.timeout(self.event_timeout):
                return await awaitable
        except TimeoutError:
            pytest.fail(
                f"{scenario} did not complete within {self.event_timeout}s",
                pytrace=False,
            )
