"""64-04 Task 1: the close fills port. Synthetic bars and CAS files only. No broker, VM host or NSE."""

from __future__ import annotations

import ast
import threading
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import execution.ledger as ledger_module
import shadow_india.runner as runner_module
import test_shadow_india_runner as rt
from cas_testkit import (
    D,
    D_PREV,
    ISIN_REL,
    ProcedureLogFile,
    calendar_for,
    ingest_icici,
    make_world,
    nse_row,
    write_snapshot,
)
from costs import cas_class
from costs.core import IST, InputError, Side, sha256_hex
from costs.schedule import load_schedule_set
from costs.fills import PriceBand, TickSize
from costs.intraday_fills import (
    BhavcopyDay,
    IntradayEvidence,
    IntradayScenarioSet,
    MinuteBar,
    NextDayFetch,
    load_intraday_scenarios,
    simulate_intraday,
)
from execution.ledger import simulated_booking_id
from pilot_data import cas_snapshots
from shadow_india.evidence import RUN_CLASSES, EvidenceStore
from shadow_india.fills_port import CloseAttempt, IntradayFillPort, component_amounts, price_close_fill
from test_gateway_orders_routes import MetadataFake
from test_shadow_india_runner import (
    ISINS,
    S,
    holdings,
    instrument_of,
    intents_of,
    own,
    premark,
    set_closes,
)

SCHEDULE = load_intraday_scenarios()
ROOT = Path(__file__).resolve().parents[2]
PORT_PATH = ROOT / "backend" / "shadow_india" / "fills_port.py"
NEXT = date(2026, 10, 7)
FETCH_AT = datetime(2026, 10, 6, 16, 0, tzinfo=IST)
RESERVATION = datetime(2026, 10, 22, 4, 15, tzinfo=timezone.utc)  # 09:45 IST, on the session date


class Crash(BaseException):
    """A kill between two close writes. Not an Exception, so the runner cannot swallow it."""


class FrozenLedger(datetime):
    stamp = RESERVATION

    @classmethod
    def now(cls, tz=None):
        if tz is None:
            return cls.stamp.replace(tzinfo=None)
        return cls.stamp.astimezone(tz)


def tick_of(value: str, session: date) -> TickSize:
    return TickSize(Decimal(value), date(2025, 4, 15), "test-explicit", sha256_hex("test-explicit"))


def band_of(session: date) -> PriceBand:
    return PriceBand("fixed", Decimal("1"), Decimal("100000"), session, "test-band", sha256_hex("test-band"))


def minute_bars(session: date, limit: Decimal, cross_volume: int) -> list[MinuteBar]:
    """A full 09:15-15:29 session. One 11:30 bar crosses every k; the rest sit on the limit."""

    low = limit - Decimal("1")
    moment = datetime.combine(session, time(9, 15), tzinfo=IST)
    end = datetime.combine(session, time(15, 29), tzinfo=IST)
    bars: list[MinuteBar] = []
    while moment <= end:
        label = moment.strftime("%Y-%m-%d %H:%M:00")
        crossing = moment.hour == 11 and moment.minute == 30
        bars.append(
            MinuteBar(
                label, limit, limit, low if crossing else limit, limit, cross_volume if crossing else 0
            )
        )
        moment += timedelta(minutes=1)
    return bars


def evidence_for(attempt: CloseAttempt, bars: list[MinuteBar], when: datetime) -> IntradayEvidence:
    return IntradayEvidence(
        stock_code=attempt.stock_code,
        session_date=attempt.session_date,
        interval="1minute",
        source_sha256=sha256_hex("synthetic-bars"),
        sha256_verified=True,
        fetched_at=when,
        route="intraday-bars",
        request_params=(("interval", "1minute"),),
        empty_flag=False,
        bars=tuple(bars),
        next_session_date=attempt.session_date + timedelta(days=1),
    )


def bhavcopy_for(attempt: CloseAttempt, evidence: IntradayEvidence) -> BhavcopyDay:
    window = [bar for bar in evidence.bars if "09:15" <= bar.label[11:16] <= "15:35"]
    return BhavcopyDay(
        attempt.isin,
        attempt.series,
        attempt.session_date,
        sum(bar.volume for bar in window) or 1,
        max(bar.high for bar in window),
        min(bar.low for bar in window),
    )


