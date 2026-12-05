"""Online tick features: guards, Welford variance, and checkpoint parity."""

import json
import math

import pytest

from backend.features import OnlineFeatureEngine
from backend.features.online_spread import RelativeSpread, calculate_spread_jit
from backend.features.online_vol import OnlineVolatility, update_vol_jit
from backend.features.pipeline import OnlineFeatureEngine as EngineFromModule
from backend.features.welford import (
    WelfordStandardizer,
    welford_update_and_zscore_jit,
    welford_zscore_jit,
)

_SERIES = (2.0, 4.0, 4.0, 4.0, 5.0, 5.0, 7.0, 9.0)
_NON_FINITE = (float("nan"), float("inf"), float("-inf"))


def _spread_ref(bid: float, ask: float) -> float:
    mid = (ask + bid) / 2.0
    if mid == 0.0:
        return 0.0
    return (ask - bid) / mid


def _vol_ref(price: float, last_price: float, var: float, alpha: float) -> tuple[float, float, float]:
    if last_price == 0.0:
        return price, 0.0, 0.0
    ret = (price - last_price) / last_price
    new_var = alpha * (ret * ret) + (1.0 - alpha) * var
    return price, new_var, math.sqrt(new_var)


def _welford_ref(x: float, count: int, mean: float, m2: float, ddof: int) -> tuple[int, float, float, float]:
    count += 1
    delta = x - mean
    mean += delta / count
    m2 += delta * (x - mean)
    div = count - ddof
    if div <= 0:
        z = 0.0
    else:
        var = m2 / div
        z = 0.0 if var <= 1e-12 else (x - mean) / math.sqrt(var)
    return count, mean, m2, z


def _feed(engine: OnlineFeatureEngine, ticks: list[tuple]) -> list[dict[str, float]]:
    outputs = []
    for tick in ticks:
        price = tick[0]
        bid = tick[1] if len(tick) > 1 else None
        ask = tick[2] if len(tick) > 2 else None
        outputs.append(engine.update_tick(price, bid, ask))
    return outputs


def test_jit_kernels_match_the_plain_formulas():
    quotes = ((100.0, 100.02), (0.0, 0.0), (100.0, 100.0), (102.0, 100.0), (-1.0, 1.0))
    for bid, ask in quotes:
        assert calculate_spread_jit(bid, ask) == pytest.approx(_spread_ref(bid, ask))

    last, var = 0.0, 0.0
    ref_last, ref_var = 0.0, 0.0
    for price in (100.0, 110.0, 99.0, 99.0, 120.5):
        last, var, vol = update_vol_jit(price, last, var, 0.1)
        ref_last, ref_var, ref_vol = _vol_ref(price, ref_last, ref_var, 0.1)
        assert last == pytest.approx(ref_last)
        assert var == pytest.approx(ref_var)
        assert vol == pytest.approx(ref_vol)

    count, mean, m2 = 0, 0.0, 0.0
    ref_count, ref_mean, ref_m2 = 0, 0.0, 0.0
    for value in _SERIES:
        count, mean, m2, z = welford_update_and_zscore_jit(value, count, mean, m2, 0)
        ref_count, ref_mean, ref_m2, ref_z = _welford_ref(value, ref_count, ref_mean, ref_m2, 0)
        assert count == ref_count
        assert mean == pytest.approx(ref_mean)
        assert m2 == pytest.approx(ref_m2)
        assert z == pytest.approx(ref_z)
        assert welford_zscore_jit(value, count, mean, m2, 0) == pytest.approx(ref_z)

    sample_count, sample_mean, sample_m2 = 0, 0.0, 0.0
    ref_count, ref_mean, ref_m2 = 0, 0.0, 0.0
    for value in _SERIES:
        sample_count, sample_mean, sample_m2, z = welford_update_and_zscore_jit(
            value, sample_count, sample_mean, sample_m2, 1
        )
        ref_count, ref_mean, ref_m2, ref_z = _welford_ref(value, ref_count, ref_mean, ref_m2, 1)
        assert z == pytest.approx(ref_z)
        assert sample_mean == pytest.approx(ref_mean)


