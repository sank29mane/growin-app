from numba import njit

from ._numbers import exact_keys, require_finite

_SNAPSHOT_KEYS = ("spread",)


@njit(fastmath=True, cache=True)
def calculate_spread_jit(bid: float, ask: float) -> float:
    """
    JIT-compiled calculation of relative bid-ask spread.

    Formula: (Ask - Bid) / MidPrice, where MidPrice = (Ask + Bid) / 2.0

    Parameters:
        bid: Current bid price
        ask: Current ask price

    Returns:
        float: Relative spread (0.0 if mid price is 0.0)
    """
    mid = (ask + bid) / 2.0
    if mid == 0.0:
        return 0.0
    return (ask - bid) / mid


# Pre-compile the JIT function to prevent compilation latency on the first tick
_ = calculate_spread_jit(100.0, 100.02)


class RelativeSpread:
    """
    Tracks and computes normalized bid-ask spread on a tick-by-tick basis.
    Delegates calculations to a JIT-compiled Numba function.
    """

    def __init__(self):
        self.spread = 0.0

    def update(self, bid: float, ask: float) -> float:
        """
        Updates state and returns relative spread.

        A zero bid together with a zero ask still returns 0.0, which is the
        kernel's zero-mid contract. Any other non-positive quote, a crossed
        book (ask below bid), or a non-finite quote raises ValueError and
        leaves the stored spread unchanged.

        Parameters:
            bid: Current bid price
            ask: Current ask price

        Returns:
            float: Relative spread
        """
        bid_val = require_finite("bid", bid)
        ask_val = require_finite("ask", ask)
        if bid_val < 0.0 or ask_val < 0.0:
            raise ValueError("bid and ask must be non-negative")
        if ask_val < bid_val:
            raise ValueError("ask is below bid")
        one_sided_zero = (bid_val == 0.0) ^ (ask_val == 0.0)
        if one_sided_zero:
            raise ValueError("bid and ask must both be positive, or both zero")
        self.spread = float(calculate_spread_jit(bid_val, ask_val))
        return self.spread

    def snapshot(self) -> dict[str, float]:
        """Return the stored spread. The dict is safe to checkpoint."""

        return {"spread": float(self.spread)}

    def restore(self, snapshot: object) -> None:
        """Replace the stored spread from ``snapshot``, or leave it unchanged."""

        mapping = exact_keys(snapshot, _SNAPSHOT_KEYS, "spread snapshot")
        spread = require_finite("spread", mapping["spread"])
        if spread < 0.0:
            raise ValueError("spread must be non-negative")
        self.spread = spread

    def reset(self) -> None:
        """Clear the stored spread back to 0.0."""

        self.spread = 0.0
