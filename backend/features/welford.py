import numpy as np
from numba import njit

from ._numbers import exact_keys, require_finite, require_int

_SNAPSHOT_KEYS = ("ddof", "count", "mean", "M2")


@njit(fastmath=True, cache=True)
def welford_update_jit(x: float, count: int, mean: float, M2: float) -> tuple[int, float, float]:
    """
    Updates the running mean and sum of squared differences (M2) using Welford's algorithm.

    Parameters:
        x: New observation value
        count: Current number of observations
        mean: Current running mean
        M2: Running sum of squared differences from the mean

    Returns:
        tuple: (new_count, new_mean, new_M2)
    """
    count += 1
    delta = x - mean
    mean += delta / count
    delta2 = x - mean
    M2 += delta * delta2
    return count, mean, M2


@njit(fastmath=True, cache=True)
def welford_zscore_jit(x: float, count: int, mean: float, M2: float, ddof: int) -> float:
    """
    Computes the Z-score of value x based on current running statistics.

    Parameters:
        x: The value to normalize
        count: Running number of observations
        mean: Running mean
        M2: Running sum of squared differences from the mean
        ddof: Delta degrees of freedom (0 for population variance, 1 for sample variance)

    Returns:
        float: Z-score value (0.0 if standard deviation is zero)
    """
    if count < 1:
        return 0.0
    div = count - ddof
    if div <= 0:
        return 0.0
    var = M2 / div
    if var <= 1e-12:
        return 0.0
    std = np.sqrt(var)
    return (x - mean) / std


@njit(fastmath=True, cache=True)
def welford_update_and_zscore_jit(x: float, count: int, mean: float, M2: float, ddof: int) -> tuple[int, float, float, float]:
    """
    Updates the running mean/variance and computes the Z-score in a single JIT pass.
    """
    count += 1
    delta = x - mean
    mean += delta / count
    delta2 = x - mean
    M2 += delta * delta2

    div = count - ddof
    if div <= 0:
        z = 0.0
    else:
        var = M2 / div
        if var <= 1e-12:
            z = 0.0
        else:
            std = np.sqrt(var)
            z = (x - mean) / std

    return count, mean, M2, z


# Pre-compile the JIT functions to avoid compilation latency on the first tick
_ = welford_update_jit(1.0, 0, 0.0, 0.0)
_ = welford_zscore_jit(1.0, 2, 1.0, 0.5, 0)
_ = welford_update_and_zscore_jit(1.0, 2, 1.0, 0.5, 0)


class WelfordStandardizer:
    """
    Online Z-score standardizer that maintains running mean and variance using Welford's algorithm.
    All high-frequency logic is JIT-compiled via Numba to execute in sub-microsecond time.
    """

    def __init__(self, ddof: int = 0):
        self.ddof = require_int("ddof", ddof, minimum=0)
        self.count = 0
        self.mean = 0.0
        self.M2 = 0.0

    def update(self, x: float) -> float:
        """
        Updates the running statistics with a new value and returns its Z-score.

        Non-finite observations raise ValueError and leave the accumulators
        unchanged. Zero and negative observations are valid.

        Parameters:
            x: The value to incorporate

        Returns:
            float: Updated Z-score
        """
        x_val = require_finite("x", x)
        count, mean, m2, z = welford_update_and_zscore_jit(
            x_val, self.count, self.mean, self.M2, self.ddof
        )
        self.count = int(count)
        self.mean = float(mean)
        self.M2 = float(m2)
        return float(z)

    def zscore(self, x: float) -> float:
        """
        Computes the Z-score for the given value based on current statistics without modifying the state.

        Parameters:
            x: The value to scale

        Returns:
            float: Z-score
        """
        x_val = require_finite("x", x)
        return float(welford_zscore_jit(x_val, self.count, self.mean, self.M2, self.ddof))

    def initialize_state(self, mean: float, variance: float, count: int = 10000) -> None:
        """
        Initializes the standardizer with pre-calculated statistics (e.g. from historical offline fitting).

        Parameters:
            mean: Precomputed mean
            variance: Precomputed variance
            count: Observation weight to assign to this initialization (default 10000)
        """
        mean_val = require_finite("mean", mean)
        variance_val = require_finite("variance", variance)
        if variance_val < 0.0:
            raise ValueError("variance must be non-negative")
        count_val = require_int("count", count, minimum=1)
        div = count_val - self.ddof
        m2 = variance_val * max(div, 1)
        self.count = count_val
        self.mean = mean_val
        self.M2 = m2

    def snapshot(self) -> dict[str, float | int]:
        """Return the running statistics. The dict is safe to checkpoint."""

        return {
            "ddof": int(self.ddof),
            "count": int(self.count),
            "mean": float(self.mean),
            "M2": float(self.M2),
        }

    def restore(self, snapshot: object) -> None:
        """Replace the running statistics from ``snapshot``, or leave them unchanged."""

        mapping = exact_keys(snapshot, _SNAPSHOT_KEYS, "welford snapshot")
        ddof = require_int("ddof", mapping["ddof"], minimum=0)
        if ddof != self.ddof:
            raise ValueError("snapshot ddof does not match this standardizer")
        count = require_int("count", mapping["count"], minimum=0)
        mean = require_finite("mean", mapping["mean"])
        m2 = require_finite("M2", mapping["M2"])
        if m2 < 0.0:
            raise ValueError("M2 must be non-negative")
        if count == 0 and (mean != 0.0 or m2 != 0.0):
            raise ValueError("an empty standardizer has zero state")
        self.count = count
        self.mean = mean
        self.M2 = m2

    def reset(self) -> None:
        """Clear the accumulators. ``ddof`` stays as it was constructed."""

        self.count = 0
        self.mean = 0.0
        self.M2 = 0.0

    @property
    def variance(self) -> float:
        """Returns the current running variance."""
        div = self.count - self.ddof
        if div <= 0:
            return 0.0
        return self.M2 / div

    @property
    def std(self) -> float:
        """Returns the current running standard deviation."""
        return np.sqrt(self.variance)