def test_welford_population_and_sample_variance_on_the_textbook_series():
    population = WelfordStandardizer(ddof=0)
    sample = WelfordStandardizer(ddof=1)
    pop_z = [population.update(value) for value in _SERIES]
    sample_z = [sample.update(value) for value in _SERIES]

    assert population.mean == pytest.approx(5.0)
    assert population.variance == pytest.approx(4.0)
    assert population.std == pytest.approx(2.0)
    assert pop_z[-1] == pytest.approx(2.0)

    sample_variance = 32.0 / 7.0
    assert sample.mean == pytest.approx(5.0)
    assert sample.variance == pytest.approx(sample_variance)
    assert sample.std == pytest.approx(math.sqrt(sample_variance))
    assert sample_z[-1] == pytest.approx(4.0 / math.sqrt(sample_variance))
    assert sample_z[0] == 0.0
    assert population.zscore(9.0) == pytest.approx(2.0)


def test_welford_treats_a_near_zero_variance_as_a_zero_zscore():
    flat = WelfordStandardizer(ddof=0)
    flat.initialize_state(mean=5.0, variance=1e-12, count=1000)
    assert flat.zscore(6.0) == 0.0

    wider = WelfordStandardizer(ddof=0)
    wider.initialize_state(mean=5.0, variance=2e-12, count=1000)
    assert wider.zscore(6.0) == pytest.approx(1.0 / math.sqrt(2e-12))


def test_negative_observations_are_valid_welford_inputs():
    standardizer = WelfordStandardizer(ddof=0)
    standardizer.update(-1.0)
    z = standardizer.update(1.0)
    assert standardizer.mean == pytest.approx(0.0)
    assert standardizer.variance == pytest.approx(1.0)
    assert z == pytest.approx(1.0)


def test_class_guards_reject_non_finite_input_without_moving_state():
    spread = RelativeSpread()
    assert spread.update(100.0, 102.0) == pytest.approx(2.0 / 101.0)
    assert spread.update(0.0, 0.0) == 0.0
    spread.update(100.0, 102.0)
    spread_state = spread.snapshot()

    volatility = OnlineVolatility(alpha=0.1)
    assert volatility.update(100.0) == 0.0
    assert volatility.update(110.0) == pytest.approx(math.sqrt(0.001))
    vol_state = volatility.snapshot()

    standardizer = WelfordStandardizer(ddof=0)
    standardizer.update(2.0)
    standardizer.update(4.0)
    welford_state = standardizer.snapshot()

    for bad in _NON_FINITE:
        with pytest.raises(ValueError):
            spread.update(bad, 102.0)
        with pytest.raises(ValueError):
            spread.update(100.0, bad)
        with pytest.raises(ValueError):
            volatility.update(bad)
        with pytest.raises(ValueError):
            standardizer.update(bad)
        with pytest.raises(ValueError):
            standardizer.zscore(bad)
        assert spread.snapshot() == spread_state
        assert volatility.snapshot() == vol_state
        assert standardizer.snapshot() == welford_state

    with pytest.raises(ValueError):
        spread.update(True, 102.0)
    with pytest.raises(ValueError):
        volatility.update(False)
    with pytest.raises(ValueError):
        standardizer.update(True)
    assert spread.snapshot() == spread_state
    assert volatility.snapshot() == vol_state
    assert standardizer.snapshot() == welford_state


def test_spread_rejects_inverted_and_one_sided_zero_quotes_without_clobbering_state():
    spread = RelativeSpread()
    spread.update(100.0, 102.0)
    kept = spread.snapshot()

    with pytest.raises(ValueError):
        spread.update(102.0, 100.0)
    with pytest.raises(ValueError):
        spread.update(0.0, 102.0)
    with pytest.raises(ValueError):
        spread.update(-1.0, 1.0)
    assert spread.snapshot() == kept
    # The kernel itself stays a pure formula, including the old zero-mid and crossed-book results.
    assert calculate_spread_jit(102.0, 100.0) == pytest.approx(_spread_ref(102.0, 100.0))
    assert calculate_spread_jit(-1.0, 1.0) == 0.0
    assert calculate_spread_jit(0.0, 0.0) == 0.0


def test_volatility_rejects_non_positive_prices_and_still_accepts_a_tiny_positive_one():
    volatility = OnlineVolatility(alpha=0.05)
    volatility.update(100.0)
    kept = volatility.snapshot()
    with pytest.raises(ValueError):
        volatility.update(0.0)
    with pytest.raises(ValueError):
        volatility.update(-3.0)
    assert volatility.snapshot() == kept

    # The class still takes a sub-floor price. The live loop, not this tracker, refuses it.
    seeded = OnlineVolatility(alpha=0.05)
    assert seeded.update(1e-200) == 0.0
    assert seeded.last_price == 1e-200
    assert seeded.initialized is True