def attempt(
    *,
    intent_id: str = "intent-1",
    symbol: str = "BREEZE",
    nse_symbol: str | None = "NSESYM",
    session: date = date(2026, 10, 6),
    quantity: int = 20,
    limit: str = "400.00",
    side: str = "BUY",
    isin: str = ISIN_REL,
    stock_code: str = "RELIND",
    submitted: datetime | None = None,
) -> CloseAttempt:
    return CloseAttempt(
        intent_id=intent_id,
        symbol=symbol,
        nse_symbol=nse_symbol,
        side=side,
        quantity=quantity,
        limit_price=Decimal(limit),
        submitted_at=submitted or datetime.combine(session, time(10, 2, 30), tzinfo=IST),
        isin=isin,
        series="EQ",
        stock_code=stock_code,
        session_date=session,
    )


def make_port(
    tmp_path: Path,
    *,
    schedule: IntradayScenarioSet = SCHEDULE,
    clock: datetime,
    fetcher,
    session: date,
    root: Path | None = None,
    tick: str = "0.05",
    next_session: date | None = NEXT,
    calls: list | None = None,
) -> IntradayFillPort:
    def _fetch(item: CloseAttempt):
        if calls is not None:
            calls.append(item.nse_symbol)
        return fetcher(item)

    return IntradayFillPort(
        schedule=schedule,
        clock=lambda: clock,
        fetcher=_fetch,
        cas_root=root or (tmp_path / "cas-root"),
        tick_for=lambda _item: tick_of(tick, session),
        band_for=lambda _item: band_of(session),
        bhavcopy_for=bhavcopy_for,
        next_session_for=lambda _day: next_session,
    )


def cas_root_for(tmp_path: Path, monkeypatch: Any, day: date, stock_code: str, nse_symbol: str, isin: str) -> Path:
    """A temp procedure log and one same-date snapshot. The committed procedure file is not touched."""

    log = ProcedureLogFile(tmp_path / "nse_cas_procedure.json")
    monkeypatch.setattr(cas_class, "PROCEDURE_PATH", log.path)
    log.approve(1)
    root = tmp_path / "cas-root"
    path = write_snapshot(tmp_path / f"inbox-{day.isoformat()}", day, [nse_row(nse_symbol, "EQ", isin, "1")])
    cas_snapshots.import_snapshot(root, path, day, 1, calendar=calendar_for(tmp_path))
    ingest_icici(
        root, day, [__import__("pilot_data_testkit").master_row(1001, stock_code, "EQ", nse_symbol, "0.05", "10", isin, nse_symbol)]
    )
    return root


