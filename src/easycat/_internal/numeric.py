"""Small numeric predicates and validators shared by public configuration boundaries."""

from __future__ import annotations

import math
from numbers import Real
from typing import TypeGuard


def is_finite_number(value: object) -> TypeGuard[int | float]:
    """Return whether *value* is a finite built-in number, excluding booleans.

    ``math.isfinite`` converts integers to C doubles and raises
    :class:`OverflowError` for arbitrarily large integers. Public validators
    should reject those inputs with their documented ``ValueError`` instead of
    leaking that implementation detail.
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def is_finite_real(value: object) -> TypeGuard[float]:
    """Return whether *value* is a finite real number, excluding booleans.

    The :class:`numbers.Real` counterpart of :func:`is_finite_number`, for
    validators that also accept ``Fraction`` or NumPy scalars. An integer too
    large for a C double is rejected instead of raising :class:`OverflowError`.
    """
    if isinstance(value, bool) or not isinstance(value, Real):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def require_positive_int(name: str, value: object) -> None:
    """Raise :class:`ValueError` unless *value* is an integer greater than zero."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")


def require_positive_number(name: str, value: object) -> None:
    """Raise :class:`ValueError` unless *value* is a finite number greater than zero."""
    if not is_finite_number(value) or value <= 0:
        raise ValueError(f"{name} must be a positive number")


def require_non_negative_int(name: str, value: object) -> None:
    """Raise :class:`ValueError` unless *value* is an integer of at least zero."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")


def require_non_negative_number(name: str, value: object) -> None:
    """Raise :class:`ValueError` unless *value* is a finite number of at least zero."""
    if not is_finite_number(value) or value < 0:
        raise ValueError(f"{name} must be a non-negative number")


def require_finite_positive_float(name: str, value: object) -> float:
    """Return *value* as a float, rejecting booleans and anything not finite and positive."""
    if not is_finite_number(value) or value <= 0:
        raise ValueError(f"{name} must be a finite positive number")
    return float(value)


def require_probability(name: str, value: object) -> float:
    """Return *value* as a float, raising :class:`ValueError` unless it is in 0..1."""
    if not is_finite_real(value):
        raise ValueError(f"{name} must be a number between 0 and 1")
    probability = float(value)
    if not 0 <= probability <= 1:
        raise ValueError(f"{name} must be between 0 and 1")
    return probability
