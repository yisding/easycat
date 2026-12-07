"""Regression tests for ``RetryStrategy.get_delay`` overflow with integer config (#1389).

``get_delay`` caps an overflowing exponential backoff at ``max_delay_s``: it
catches the ``OverflowError`` that float ``**`` raises and replaces a
non-finite product with the cap. Integer config values pass validation
(``is_finite_number`` accepts ``int``), but integer ``**`` never overflows. It
builds an arbitrarily large ``int``, and the ``math.isfinite`` guard then
raises ``OverflowError`` while converting it to a float. The cap never applies
and the error escapes to the caller.
"""

from __future__ import annotations

import pytest

from easycat.telephony.retry import RetryStrategy, RetryStrategyConfig

_NUMBER = "+15550100"

_INT_OVERFLOW_XFAIL = pytest.mark.xfail(
    strict=True,
    raises=OverflowError,
    reason=(
        "get_delay computes the backoff in int arithmetic when base_delay_s and "
        "backoff_factor are ints; math.isfinite() then raises OverflowError "
        "instead of the delay being capped at max_delay_s"
    ),
)


def _strategy(**overrides: object) -> RetryStrategy:
    fields: dict[str, object] = {
        "max_retries": 5,
        "sms_fallback_after": 5,
        "max_delay_s": 10.0,
        "jitter_fraction": 0.0,
    }
    fields.update(overrides)
    return RetryStrategy(RetryStrategyConfig(**fields))  # type: ignore[arg-type]


def test_float_backoff_overflow_caps_at_max_delay() -> None:
    """Control: the float form of the same policy is capped today."""
    strategy = _strategy(base_delay_s=1.0, backoff_factor=1e308)
    for _ in range(3):
        strategy.record_attempt(_NUMBER, "no_answer")

    assert strategy.get_delay(_NUMBER) == 10.0


@_INT_OVERFLOW_XFAIL
def test_int_backoff_overflow_caps_at_max_delay() -> None:
    """The int form (``10**308`` passes validation) must be capped as well."""
    strategy = _strategy(base_delay_s=1, backoff_factor=10**308)
    for _ in range(3):
        strategy.record_attempt(_NUMBER, "no_answer")

    assert strategy.get_delay(_NUMBER) == 10.0


@_INT_OVERFLOW_XFAIL
def test_plain_int_policy_caps_after_many_attempts() -> None:
    """``base_delay_s=60, backoff_factor=2`` must stay capped at any attempt count.

    With the default ``max_retries=3``, ``record_attempt`` keeps counting after
    the state is exhausted, so a dialer that keeps recording failures for one
    number reaches ``2 ** 1024`` and the int product no longer fits in a float.
    """
    strategy = _strategy(
        max_retries=3,
        sms_fallback_after=2,
        base_delay_s=60,
        backoff_factor=2,
        max_delay_s=3600,
    )
    for _ in range(1100):
        strategy.record_attempt(_NUMBER, "no_answer")

    assert strategy.get_state(_NUMBER).exhausted
    assert strategy.get_delay(_NUMBER) == 3600


def test_plain_int_policy_below_float_range_is_capped() -> None:
    """Control: the same int policy works while the product fits in a float."""
    strategy = _strategy(
        max_retries=5000,
        sms_fallback_after=5000,
        base_delay_s=60,
        backoff_factor=2,
        max_delay_s=3600,
    )
    for _ in range(100):
        strategy.record_attempt(_NUMBER, "no_answer")

    assert strategy.get_delay(_NUMBER) == 3600
