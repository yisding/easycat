"""Environment-setting parsers shared by the Twilio and Telnyx app settings."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from typing import TypeVar

_NumberT = TypeVar("_NumberT", int, float)


def settings_value(value: str | None) -> str:
    """Normalize env/settings values so blank secrets do not count as configured."""
    return (value or "").strip()


def _number_setting(
    env: Mapping[str, str],
    name: str,
    parse: Callable[[str], _NumberT],
    *,
    default: _NumberT,
    accept: Callable[[_NumberT], bool],
    requirement: str,
) -> _NumberT:
    """Parse ``env[name]``, using *default* when it is unset or blank."""
    raw = settings_value(env.get(name))
    try:
        value = parse(raw) if raw else default
    except ValueError:
        pass
    else:
        if accept(value):
            return value
    raise RuntimeError(f"{name} must be {requirement}")


def non_negative_float_setting(env: Mapping[str, str], name: str, *, default: float) -> float:
    return _number_setting(
        env,
        name,
        float,
        default=default,
        accept=lambda value: math.isfinite(value) and value >= 0,
        requirement="a non-negative number",
    )


def positive_float_setting(env: Mapping[str, str], name: str, *, default: float) -> float:
    return _number_setting(
        env,
        name,
        float,
        default=default,
        accept=lambda value: math.isfinite(value) and value > 0,
        requirement="a positive number",
    )


def positive_int_setting(env: Mapping[str, str], name: str, *, default: int) -> int:
    return _number_setting(
        env,
        name,
        int,
        default=default,
        accept=lambda value: value > 0,
        requirement="a positive integer",
    )