def test_welford_initialization_rejects_a_bad_warm_start_without_clobbering_state():
    standardizer = WelfordStandardizer(ddof=0)
    standardizer.initialize_state(mean=10.0, variance=4.0, count=1000)
    assert standardizer.zscore(12.0) == pytest.approx(1.0)
    kept = standardizer.snapshot()

    with pytest.raises(ValueError):
        standardizer.initialize_state(mean=float("nan"), variance=4.0, count=1000)
    with pytest.raises(ValueError):
        standardizer.initialize_state(mean=1.0, variance=-1.0, count=1000)
    with pytest.raises(ValueError):
        standardizer.initialize_state(mean=1.0, variance=1.0, count=0)
    with pytest.raises(ValueError):
        standardizer.initialize_state(mean=1.0, variance=1.0, count=True)
    assert standardizer.snapshot() == kept
    assert standardizer.zscore(12.0) == pytest.approx(1.0)


def test_component_snapshot_reset_and_restore_round_trip():
    volatility = OnlineVolatility(alpha=0.1)
    spread = RelativeSpread()
    standardizer = WelfordStandardizer(ddof=1)
    volatility.update(100.0)
    volatility.update(110.0)
    spread.update(100.0, 101.0)
    standardizer.update(0.1)
    standardizer.update(-0.2)

    vol_snap = volatility.snapshot()
    spread_snap = spread.snapshot()
    welford_snap = standardizer.snapshot()
    volatility.reset()
    spread.reset()
    standardizer.reset()
    assert volatility.snapshot() == OnlineVolatility(alpha=0.1).snapshot()
    assert spread.snapshot() == {"spread": 0.0}
    assert standardizer.snapshot() == {"ddof": 1, "count": 0, "mean": 0.0, "M2": 0.0}
    assert standardizer.ddof == 1
    assert volatility.alpha == 0.1

    volatility.restore(vol_snap)
    spread.restore(spread_snap)
    standardizer.restore(welford_snap)
    assert volatility.snapshot() == vol_snap
    assert spread.snapshot() == spread_snap
    assert standardizer.snapshot() == welford_snap

    with pytest.raises(ValueError):
        volatility.restore({**vol_snap, "var": float("nan")})
    with pytest.raises(ValueError):
        spread.restore({"spread": -0.01})
    with pytest.raises(ValueError):
        standardizer.restore({**welford_snap, "M2": float("inf")})
    assert volatility.snapshot() == vol_snap
    assert spread.snapshot() == spread_snap
    assert standardizer.snapshot() == welford_snap


def test_engine_matches_the_component_formulas_for_population_and_sample():
    assert OnlineFeatureEngine is EngineFromModule
    ticks = (
        (100.0, 100.0, 102.0),
        (110.0, 100.0, 102.0),
        (99.0, 98.0, 100.0),
    )
    for ddof, expected_return_z in ((0, -1.0), (1, -0.1 / math.sqrt(0.02))):
        engine = OnlineFeatureEngine(alpha=0.1, ddof=ddof)
        first = engine.update_tick(*ticks[0])
        assert first["volatility"] == 0.0
        assert first["return"] == 0.0
        assert first["return_z"] == 0.0
        assert first["spread"] == pytest.approx(2.0 / 101.0)
        assert first["spread_z"] == 0.0
        assert engine.return_standardizer.count == 0
        assert engine.spread_standardizer.count == 1

        second = engine.update_tick(*ticks[1])
        assert second["volatility"] == pytest.approx(math.sqrt(0.001))
        assert second["return"] == pytest.approx(0.1)
        assert second["return_z"] == 0.0
        assert second["spread"] == pytest.approx(2.0 / 101.0)
        assert engine.return_standardizer.count == 1

        third = engine.update_tick(*ticks[2])
        assert third["volatility"] == pytest.approx(math.sqrt(0.0019))
        assert third["return"] == pytest.approx(-0.1)
        assert third["return_z"] == pytest.approx(expected_return_z)
        assert third["spread"] == pytest.approx(2.0 / 99.0)
        assert set(third) == {"volatility", "return", "return_z", "spread", "spread_z"}


