"""Composable online tick features for a future intraday stream.

The engine is pure arithmetic over the ticks it is given. A snapshot is a
plain dict, so a replay can restore it and continue from the same state.
"""

from typing import Any

from ._numbers import exact_keys, require_finite, require_int
from .online_spread import RelativeSpread
from .online_vol import OnlineVolatility
from .welford import WelfordStandardizer

# Same headroom the live loop uses. A price below the floor or at the ceiling
# squares into a non-finite EMA, and a later tick cannot unwind that.
_MIN_PRICE = 1e-9
_MAX_PRICE = 1e12

_ENGINE_KEYS = (
    "alpha",
    "ddof",
    "volatility",
    "spread",
    "return_standardizer",
    "spread_standardizer",
)


def _require_quote(name: str, value: object) -> float:
    number = require_finite(name, value)
    if not (_MIN_PRICE <= number < _MAX_PRICE):
        raise ValueError(f"{name} must be inside [{_MIN_PRICE:g}, {_MAX_PRICE:g})")
    return number


class OnlineFeatureEngine:
    """Relative spread, EMA volatility, and return / spread z-scores on one tick."""

    def __init__(self, alpha: float = 0.05, ddof: int = 0):
        ddof_val = require_int("ddof", ddof, minimum=0)
        self.volatility = OnlineVolatility(alpha)
        self.spread = RelativeSpread()
        self.return_standardizer = WelfordStandardizer(ddof_val)
        self.spread_standardizer = WelfordStandardizer(ddof_val)

    @property
    def alpha(self) -> float:
        return self.volatility.alpha

    @property
    def ddof(self) -> int:
        return self.return_standardizer.ddof

    def update_tick(
        self,
        price: float,
        bid: float | None = None,
        ask: float | None = None,
    ) -> dict[str, float]:
        """Fold one tick into the running features.

        ``bid`` and ``ask`` are both omitted or both present. The first price
        only seeds the return; it is not an observation in the return z-score.
        A refused tick raises ValueError and leaves every accumulator as it was.
        """
        price_val = _require_quote("price", price)
        if (bid is None) ^ (ask is None):
            raise ValueError("bid and ask must be provided together")
        bid_val: float | None = None
        ask_val: float | None = None
        if bid is not None and ask is not None:
            bid_val = _require_quote("bid", bid)
            ask_val = _require_quote("ask", ask)
            if ask_val < bid_val:
                raise ValueError("ask is below bid")

        previous = self.volatility.last_price if self.volatility.initialized else None
        volatility = self.volatility.update(price_val)
        if previous is None:
            simple_return = 0.0
            return_z = 0.0
        else:
            simple_return = (price_val - previous) / previous
            return_z = self.return_standardizer.update(simple_return)

        if bid_val is None or ask_val is None:
            spread = self.spread.spread
            if self.spread_standardizer.count == 0:
                spread_z = 0.0
            else:
                spread_z = self.spread_standardizer.zscore(spread)
        else:
            spread = self.spread.update(bid_val, ask_val)
            spread_z = self.spread_standardizer.update(spread)

        return {
            "volatility": float(volatility),
            "return": float(simple_return),
            "return_z": float(return_z),
            "spread": float(spread),
            "spread_z": float(spread_z),
        }

    def snapshot(self) -> dict[str, Any]:
        """Return a checkpoint of every accumulator."""

        return {
            "alpha": float(self.alpha),
            "ddof": int(self.ddof),
            "volatility": self.volatility.snapshot(),
            "spread": self.spread.snapshot(),
            "return_standardizer": self.return_standardizer.snapshot(),
            "spread_standardizer": self.spread_standardizer.snapshot(),
        }

    def restore(self, snapshot: object) -> None:
        """Load ``snapshot``. A bad checkpoint leaves this engine unchanged."""

        mapping = exact_keys(snapshot, _ENGINE_KEYS, "engine snapshot")
        alpha = require_finite("alpha", mapping["alpha"])
        ddof = require_int("ddof", mapping["ddof"], minimum=0)
        if alpha != self.alpha or ddof != self.ddof:
            raise ValueError("snapshot alpha and ddof must match this engine")
        saved = self.snapshot()
        try:
            self.volatility.restore(mapping["volatility"])
            self.spread.restore(mapping["spread"])
            self.return_standardizer.restore(mapping["return_standardizer"])
            self.spread_standardizer.restore(mapping["spread_standardizer"])
        except Exception:
            self.volatility.restore(saved["volatility"])
            self.spread.restore(saved["spread"])
            self.return_standardizer.restore(saved["return_standardizer"])
            self.spread_standardizer.restore(saved["spread_standardizer"])
            raise

    def reset(self) -> None:
        """Clear every accumulator. ``alpha`` and ``ddof`` stay put."""

        self.volatility.reset()
        self.spread.reset()
        self.return_standardizer.reset()
        self.spread_standardizer.reset()
