"""Close-time fill port for one shadow session (64-04 Task 1).

Bridges ``ShadowRunner.close`` to the pure intraday model. This module owns the clock and the
evidence fetch. It does not talk to a broker, a VM or NSE. The symbol on the recorded intent is
the only NSE symbol used at close: a missing ``nse_symbol`` is an input error, never a lookup.

The fetch window is the pinned ``IntradayScenarioSet``. Same day uses ``earliest_fetch`` and
``latest_fetch``. A schedule that sets ``next_day_fetch`` uses that object's window and rule on
the next session date. A clock outside the pinned window is INCONCLUSIVE and does not fetch.

CAS class comes from ``resolve_broker`` for the exact session date and the manifest procedure
version. There is no carry-forward and no ``resolve_symbol``. k=1, k=2 and k=3 run in one
``simulate_intraday`` call per symbol-day. Only the k=3 filled or partial quantity is marked for
booking. With no pinned charge schedule the booked amount stays the zero placeholder. When a
``ChargeSchedule`` set is supplied, the booked total is the Phase 60 contract-note estimate for
that k=3 fill, and the six preview-mapped components travel with it. A missing schedule is never
priced from a guess.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from costs.charges import ContractNoteEstimate, price_trade_day
from costs.contract_note import PREVIEW_ORDER_LINE_MAP
from costs.core import IST, CostModelError, InputError, Side, TradeFill, require_text
from costs.fills import BandUnavailable, PriceBand, TickSize
from costs.schedule import ChargeSchedule, PricingBasis, ScheduleSet
from costs.intraday_fills import (
    SAME_DAY_FETCH_RULE,
    BhavcopyDay,
    IntradayAttempt,
    IntradayAttemptResult,
    IntradayEvidence,
    IntradayOutcome,
    IntradayScenarioSet,
    SessionFacts,
    assess_day,
    no_evidence_results,
    simulate_intraday,
)
from costs.intraday_fills import (
    EVIDENCE_FETCHED_BEFORE_CLOSE,
    EVIDENCE_FETCHED_TOO_LATE,
)
from pilot_data.cas_snapshots import IciciPin, resolve_broker

DAY_EXPIRY = "day_expiry"
INCONCLUSIVE_NO_FILL = "inconclusive_no_fill_assumed"
_BOOKABLE = frozenset({"FILLED", "PARTIAL"})
_NO_EVIDENCE_REASON = "route_unavailable"


@dataclass(frozen=True)
class CloseAttempt:
    """One decided intent, as the evidence recorded it. ``nse_symbol`` is not resolved here."""

    intent_id: str
    symbol: str
    nse_symbol: str | None
    side: str
    quantity: int
    limit_price: Decimal
    submitted_at: datetime
    isin: str
    series: str
    stock_code: str
    session_date: date


@dataclass(frozen=True)
class ScenarioView:
    k_ticks: int
    scenario_id: str
    outcome: str
    reason: str
    filled_quantity: int
    fill_price: Decimal | None


@dataclass(frozen=True)
class CloseFill:
    """What close should book or release for one intent. Booking uses the k=3 quantity only."""

    intent_id: str
    outcome: str
    reason: str
    quantity: Decimal | None
    price: Decimal | None
    charges: Decimal | None
    schedule_sha256: str
    scenario_set_sha256: str
    result_hash: str | None
    evidence_fetch_rule: str | None
    book: bool
    release_reason: str | None
    scenarios: tuple[ScenarioView, ...]
    cas_class: str | None = None
    cas_sub_reason: str | None = None
    cas_detail: str | None = None
    snapshot_date: str | None = None
    snapshot_sha256: str | None = None
    index_sha256: str | None = None
    procedure_version: int | None = None
    spec_sha256: str | None = None
    impl_sha256: str | None = None
    u24_status: str | None = None
    icici_snapshot_date: str | None = None
    icici_snapshot_sha256: str | None = None
    icici_row_sha256: str | None = None
    volume_ratio: Decimal | None = None
    breeze_close: Decimal | None = None
    components: tuple[tuple[str, Decimal], ...] = ()


EvidenceFetcher = Callable[[CloseAttempt], IntradayEvidence | None]
TickFor = Callable[[CloseAttempt], TickSize]
BandFor = Callable[[CloseAttempt], PriceBand | BandUnavailable]
BhavcopyFor = Callable[[CloseAttempt, IntradayEvidence], BhavcopyDay | None]
NextSessionFor = Callable[[date], date | None]


def fetch_window(
    now: datetime,
    session_date: date,
    schedule: IntradayScenarioSet,
    next_session: date | None,
) -> tuple[str | None, str | None]:
    """Return ``(inconclusive code, fetch rule)`` from the pinned schedule and the clock.

    Times come from ``schedule.earliest_fetch``, ``schedule.latest_fetch`` and, when set,
    ``schedule.next_day_fetch``. Nothing here is a clock constant.
    """

    if now.tzinfo is None or now.utcoffset() is None:
        raise InputError("close clock must be timezone-aware")
    local = now.astimezone(IST)
    fetch_day, fetch_time = local.date(), local.time()
    if fetch_day < session_date:
        return EVIDENCE_FETCHED_BEFORE_CLOSE, None
    if fetch_day == session_date:
        if fetch_time < schedule.earliest_fetch:
            return EVIDENCE_FETCHED_BEFORE_CLOSE, None
        if fetch_time > schedule.latest_fetch:
            return EVIDENCE_FETCHED_TOO_LATE, None
        return None, SAME_DAY_FETCH_RULE
    window = schedule.next_day_fetch
    if (
        window is not None
        and next_session is not None
        and next_session > session_date
        and fetch_day == next_session
        and window.window_start <= fetch_time <= window.window_end
    ):
        return None, window.rule
    return EVIDENCE_FETCHED_TOO_LATE, None


class IntradayFillPort:
    """The fill source ``ShadowRunner.close`` uses when a batch close is configured.

    ``fill`` is refused. Close goes through ``close_attempts`` so one symbol-day is one
    ``simulate_intraday`` call.
    """

    def __init__(
        self,
        *,
        schedule: IntradayScenarioSet,
        clock: Callable[[], datetime],
        fetcher: EvidenceFetcher,
        cas_root: Path,
        tick_for: TickFor,
        band_for: BandFor,
        bhavcopy_for: BhavcopyFor,
        next_session_for: NextSessionFor,
        session_facts: SessionFacts | None = None,
        charge_schedules: ScheduleSet | None = None,
    ) -> None:
        self._schedule = schedule
        self._clock = clock
        self._fetcher = fetcher
        self._cas_root = cas_root
        self._tick_for = tick_for
        self._band_for = band_for
        self._bhavcopy_for = bhavcopy_for
        self._next_session_for = next_session_for
        self._session_facts = session_facts or SessionFacts(True, schedule.session_timing_version)
        self._charge_schedules = charge_schedules

    @property
    def charge_schedules(self) -> ScheduleSet | None:
        """The pinned charge-schedule set, when close was asked to price bookings."""

        return self._charge_schedules

    def fill(self, query: object) -> None:
        raise InputError("close uses close_attempts; the per-query fill path does not book")

    def close_attempts(
        self, attempts: Sequence[CloseAttempt], *, procedure_version: int
    ) -> tuple[CloseFill, ...]:
        if isinstance(procedure_version, bool) or not isinstance(procedure_version, int) or procedure_version < 1:
            raise InputError("procedure_version must be a positive int")
        self._require_symbols(attempts)
        if not attempts:
            return ()
        now = self._clock()
        grouped: dict[tuple[str, date], list[CloseAttempt]] = {}
        for attempt in attempts:
            grouped.setdefault((str(attempt.nse_symbol), attempt.session_date), []).append(attempt)
        built: dict[str, CloseFill] = {}
        for group in grouped.values():
            for fill in self._symbol_day(group, now, procedure_version):
                built[fill.intent_id] = fill
        return tuple(built[attempt.intent_id] for attempt in attempts)

    def _require_symbols(self, attempts: Sequence[CloseAttempt]) -> None:
        for attempt in attempts:
            symbol = attempt.nse_symbol
            if not isinstance(symbol, str) or not symbol.strip():
                raise InputError(
                    f"intent {attempt.intent_id} is missing nse_symbol; close does not resolve it"
                )

    def _symbol_day(
        self, group: Sequence[CloseAttempt], now: datetime, procedure_version: int
    ) -> tuple[CloseFill, ...]:
        first = group[0]
        identity = (first.isin, first.series, first.stock_code, first.nse_symbol, first.session_date)
        for attempt in group[1:]:
            if (attempt.isin, attempt.series, attempt.stock_code, attempt.nse_symbol, attempt.session_date) != identity:
                raise InputError(f"intent {attempt.intent_id} does not share its symbol-day identity")
        code, rule = fetch_window(
            now, first.session_date, self._schedule, self._next_session_for(first.session_date)
        )
        if code is not None:
            return tuple(self._unfetched(attempt, code, None) for attempt in group)
        evidence = self._fetcher(first)
        modelled = self._model(group)
        if evidence is None:
            results = no_evidence_results(modelled, self._schedule, reason=_NO_EVIDENCE_REASON)
            return tuple(self._from_result(result, rule) for result in results)
        verdict = resolve_broker(
            self._cas_root,
            first.session_date,
            procedure_version,
            first.stock_code,
            IciciPin.select(first.session_date),
        )
        day = assess_day(
            evidence,
            schedule=self._schedule,
            isin=first.isin,
            series=first.series,
            stock_code=first.stock_code,
            nse_symbol=str(first.nse_symbol),
            session_date=first.session_date,
            tick=modelled[0].tick,
            band=modelled[0].band,
            session=self._session_facts,
            cas_row=verdict,
            bhavcopy=self._bhavcopy_for(first, evidence),
        )
        results = simulate_intraday(day, modelled, self._schedule)
        breeze = _last_bar_close(evidence)
        group_charges = self._group_bookable_charges(results)
        return tuple(
            self._from_result(
                result,
                rule,
                breeze_close=breeze,
                override_charges=group_charges.get(result.intent_id),
            )
            for result in results
        )

    def _model(self, group: Sequence[CloseAttempt]) -> tuple[IntradayAttempt, ...]:
        schedule_hash = self._schedule.schedule_hash
        built: list[IntradayAttempt] = []
        tick: TickSize | None = None
        band: PriceBand | BandUnavailable | None = None
        for attempt in group:
            side = _side(attempt.side)
            this_tick = self._tick_for(attempt)
            this_band = self._band_for(attempt)
            if tick is None:
                tick, band = this_tick, this_band
            elif this_tick != tick or this_band != band:
                raise InputError(f"intent {attempt.intent_id} pins a different tick or band")
            built.append(
                IntradayAttempt(
                    attempt.intent_id,
                    attempt.isin,
                    attempt.series,
                    attempt.stock_code,
                    str(attempt.nse_symbol),
                    attempt.session_date,
                    side,
                    attempt.quantity,
                    attempt.limit_price,
                    this_tick,
                    this_band,
                    attempt.submitted_at,
                    schedule_hash,
                )
            )
        return tuple(built)

    def _unfetched(self, attempt: CloseAttempt, code: str, rule: str | None) -> CloseFill:
        digest = self._schedule.schedule_hash
        return CloseFill(
            intent_id=attempt.intent_id,
            outcome="INCONCLUSIVE",
            reason=code,
            quantity=None,
            price=None,
            charges=None,
            schedule_sha256=digest,
            scenario_set_sha256=digest,
            result_hash=None,
            evidence_fetch_rule=rule,
            book=False,
            release_reason=INCONCLUSIVE_NO_FILL,
            scenarios=(),
        )

    def _from_result(
        self,
        result: IntradayAttemptResult,
        window_rule: str | None,
        breeze_close: Decimal | None = None,
        override_charges: tuple[Decimal, str, tuple[tuple[str, Decimal], ...]] | None = None,
    ) -> CloseFill:
        views = tuple(
            ScenarioView(
                fill.k_ticks,
                fill.scenario_id,
                fill.outcome.value if isinstance(fill.outcome, IntradayOutcome) else str(fill.outcome),
                fill.reason_code,
                fill.filled_quantity,
                fill.fill_price,
            )
            for fill in result.scenarios
        )
        k3 = next((view for view in views if view.k_ticks == 3), None)
        if k3 is None:
            raise InputError("schedule has no k=3 scenario; close will not book another k")
        inconclusive = result.inconclusive_code is not None or k3.outcome == "INCONCLUSIVE"
        bookable = (
            not inconclusive
            and k3.outcome in _BOOKABLE
            and k3.filled_quantity > 0
            and k3.fill_price is not None
        )
        if inconclusive:
            outcome, reason, release = "INCONCLUSIVE", str(result.inconclusive_code or k3.reason), INCONCLUSIVE_NO_FILL
            quantity = price = charges = None
        elif bookable:
            outcome, reason = k3.outcome, k3.reason
            quantity, price = Decimal(k3.filled_quantity), k3.fill_price
            priced = override_charges if override_charges is not None else self._priced_charges(
                result, k3.filled_quantity, k3.fill_price
            )
            if priced is None:
                charges, schedule_sha, components = Decimal("0"), result.schedule_hash, ()
            else:
                charges, schedule_sha, components = priced
            release = DAY_EXPIRY if k3.filled_quantity < result.requested_quantity else None
        else:
            outcome, reason, release = k3.outcome, k3.reason, DAY_EXPIRY
            quantity = price = charges = None
            schedule_sha, components = result.schedule_hash, ()
        icici = result.cas_icici_ref if isinstance(result.cas_icici_ref, dict) else None
        rule = result.evidence_fetch_rule or window_rule
        if not bookable:
            schedule_sha, components = result.schedule_hash, ()
        return CloseFill(
            intent_id=result.intent_id,
            outcome=outcome,
            reason=reason,
            quantity=quantity,
            price=price,
            charges=charges,
            schedule_sha256=schedule_sha,
            scenario_set_sha256=result.schedule_hash,
            result_hash=result.result_hash,
            evidence_fetch_rule=rule,
            book=bookable,
            release_reason=release,
            scenarios=views,
            cas_class=result.cas_class,
            cas_sub_reason=result.cas_sub_reason,
            cas_detail=result.cas_detail,
            snapshot_date=result.cas_snapshot_date,
            snapshot_sha256=result.cas_snapshot_sha256,
            index_sha256=result.cas_index_sha256,
            procedure_version=result.cas_procedure_version,
            spec_sha256=result.cas_spec_sha256,
            impl_sha256=result.cas_impl_sha256,
            u24_status=result.cas_u24_status,
            icici_snapshot_date=None if icici is None else icici.get("snapshot_date"),
            icici_snapshot_sha256=None if icici is None else icici.get("snapshot_sha256"),
            icici_row_sha256=None if icici is None else icici.get("row_sha256"),
            volume_ratio=result.volume_ratio,
            breeze_close=breeze_close,
            components=components,
        )

    def _group_bookable_charges(
        self, results: Sequence[IntradayAttemptResult]
    ) -> dict[str, tuple[Decimal, str, tuple[tuple[str, Decimal], ...]]]:
        """When one symbol-day has both BUY and SELL k=3 fills, price them as one intraday day."""

        if self._charge_schedules is None:
            return {}
        bookable: list[tuple[IntradayAttemptResult, int, Decimal, Side]] = []
        for result in results:
            k3 = next((fill for fill in result.scenarios if fill.k_ticks == 3), None)
            if k3 is None or result.inconclusive_code is not None:
                continue
            outcome = k3.outcome.value if isinstance(k3.outcome, IntradayOutcome) else str(k3.outcome)
            if outcome not in _BOOKABLE or k3.filled_quantity <= 0 or k3.fill_price is None:
                continue
            side = result.side if isinstance(result.side, Side) else _side(str(result.side))
            bookable.append((result, k3.filled_quantity, k3.fill_price, side))
        if len({side for *_rest, side in bookable}) < 2:
            return {}
        trade_date = bookable[0][0].session_date
        try:
            schedule = self._charge_schedules.for_date(trade_date)
            fills = tuple(
                TradeFill(
                    require_text(result.intent_id, "order_id"),
                    result.isin,
                    schedule.exchange,
                    side,
                    quantity,
                    price,
                    trade_date,
                )
                for result, quantity, price, side in bookable
            )
            estimate = price_close_group(fills, schedule)
        except (CostModelError, KeyError) as exc:
            raise InputError("close charge schedule could not price the symbol-day fills") from exc
        return _allocate_group_estimate(estimate, bookable)

    def _priced_charges(
        self, result: IntradayAttemptResult, quantity: int, price: Decimal
    ) -> tuple[Decimal, str, tuple[tuple[str, Decimal], ...]] | None:
        """Price one booked fill from the pinned schedule. No schedule keeps the zero placeholder."""

        if self._charge_schedules is None:
            return None
        side = result.side if isinstance(result.side, Side) else _side(str(result.side))
        try:
            schedule = self._charge_schedules.for_date(result.session_date)
            estimate = price_close_fill(
                order_id=result.intent_id,
                isin=result.isin,
                side=side,
                quantity=quantity,
                price=price,
                trade_date=result.session_date,
                schedule=schedule,
            )
        except (CostModelError, KeyError) as exc:
            raise InputError("close charge schedule could not price the booked fill") from exc
        return estimate.total, estimate.schedule_hash, component_amounts(estimate)


def _last_bar_close(evidence: IntradayEvidence) -> Decimal | None:
    """The last Breeze minute close, when the fetch returned bars. Missing stays missing."""

    if not evidence.bars:
        return None
    close = evidence.bars[-1].close
    if isinstance(close, Decimal) and close.is_finite() and close > 0:
        return close
    return None


def _side(value: str) -> Side:
    try:
        return Side(str(value).upper())
    except ValueError as exc:
        raise InputError(f"side {value!r} is not BUY or SELL") from exc


def price_close_fill(
    *,
    order_id: str,
    isin: str,
    side: Side,
    quantity: int,
    price: Decimal,
    trade_date: date,
    schedule: ChargeSchedule,
) -> ContractNoteEstimate:
    """One k=3 fill priced on the pinned schedule. The basis is that schedule's version."""

    fill = TradeFill(
        require_text(order_id, "order_id"),
        isin,
        schedule.exchange,
        side,
        quantity,
        price,
        trade_date,
    )
    return price_trade_day(
        (fill,),
        schedule,
        workspace=schedule.workspace,
        currency=schedule.currency,
        pricing_basis=PricingBasis.pinned(schedule.version),
    )