def test_price_only_ticks_do_not_invent_a_spread_observation():
    engine = OnlineFeatureEngine(alpha=0.25, ddof=0)
    quoted = engine.update_tick(100.0, 99.0, 101.0)
    price_only = engine.update_tick(104.0)
    assert engine.spread_standardizer.count == 1
    assert price_only["spread"] == pytest.approx(quoted["spread"])
    assert price_only["spread_z"] == pytest.approx(quoted["spread_z"])
    assert price_only["return"] == pytest.approx(0.04)
    with pytest.raises(ValueError):
        engine.update_tick(100.0, bid=99.0)
    assert engine.spread_standardizer.count == 1


def test_a_locked_book_is_a_zero_spread_and_a_trade_may_sit_outside_it():
    engine = OnlineFeatureEngine(alpha=0.05)
    locked = engine.update_tick(100.0, 100.0, 100.0)
    assert locked["spread"] == 0.0
    outside = engine.update_tick(103.0, 100.0, 101.0)
    assert outside["spread"] == pytest.approx(1.0 / 100.5)
    assert outside["return"] == pytest.approx(0.03)


def test_engine_rejects_poison_ticks_and_the_next_good_tick_matches_a_clean_engine():
    ticks = [(100.0, 99.5, 100.5), (101.0, 100.4, 101.2), (99.0, 98.5, 99.4)]
    clean = OnlineFeatureEngine(alpha=0.2, ddof=1)
    probed = OnlineFeatureEngine(alpha=0.2, ddof=1)
    _feed(clean, ticks)
    _feed(probed, ticks)
    kept = probed.snapshot()

    bad_prices = _NON_FINITE + (0.0, -5.0, 1e-200, 1e12, True)
    for bad in bad_prices:
        with pytest.raises(ValueError):
            probed.update_tick(bad, 99.0, 101.0)
        with pytest.raises(ValueError):
            probed.update_tick(100.0, bad, 101.0)
        with pytest.raises(ValueError):
            probed.update_tick(100.0, 99.0, bad)
    with pytest.raises(ValueError):
        probed.update_tick(100.0, bid=101.0, ask=99.0)
    with pytest.raises(ValueError):
        probed.update_tick(100.0, bid=0.0, ask=0.0)
    assert probed.snapshot() == kept

    nxt = (102.0, 101.5, 102.5)
    assert probed.update_tick(*nxt) == clean.update_tick(*nxt)
    assert probed.snapshot() == clean.snapshot()


def test_the_floor_price_is_accepted_and_the_ceiling_is_not():
    engine = OnlineFeatureEngine(alpha=0.05)
    floor = 1e-9
    accepted = engine.update_tick(floor, floor, floor)
    assert accepted["volatility"] == 0.0
    assert accepted["spread"] == 0.0
    ceiling = float(math.nextafter(1e12, 0.0))
    engine.update_tick(ceiling, ceiling, ceiling)
    with pytest.raises(ValueError):
        engine.update_tick(1e12, 1e12, 1e12)
    assert engine.volatility.last_price == ceiling


def test_snapshot_reset_and_restore_replay_the_same_ticks():
    ticks = [
        (100.0, 99.0, 101.0),
        (100.5,),
        (99.25, 99.0, 99.5),
        (101.0, 100.0, 102.0),
    ]
    engine = OnlineFeatureEngine(alpha=0.05, ddof=0)
    twin = OnlineFeatureEngine(alpha=0.05, ddof=0)
    original = _feed(engine, ticks)
    assert _feed(twin, ticks) == original
    assert engine.snapshot() == twin.snapshot()

    saved = engine.snapshot()
    payload = json.loads(json.dumps(saved))
    engine.reset()
    assert engine.snapshot() == OnlineFeatureEngine(alpha=0.05, ddof=0).snapshot()
    assert _feed(engine, ticks) == original

    resumed = OnlineFeatureEngine(alpha=0.05, ddof=0)
    resumed.restore(payload)
    assert resumed.snapshot() == saved
    extra = (102.5, 102.0, 103.0)
    assert resumed.update_tick(*extra) == engine.update_tick(*extra)

    broken = json.loads(json.dumps(saved))
    broken["spread"]["spread"] = -1.0
    before = resumed.snapshot()
    with pytest.raises(ValueError):
        resumed.restore(broken)
    assert resumed.snapshot() == before
    with pytest.raises(ValueError):
        resumed.restore({**saved, "alpha": 0.9})
    assert resumed.snapshot() == before


def test_engine_math_does_not_import_a_clock_or_a_socket():
    import backend.features.pipeline as pipeline

    imported = set(pipeline.__dict__)
    for name in ("datetime", "time", "random", "socket", "http", "urllib"):
        assert name not in imported
