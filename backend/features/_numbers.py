"""Finite-number checks for online feature state.

The Numba kernels are compiled with ``fastmath``, which assumes values are
finite. Callers check here, in Python, before a kernel runs, so NaN or
infinity never lands in an EMA or a Welford accumulator.
"""

import math
import numbers


def require_finite(name: str, value: object) -> float:
    """Return ``value`` as a finite float, or raise ``ValueError``."""

    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        raise ValueError(f"{name} must be a real number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def require_int(name: str, value: object, *, minimum: int | None = None) -> int:
    """Return ``value`` as an int, or raise ``ValueError``.

    Bool is rejected. ``True`` would otherwise become ``1``.
    """

    if isinstance(value, bool) or not isinstance(value, numbers.Integral):
        raise ValueError(f"{name} must be an integer")
    number = int(value)
    if minimum is not None and number < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return number


def require_mapping(value: object, name: str) -> dict:
    """Return ``value`` when it is a dict, or raise ``ValueError``."""

    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a dict")
    return value


def exact_keys(value: object, keys: tuple[str, ...], name: str) -> dict:
    """Return ``value`` when it is a dict with exactly ``keys``."""

    mapping = require_mapping(value, name)
    if set(mapping) != set(keys):
        raise ValueError(f"{name} must contain exactly {list(keys)}")
    return mapping