@pytest.fixture()
def shadow(tmp_path, monkeypatch):
    """One decide-capable world with the ledger clock pinned to the session morning."""

    import execution.service as service_module
    from test_shadow_india_admission import _FrozenDatetime

    class Frozen(_FrozenDatetime):
        @classmethod
        def now(cls, tz=None):
            current = rt.Clock.current.now if rt.Clock.current is not None else rt.NOW
            if tz is None:
                return current.astimezone(timezone.utc).replace(tzinfo=None)
            return current.astimezone(tz)

    monkeypatch.setattr(service_module, "datetime", Frozen)
    monkeypatch.setattr(ledger_module, "datetime", FrozenLedger)
    monkeypatch.setattr(
        runner_module, "latest_index_list", lambda store, name, *, fetched_by=None: SimpleNamespace(list_name=name)
    )
    monkeypatch.setattr(runner_module, "band_for_upcoming_session", lambda *a, **k: SimpleNamespace(status="fixed"))
    monkeypatch.setattr(runner_module, "previous_session", lambda calendar, session: rt.AS_OF)
    metadata = MetadataFake()
    metadata.body = b"blocked"
    threading.Thread(target=metadata.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    script = rt.Script()
    monkeypatch.setattr(runner_module, "evaluate_session", script)
    monkeypatch.setattr(runner_module, "held_names_quarantined", script.held_names_quarantined)
    vm = rt.Vm(tmp_path, metadata)
    world = rt.build_world(tmp_path, vm, script=script)
    script.result = rt.evaluated("AAA")
    try:
        yield world
    finally:
        world.ledger.close()
        if hasattr(world.inputs.store, "close"):
            world.inputs.store.close()
        metadata.shutdown()
        metadata.server_close()


def _install_port(world, tmp_path, monkeypatch, volume: int) -> None:
    world.decide()
    record = world.records("intent")[0]
    limit = Decimal(str(record["limit_price"]))
    divisor = Decimal("0.05") if limit % Decimal("0.05") == 0 else Decimal("0.01")
    bars = minute_bars(S, limit, volume)
    when = datetime.combine(S, time(16, 0), tzinfo=IST)
    instrument = instrument_of(world, record["symbol"])
    root = cas_root_for(tmp_path, monkeypatch, S, instrument.stock_code, str(record["nse_symbol"]), instrument.isin)

    def fetcher(item: CloseAttempt):
        return evidence_for(item, bars, when)

    world.ports.fills = IntradayFillPort(
        schedule=SCHEDULE,
        clock=lambda: when,
        fetcher=fetcher,
        cas_root=root,
        tick_for=lambda _item: tick_of(format(divisor, "f"), S),
        band_for=lambda _item: band_of(S),
        bhavcopy_for=bhavcopy_for,
        next_session_for=lambda _day: S + timedelta(days=1),
    )


def test_close_books_k3_quantity_and_keeps_k1_as_provenance(shadow, tmp_path, monkeypatch):
    _install_port(shadow, tmp_path, monkeypatch, volume=400)
    record = shadow.records("intent")[0]
    quantity = int(Decimal(str(record["quantity"])))
    assert quantity >= 2
    closed = shadow.runner.close(S)
    assert closed.outcome == "ok"
    result = shadow.records("fill_result")[0]
    k1 = Decimal(result["k1_filled_quantity"])
    k3 = Decimal(result["k3_filled_quantity"])
    assert k1 > k3 >= 1
    assert result["k3_outcome"] in {"FILLED", "PARTIAL"}
    bookings = shadow.ledger.simulated_bookings()
    assert len(bookings) == 1
    assert bookings[0].cumulative_quantity == k3
    assert bookings[0].cumulative_quantity != k1
    assert [outcome for _pid, outcome in closed.attempts] == ["booked"]
    assert shadow.records("booking_intent")[0]["scenario_set_sha256"] == SCHEDULE.schedule_hash


def test_close_window_from_pinned_schedule(tmp_path):
    """Moving latest_fetch moves the refusal. A port that kept 23:30 would still fetch at 16:30."""

    pinned = replace(SCHEDULE, latest_fetch=time(16, 0))
    session = date(2026, 10, 6)
    calls: list = []

    def fetcher(_item):
        return None

    def run(at: str):
        calls.clear()
        port = make_port(
            tmp_path, schedule=pinned, clock=datetime.combine(session, time.fromisoformat(at), tzinfo=IST),
            fetcher=fetcher, session=session, calls=calls,
        )
        return port.close_attempts([attempt(session=session)], procedure_version=1)[0]

    too_late = run("16:30")
    assert too_late.outcome == "INCONCLUSIVE" and too_late.reason == "evidence_fetched_too_late" and calls == []
    before = run("15:39")
    assert before.reason == "evidence_fetched_before_close" and calls == []
    inside = run("15:50")
    assert calls == ["NSESYM"] and inside.evidence_fetch_rule == "same_day"


def test_close_next_day_window_08_00_09_25(tmp_path):
    window = NextDayFetch("next_day_exception_v1", time(8, 0), time(9, 25), 1)
    pinned = replace(SCHEDULE, next_day_fetch=window)
    session = date(2026, 10, 6)
    nxt = date(2026, 10, 7)
    calls: list = []

    def fetcher(_item):
        return None

    def run(day: date, at: str, schedule: IntradayScenarioSet = pinned):
        calls.clear()
        port = make_port(
            tmp_path, schedule=schedule, clock=datetime.combine(day, time.fromisoformat(at), tzinfo=IST),
            fetcher=fetcher, session=session, next_session=nxt, calls=calls,
        )
        return port.close_attempts([attempt(session=session)], procedure_version=1)[0]

    opened = run(nxt, "08:00")
    assert calls == ["NSESYM"] and opened.evidence_fetch_rule == "next_day_exception_v1"
    edge = run(nxt, "09:25")
    assert calls == ["NSESYM"] and edge.evidence_fetch_rule == "next_day_exception_v1"
    early = run(nxt, "07:59")
    assert early.reason == "evidence_fetched_too_late" and calls == []
    late = run(nxt, "09:26")
    assert late.reason == "evidence_fetched_too_late" and calls == []
    # A hardcoded 08:00-09:25 would still allow 08:05 after the pin moves in.
    narrowed = replace(pinned, next_day_fetch=NextDayFetch("next_day_exception_v1", time(8, 10), time(9, 20), 1))
    moved = run(nxt, "08:05", narrowed)
    assert moved.reason == "evidence_fetched_too_late" and calls == []


def test_fills_port_nse_symbol_from_intent(tmp_path, monkeypatch):
    calls: list = []
    monkeypatch.setattr(cas_snapshots, "resolve_symbol", lambda *a, **k: (_ for _ in ()).throw(AssertionError("resolve_symbol")))
    port = make_port(
        tmp_path,
        clock=FETCH_AT,
        fetcher=lambda _item: None,
        session=date(2026, 10, 6),
        calls=calls,
    )
    seen = port.close_attempts(
        [attempt(symbol="BREEZE", nse_symbol="NSESYM")], procedure_version=1
    )
    assert calls == ["NSESYM"] and seen[0].intent_id == "intent-1"
    calls.clear()
    with pytest.raises(InputError, match="nse_symbol"):
        port.close_attempts([attempt(nse_symbol=None)], procedure_version=1)
    with pytest.raises(InputError, match="nse_symbol"):
        port.close_attempts([attempt(nse_symbol="  ")], procedure_version=1)
    assert calls == []
    tree = ast.parse(PORT_PATH.read_text())
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    attrs = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    assert "resolve_symbol" not in names | attrs
    assert "lookup_stock_code" not in names | attrs


def test_close_cas_from_same_date_snapshot(tmp_path, monkeypatch):
    world = make_world(tmp_path, monkeypatch, icici_days=(D,))
    world.import_(D)
    item = attempt(
        session=D, nse_symbol="RELIANCE", symbol="RELIND", stock_code="RELIND", isin=ISIN_REL,
        submitted=datetime.combine(D, time(10, 2, 30), tzinfo=IST),
    )
    bars = minute_bars(D, item.limit_price, 400)
    when = datetime.combine(D, time(16, 0), tzinfo=IST)
    calls: list[date] = []
    real = cas_snapshots.resolve_broker

    def spy(root, session_date, procedure_version, stock_code, pin):
        calls.append(session_date)
        assert pin.kind == "select" and pin.snapshot_date == D
        assert procedure_version == 1 and stock_code == "RELIND"
        return real(root, session_date, procedure_version, stock_code, pin)

    monkeypatch.setattr("shadow_india.fills_port.resolve_broker", spy)
    port = IntradayFillPort(
        schedule=SCHEDULE,
        clock=lambda: when,
        fetcher=lambda current: evidence_for(current, bars, when),
        cas_root=world.root,
        tick_for=lambda _item: tick_of("0.05", D),
        band_for=lambda _item: band_of(D),
        bhavcopy_for=bhavcopy_for,
        next_session_for=lambda _day: D + timedelta(days=1),
    )
    fill = port.close_attempts([item], procedure_version=1)[0]
    assert calls == [D]
    assert fill.cas_class == "cas"
    assert fill.snapshot_date == D.isoformat()
    assert fill.procedure_version == 1
    assert fill.snapshot_sha256 and fill.index_sha256 and fill.spec_sha256 and fill.impl_sha256
    assert fill.icici_snapshot_sha256 and fill.icici_row_sha256
    assert fill.u24_status
    assert fill.volume_ratio is not None


def test_close_cas_snapshot_missing_inconclusive(tmp_path, monkeypatch):
    world = make_world(tmp_path, monkeypatch, icici_days=(D_PREV, D))
    world.import_(D_PREV)  # the previous session is on disk; close must not carry it forward
    item = attempt(session=D, nse_symbol="RELIANCE", stock_code="RELIND", isin=ISIN_REL,
                   submitted=datetime.combine(D, time(10, 2, 30), tzinfo=IST))
    sibling = replace(item, intent_id="intent-2", submitted_at=item.submitted_at + timedelta(seconds=1))
    bars = minute_bars(D, item.limit_price, 400)
    when = datetime.combine(D, time(16, 0), tzinfo=IST)
    fetches: list[str] = []
    simulates: list[int] = []
    real_simulate = simulate_intraday

    def spy_simulate(day, attempts, schedule):
        simulates.append(len(attempts))
        return real_simulate(day, attempts, schedule)

    monkeypatch.setattr("shadow_india.fills_port.simulate_intraday", spy_simulate)
    port = IntradayFillPort(
        schedule=SCHEDULE,
        clock=lambda: when,
        fetcher=lambda current: fetches.append(current.nse_symbol) or evidence_for(current, bars, when),
        cas_root=world.root,
        tick_for=lambda _item: tick_of("0.05", D),
        band_for=lambda _item: band_of(D),
        bhavcopy_for=bhavcopy_for,
        next_session_for=lambda _day: D + timedelta(days=1),
    )
    fills = port.close_attempts([item, sibling], procedure_version=1)
    assert fetches == ["RELIANCE"] and simulates == [2]
    assert {fill.outcome for fill in fills} == {"INCONCLUSIVE"}
    assert {fill.reason for fill in fills} == {"session_scope_unknown"}
    assert {fill.cas_sub_reason for fill in fills} == {"snapshot_missing"}
    assert {fill.cas_class for fill in fills} == {None}
    assert all(fill.book is False for fill in fills)


def test_close_cas_stale_icici_mapping_identity_mismatch(tmp_path, monkeypatch):
    world = make_world(tmp_path, monkeypatch, icici_days=(D,))
    world.import_(D)
    # TATOLD is the stale ICICI row (TATAMOTORS). The live NSE row for that ISIN is TMPV.
    item = attempt(
        session=D, nse_symbol="TATAMOTORS", symbol="TATOLD", stock_code="TATOLD",
        isin="INE0TMP01000",  # replaced below with the fixture ISIN via the unresolved path
        submitted=datetime.combine(D, time(10, 2, 30), tzinfo=IST),
    )
    from cas_testkit import ISIN_TMPV

    item = replace(item, isin=ISIN_TMPV)
    bars = minute_bars(D, item.limit_price, 400)
    when = datetime.combine(D, time(16, 0), tzinfo=IST)
    monkeypatch.setattr(
        cas_snapshots, "resolve_symbol", lambda *a, **k: (_ for _ in ()).throw(AssertionError("resolve_symbol"))
    )
    port = IntradayFillPort(
        schedule=SCHEDULE,
        clock=lambda: when,
        fetcher=lambda current: evidence_for(current, bars, when),
        cas_root=world.root,
        tick_for=lambda _item: tick_of("0.05", D),
        band_for=lambda _item: band_of(D),
        bhavcopy_for=bhavcopy_for,
        next_session_for=lambda _day: D + timedelta(days=1),
    )
    fill = port.close_attempts([item], procedure_version=1)[0]
    assert fill.book is False
    assert fill.outcome == "INCONCLUSIVE" and fill.reason == "session_scope_unknown"
    assert fill.cas_sub_reason == "identity_mismatch"
    assert fill.cas_class is None


def test_close_cas_uses_manifest_procedure_version(tmp_path, monkeypatch):
    world = make_world(tmp_path, monkeypatch, icici_days=(D,))
    world.import_(D)
    world.log.approve(2)  # a newer approved version; close must still pass the manifest's version
    item = attempt(
        session=D, nse_symbol="RELIANCE", stock_code="RELIND", isin=ISIN_REL,
        submitted=datetime.combine(D, time(10, 2, 30), tzinfo=IST),
    )
    bars = minute_bars(D, item.limit_price, 400)
    when = datetime.combine(D, time(16, 0), tzinfo=IST)
    seen: list[int] = []
    real = cas_snapshots.resolve_broker

    def spy(root, session_date, procedure_version, stock_code, pin):
        seen.append(procedure_version)
        return real(root, session_date, procedure_version, stock_code, pin)

    monkeypatch.setattr("shadow_india.fills_port.resolve_broker", spy)
    port = IntradayFillPort(
        schedule=SCHEDULE,
        clock=lambda: when,
        fetcher=lambda current: evidence_for(current, bars, when),
        cas_root=world.root,
        tick_for=lambda _item: tick_of("0.05", D),
        band_for=lambda _item: band_of(D),
        bhavcopy_for=bhavcopy_for,
        next_session_for=lambda _day: D + timedelta(days=1),
    )
    first = port.close_attempts([item], procedure_version=1)[0]
    second = port.close_attempts([item], procedure_version=2)[0]
    assert seen == [1, 2]
    assert first.procedure_version == 1 and first.cas_class == "cas"
    assert second.procedure_version == 2
    assert second.cas_class is None  # version 2 has no index; close does not reuse version 1


def test_inconclusive_exit_released_obligation_open(shadow, tmp_path, monkeypatch):
    own(shadow, "AAA", 160)
    premark(shadow)
    set_closes(shadow, AAA="85")
    shadow.script.result = rt.evaluated("BBB", entries=False)
    held = holdings(shadow)["AAA"]
    when = datetime.combine(S, time(16, 0), tzinfo=IST)
    shadow.ports.fills = IntradayFillPort(
        schedule=SCHEDULE,
        clock=lambda: when,
        fetcher=lambda _item: None,
        cas_root=tmp_path / "empty-cas",
        tick_for=lambda _item: tick_of("0.05", S),
        band_for=lambda _item: band_of(S),
        bhavcopy_for=bhavcopy_for,
        next_session_for=lambda _day: S + timedelta(days=1),
    )
    shadow.decide()
    sells = intents_of(shadow, "SELL")
    assert len(sells) == 1 and sells[0]["leg"] == "exit"
    closed = shadow.runner.close(S)
    assert closed.outcome == "ok"
    assert holdings(shadow)["AAA"] == held
    assert shadow.ledger.simulated_bookings() == [] or all(
        booking.proposal_id != sells[0]["intent_id"] for booking in shadow.ledger.simulated_bookings()
    )
    assert shadow.ledger.get_order(sells[0]["intent_id"]).state == "EXPIRED"
    latch = shadow.latch.load()
    assert ISINS["AAA"] in latch.stops
    assert ISINS["AAA"] in latch.open_exits
    assert any(r["kind"] == "attempt_inconclusive" and r["intent_id"] == sells[0]["intent_id"] for r in shadow.evidence.records())
    plan = shadow.runner.portfolio.exit_proposals(S + timedelta(days=1))
    assert any(proposal.isin == ISINS["AAA"] for proposal in plan.proposals)


def _crash_world(shadow, tmp_path, monkeypatch):
    _install_port(shadow, tmp_path, monkeypatch, volume=1_000_000)
    return shadow


def test_sl8_crash_before_booking_intent_does_not_invent_a_booking(shadow, tmp_path, monkeypatch):
    world = _crash_world(shadow, tmp_path, monkeypatch)
    real = world.evidence.append

    def append(kind, payload):
        if kind == "booking_intent":
            raise Crash("before booking_intent")
        return real(kind, payload)

    monkeypatch.setattr(world.evidence, "append", append)
    with pytest.raises(Crash):
        world.runner.close(S)
    assert world.ledger.simulated_bookings() == []
    monkeypatch.setattr(world.evidence, "append", real)
    again = world.rebuild()
    closed = again.runner.close(S)
    assert closed.outcome == "ok"
    assert again.ledger.simulated_bookings() == []
    assert again.records("booking_done") == []
    again.ledger.close()


def test_sl8_crash_after_booking_intent_rebooks(shadow, tmp_path, monkeypatch):
    world = _crash_world(shadow, tmp_path, monkeypatch)
    real = world.evidence.append

    def append(kind, payload):
        out = real(kind, payload)
        if kind == "booking_intent":
            raise Crash("after booking_intent")
        return out

    monkeypatch.setattr(world.evidence, "append", append)
    with pytest.raises(Crash):
        world.runner.close(S)
    assert world.records("booking_intent") and world.ledger.simulated_bookings() == []
    monkeypatch.setattr(world.evidence, "append", real)
    again = world.rebuild()
    closed = again.runner.close(S)
    assert closed.outcome == "ok"
    assert len(again.ledger.simulated_bookings()) == 1
    assert len(again.records("booking_done")) == 1
    again.ledger.close()


def test_sl8_crash_after_ledger_commit_adopts(shadow, tmp_path, monkeypatch):
    world = _crash_world(shadow, tmp_path, monkeypatch)
    real = world.ledger.book_simulated_fill

    def book(*args, **kwargs):
        real(*args, **kwargs)
        raise Crash("after the ledger commit")

    monkeypatch.setattr(world.ledger, "book_simulated_fill", book)
    with pytest.raises(Crash):
        world.runner.close(S)
    assert len(world.ledger.simulated_bookings()) == 1 and world.records("booking_done") == []
    monkeypatch.setattr(world.ledger, "book_simulated_fill", real)
    again = world.rebuild()
    closed = again.runner.close(S)
    assert closed.outcome == "ok"
    assert len(again.records("booking_done")) == 1
    assert len(again.ledger.simulated_bookings()) == 1
    again.ledger.close()


def test_sl8_ledger_booking_without_intent_aborts(shadow):
    shadow.decide()
    record = shadow.records("intent")[0]
    scenario = "b" * 64
    booking_id = simulated_booking_id("att-orphan", scenario)
    shadow.ledger.book_simulated_fill(
        booking_id,
        record["intent_id"],
        Decimal("1"),
        Decimal(str(record["limit_price"])),
        Decimal("0"),
        "a" * 64,
        scenario,
        "att-orphan",
    )
    closed = shadow.runner.close(S)
    assert closed.outcome == "aborted"
    assert any("ledger_booking_without_intent" in str(row) for row in shadow.records("abort"))


def test_offline_exercise_is_a_run_class_and_old_fill_results_still_validate(tmp_path):
    assert "offline_exercise" in RUN_CLASSES
    store = EvidenceStore.create(
        tmp_path / "exercise",
        run_id="exercise-run",
        run_class="offline_exercise",
        session_id="s-20261022",
        hashes={"tick_sha256": "ab" * 32},
    )
    assert store.manifest.run_class == "offline_exercise"
    store.append(
        "fill_result",
        {
            "intent_id": "intent-1",
            "attempt_id": "att-1",
            "outcome": "INCONCLUSIVE",
            "reason": "no_post_submission_evidence",
        },
    )
    assert store.records()[-1]["outcome"] == "INCONCLUSIVE"


def test_price_close_fill_uses_the_pinned_charge_schedule():
    day = date(2026, 10, 6)
    schedule = load_schedule_set().for_date(day)
    estimate = price_close_fill(
        order_id="intent-1",
        isin=ISIN_REL,
        side=Side.BUY,
        quantity=20,
        price=Decimal("400.00"),
        trade_date=day,
        schedule=schedule,
    )
    amounts = dict(component_amounts(estimate))
    assert set(amounts) == {
        "brokerage", "exchange_turnover_charges", "sebi_charges", "stt", "stamp_duty", "gst",
    }
    assert estimate.total > 0
    assert estimate.schedule_hash == schedule.schedule_hash
    assert all(amount >= 0 for amount in amounts.values())


def test_close_with_a_charge_schedule_books_the_contract_note(tmp_path, monkeypatch):
    world = make_world(tmp_path, monkeypatch, icici_days=(D,))
    world.import_(D)
    item = attempt(
        session=D, nse_symbol="RELIANCE", symbol="RELIND", stock_code="RELIND", isin=ISIN_REL,
        submitted=datetime.combine(D, time(10, 2, 30), tzinfo=IST),
    )
    bars = minute_bars(D, item.limit_price, 400)
    when = datetime.combine(D, time(16, 0), tzinfo=IST)
    schedules = load_schedule_set()

    def build(*, priced: bool) -> IntradayFillPort:
        return IntradayFillPort(
            schedule=SCHEDULE,
            clock=lambda: when,
            fetcher=lambda current: evidence_for(current, bars, when),
            cas_root=world.root,
            tick_for=lambda _item: tick_of("0.05", D),
            band_for=lambda _item: band_of(D),
            bhavcopy_for=bhavcopy_for,
            next_session_for=lambda _day: D + timedelta(days=1),
            charge_schedules=schedules if priced else None,
        )

    plain = build(priced=False).close_attempts([item], procedure_version=1)[0]
    priced = build(priced=True).close_attempts([item], procedure_version=1)[0]
    assert plain.book and priced.book
    assert plain.charges == Decimal("0") and plain.components == ()
    assert plain.schedule_sha256 == plain.scenario_set_sha256 == SCHEDULE.schedule_hash
    estimate = price_close_fill(
        order_id=item.intent_id,
        isin=item.isin,
        side=Side.BUY,
        quantity=int(priced.quantity),
        price=priced.price,
        trade_date=item.session_date,
        schedule=schedules.for_date(item.session_date),
    )
    assert priced.charges == estimate.total
    assert priced.schedule_sha256 == estimate.schedule_hash
    assert priced.scenario_set_sha256 == SCHEDULE.schedule_hash
    assert dict(priced.components) == dict(component_amounts(estimate))


def test_close_with_same_day_buy_and_sell_uses_intraday_classification(tmp_path, monkeypatch):
    from costs.core import TradeFill
    from shadow_india.fills_port import price_close_group

    world = make_world(tmp_path, monkeypatch, icici_days=(D,))
    world.import_(D)
    buy = attempt(
        intent_id="intent-buy", side="BUY", quantity=20, limit="400.00",
        session=D, nse_symbol="RELIANCE", symbol="RELIND", stock_code="RELIND", isin=ISIN_REL,
        submitted=datetime.combine(D, time(10, 2, 30), tzinfo=IST),
    )
    sell = attempt(
        intent_id="intent-sell", side="SELL", quantity=20, limit="400.00",
        session=D, nse_symbol="RELIANCE", symbol="RELIND", stock_code="RELIND", isin=ISIN_REL,
        submitted=datetime.combine(D, time(10, 3, 0), tzinfo=IST),
    )
    bars = [
        replace(bar, high=bar.high + Decimal("1")) if "11:30" in bar.label else bar
        for bar in minute_bars(D, buy.limit_price, 50000)
    ]
    when = datetime.combine(D, time(16, 0), tzinfo=IST)
    schedules = load_schedule_set()
    port = IntradayFillPort(
        schedule=SCHEDULE,
        clock=lambda: when,
        fetcher=lambda current: evidence_for(current, bars, when),
        cas_root=world.root,
        tick_for=lambda _item: tick_of("0.05", D),
        band_for=lambda _item: band_of(D),
        bhavcopy_for=bhavcopy_for,
        next_session_for=lambda _day: D + timedelta(days=1),
        charge_schedules=schedules,
    )
    filled_buy, filled_sell = port.close_attempts([buy, sell], procedure_version=1)
    assert filled_buy.book and filled_sell.book
    schedule = schedules.for_date(D)
    expected = price_close_group(
        (
            TradeFill(buy.intent_id, buy.isin, schedule.exchange, Side.BUY, int(filled_buy.quantity), filled_buy.price, D),
            TradeFill(sell.intent_id, sell.isin, schedule.exchange, Side.SELL, int(filled_sell.quantity), filled_sell.price, D),
        ),
        schedule,
    )
    assert filled_buy.charges + filled_sell.charges == expected.total
    delivery_only = (
        price_close_fill(
            order_id=buy.intent_id, isin=buy.isin, side=Side.BUY, quantity=int(filled_buy.quantity),
            price=filled_buy.price, trade_date=D, schedule=schedule,
        ).total
        + price_close_fill(
            order_id=sell.intent_id, isin=sell.isin, side=Side.SELL, quantity=int(filled_sell.quantity),
            price=filled_sell.price, trade_date=D, schedule=schedule,
        ).total
    )
    assert expected.total < delivery_only