def price_close_group(fills: Sequence[TradeFill], schedule: ChargeSchedule) -> ContractNoteEstimate:
    """One symbol-day of k=3 fills priced together on the pinned schedule."""

    return price_trade_day(
        tuple(fills),
        schedule,
        workspace=schedule.workspace,
        currency=schedule.currency,
        pricing_basis=PricingBasis.pinned(schedule.version),
    )


def _allocate_shares(amount: Decimal, weights: Sequence[Decimal]) -> list[Decimal]:
    quantum = Decimal("0.01")
    total_weight = sum(weights, Decimal(0))
    if len(weights) == 1:
        return [amount]
    shares: list[Decimal] = []
    running = Decimal(0)
    for weight in weights[:-1]:
        part = Decimal(0) if total_weight == 0 else ((amount * weight) / total_weight).quantize(quantum, ROUND_HALF_UP)
        shares.append(part)
        running += part
    shares.append((amount - running).quantize(quantum, ROUND_HALF_UP))
    return shares


def _allocate_group_estimate(
    estimate: ContractNoteEstimate,
    bookable: Sequence[tuple[IntradayAttemptResult, int, Decimal, Side]],
) -> dict[str, tuple[Decimal, str, tuple[tuple[str, Decimal], ...]]]:
    brokerage = {item.order_id: item.amount for item in estimate.order_brokerage}
    weights = [Decimal(quantity) * price for _result, quantity, price, _side in bookable]
    per_field: dict[str, list[Decimal]] = {}
    for field, target in PREVIEW_ORDER_LINE_MAP.items():
        if field == "brokerage":
            per_field[field] = [brokerage.get(result.intent_id, Decimal("0")) for result, *_rest in bookable]
        else:
            per_field[field] = _allocate_shares(estimate.line(target), weights)
    extras = estimate.total - sum((sum(values, Decimal(0)) for values in per_field.values()), Decimal(0))
    extra_shares = _allocate_shares(extras, weights)
    allocated: dict[str, tuple[Decimal, str, tuple[tuple[str, Decimal], ...]]] = {}
    for index, (result, *_rest) in enumerate(bookable):
        components = tuple((field, per_field[field][index]) for field in PREVIEW_ORDER_LINE_MAP)
        total = sum((amount for _name, amount in components), Decimal(0)) + extra_shares[index]
        allocated[result.intent_id] = (total, estimate.schedule_hash, components)
    return allocated


def component_amounts(estimate: ContractNoteEstimate) -> tuple[tuple[str, Decimal], ...]:
    """The six preview-order names and the contract-note amounts they map to."""

    return tuple((field, estimate.line(target)) for field, target in PREVIEW_ORDER_LINE_MAP.items())
