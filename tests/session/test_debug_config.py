"""``DebugConfig`` refuses a value it cannot follow, and its defaults cost little."""

from __future__ import annotations

from typing import Any

import pytest

from easycat import DebugConfig
from easycat.errors import EasyConfigError


async def _asynchronous() -> bool:
    return True


class _AsynchronousPolicy:
    async def __call__(self) -> bool:
        return True


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"level": "loud"}, "Invalid debug='loud'"),
        ({"level": True}, "Invalid debug=True"),
        ({"level": False}, "Invalid debug=False"),
        *(
            ({"journal_capacity": value}, "journal_capacity must be a positive integer")
            for value in (0, -1, True, 1.5)
        ),
        ({"redaction": "everything"}, "Invalid redaction"),
        ({"retention": "forever"}, "Invalid retention"),
        ({"capture_audio": "yes"}, "capture_audio must be a bool"),
        ({"capture_audio": _asynchronous}, "must be synchronous"),
        ({"capture_audio": _AsynchronousPolicy()}, "must be synchronous"),
        ({"handler_error_policy": "strict"}, "Invalid handler_error_policy"),
        *(
            ({"slow_handler_threshold_s": value}, "must be non-negative and finite")
            for value in (-0.001, float("nan"), float("inf"), float("-inf"), True)
        ),
    ],
)
def test_a_wrong_value_is_refused(settings: dict[str, Any], message: str) -> None:
    with pytest.raises(EasyConfigError, match=message):
        DebugConfig(**settings)


def test_the_defaults_keep_the_disk_and_the_audio_loop_free() -> None:
    config = DebugConfig()

    assert (config.level, config.journal_capacity, config.redaction) == (
        "light",
        10_000,
        "secrets",
    )
    assert (config.slow_handler_threshold_s, config.handler_error_policy) == (0.005, "continue")
    # A record for every frame of the echo reference is too much, even for a full journal.
    assert DebugConfig(level="full").capture_aec_reference is False
