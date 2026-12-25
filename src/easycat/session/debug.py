"""What a session records about itself, and what it does when a handler is slow or fails."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from easycat._internal.numeric import is_finite_number
from easycat.errors import EasyConfigError


@dataclass(frozen=True, kw_only=True)
class DebugConfig:
    """How much of a conversation is recorded, and where."""

    #: ``"off"`` records nothing, ``"light"`` records to memory, ``"full"`` to disk.
    level: Literal["off", "light", "full"] = "light"
    #: Where journals and artifacts go. ``None`` means ``EASYCAT_DATA_DIR``, or ``.easycat``.
    data_dir: str | Path | None = None
    #: How many records ``"light"`` keeps.
    journal_capacity: int = 10_000
    redaction: Literal["secrets", "pii"] = "secrets"
    #: What happens to old ``"full"`` journals, once there are too many of them or they take
    #: too much space.
    retention: Literal["archive", "delete"] = "archive"
    #: Whether to record audio. A callable is asked again for every chunk.
    capture_audio: bool | Callable[[], bool] = True
    #: Also record what the echo canceller hears from the bot.
    #: ``EASYCAT_CAPTURE_AEC_REFERENCE`` wins over this.
    capture_aec_reference: bool = False
    #: Write a bundle when the process dies. ``EASYCAT_EMERGENCY_EXPORT`` turns it on too.
    emergency_export: bool = False
    #: Warn when an event handler takes longer than this: the call waits for it. ``None``
    #: never warns.
    slow_handler_threshold_s: float | None = 0.005
    handler_error_policy: Literal["continue", "raise"] = "continue"

    def __post_init__(self) -> None:
        _one_of("debug", self.level, ("full", "light", "off"))
        threshold = self.slow_handler_threshold_s
        if threshold is not None and (not is_finite_number(threshold) or threshold < 0):
            raise EasyConfigError("slow_handler_threshold_s must be non-negative and finite")
        _one_of("handler_error_policy", self.handler_error_policy, ("continue", "raise"))
        capacity = self.journal_capacity
        if not isinstance(capacity, int) or isinstance(capacity, bool) or capacity <= 0:
            raise EasyConfigError("journal_capacity must be a positive integer")
        _one_of("redaction", self.redaction, ("pii", "secrets"))
        _one_of("retention", self.retention, ("archive", "delete"))
        self._check_capture_audio()

    def _check_capture_audio(self) -> None:
        policy: Any = self.capture_audio
        if isinstance(policy, bool):
            return
        if not callable(policy):
            raise EasyConfigError("capture_audio must be a bool or zero-argument callable")
        if any(inspect.iscoroutinefunction(call) for call in (policy, type(policy).__call__)):
            raise EasyConfigError("capture_audio predicate must be synchronous")


def _one_of(name: str, value: object, allowed: tuple[str, ...]) -> None:
    if not isinstance(value, str) or value not in allowed:
        raise EasyConfigError(f"Invalid {name}={value!r}. Must be one of {list(allowed)}.")
