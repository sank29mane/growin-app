import math
import numbers

import numpy as np
from numba import njit

from ._numbers import exact_keys, require_finite

_SNAPSHOT_KEYS = ("alpha", "last_price", "var", "vol", "initialized")


@njit(fastmath=True, cache=True)
def update_vol_jit(price: float, last_price: float, var: float, alpha: float) -> tuple[float, float, float]:
    """
    JIT-compiled update step for Exponential Moving Average (EMA) of squared returns.

    Parameters:
        price: Current price tick
        last_price: Previous price tick
        var: Current variance state (EMA of squared returns)
        alpha: Smoothing factor

    Returns:
        tuple: (new_last_price, new_var, volatility)
    """
    if last_price == 0.0:
        return price, 0.0, 0.0
    ret = (price - last_price) / last_price
    new_var = alpha * (ret * ret) + (1.0 - alpha) * var
    return price, new_var, np.sqrt(new_var)


# Pre-compile the JIT function to prevent compilation latency on the first tick
_ = update_vol_jit(100.0, 99.0, 0.0001, 0.05)


class OnlineVolatility:
    """
    Tracks real-time volatility using an Exponential Moving Average (EMA) of squared returns.
    Computations are delegated to a JIT-compiled Numba function for sub-microsecond latency.
    """

    def __init__(self, alpha: float):
        if isinstance(alpha, bool) or not isinstance(alpha, numbers.Real):
            raise ValueError("alpha must be a real number")
        alpha_val = float(alpha)
        if not math.isfinite(alpha_val) or not (0.0 < alpha_val <= 1.0):
            raise ValueError("alpha must be in the range (0.0, 1.0]")
        self.alpha = alpha_val
        self.last_price = 0.0
        self.var = 0.0
        self.vol = 0.0
        self.initialized = False

    def update(self, price: float) -> float:
        """
        Updates the internal state with a new price tick.

        Non-finite and non-positive prices raise ValueError and leave the EMA
        untouched. A tiny positive price is still accepted: the live loop's
        own floor is what refuses it, and that overflow is covered separately.

        Parameters:
            price: The current price tick

        Returns:
            float: The current volatility (standard deviation estimate)
        """
        price_val = require_finite("price", price)
        if price_val <= 0.0:
            raise ValueError("price must be positive")
        if not self.initialized:
            self.last_price = price_val
            self.initialized = True
            return 0.0

        last_price, var, vol = update_vol_jit(
            price_val, self.last_price, self.var, self.alpha
        )
        self.last_price = float(last_price)
        self.var = float(var)
        self.vol = float(vol)
        return self.vol

    def snapshot(self) -> dict[str, float | bool]:
        """Return the EMA state. The dict is safe to checkpoint."""

        return {
            "alpha": float(self.alpha),
            "last_price": float(self.last_price),
            "var": float(self.var),
            "vol": float(self.vol),
            "initialized": bool(self.initialized),
        }

    def restore(self, snapshot: object) -> None:
        """Replace the EMA state from ``snapshot``, or leave it unchanged."""

        mapping = exact_keys(snapshot, _SNAPSHOT_KEYS, "volatility snapshot")
        alpha = require_finite("alpha", mapping["alpha"])
        if alpha != self.alpha:
            raise ValueError("snapshot alpha does not match this tracker")
        initialized = mapping["initialized"]
        if not isinstance(initialized, bool):
            raise ValueError("initialized must be a bool")
        last_price = require_finite("last_price", mapping["last_price"])
        var = require_finite("var", mapping["var"])
        vol = require_finite("vol", mapping["vol"])
        if var < 0.0 or vol < 0.0:
            raise ValueError("variance and volatility must be non-negative")
        if initialized:
            if last_price <= 0.0:
                raise ValueError("an initialized tracker needs a positive last price")
        elif last_price != 0.0 or var != 0.0 or vol != 0.0:
            raise ValueError("an uninitialized tracker has zero state")
        self.last_price = last_price
        self.var = var
        self.vol = vol
        self.initialized = initialized

    def reset(self) -> None:
        """Clear the EMA. ``alpha`` stays as it was constructed."""

        self.last_price = 0.0
        self.var = 0.0
        self.vol = 0.0
        self.initialized = False
