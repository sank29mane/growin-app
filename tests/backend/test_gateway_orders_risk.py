"""Session-end stop-exit alerts (Phase 63, #629 residual). Fakes and frozen clocks only."""

from __future__ import annotations

import json
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "gateway" / "vm") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway" / "vm"))

from gateway_vm.orders import risk  # noqa: E402
from gateway_vm.orders.limits import Limits, Trade  # noqa: E402

FIXTURES = ROOT / "tests" / "backend" / "fixtures" / "relay_orders"
LV = json.loads((FIXTURES / "limits_vectors.json").read_text(encoding="utf-8"))
LIMITS = Limits.from_fields(LV["limits"])
ISIN = "INE000A01012"
TABLE_2026 = frozenset(
    {
        date(2026, 1, 15),
        date(2026, 1, 26),
        date(2026, 3, 3),
        date(2026, 3, 26),
        date(2026, 3, 31),
        date(2026, 4, 3),
        date(2026, 4, 14),
        date(2026, 5, 1),
        date(2026, 5, 28),
        date(2026, 6, 26),
        date(2026, 9, 14),
        date(2026, 10, 2),
        date(2026, 10, 20),
        date(2026, 11, 10),
        date(2026, 11, 24),
        date(2026, 12, 25),
    }
)
MUHURAT = date(2026, 11, 8)


class Clock:
    def __init__(self, text: str) -> None:
        self.now = datetime.fromisoformat(text)

    def __call__(self) -> datetime:
        return self.now


class Port:
    def __init__(self) -> None:
        self.alerts: list[risk.StopExitAlert] = []

    def send(self, alert):
        self.alerts.append(alert)


def _stopped_state() -> risk.OrderState:
    state = risk.initial_state(LIMITS)
    risk.apply_trades(state, [Trade("b1", ISIN, "buy", 20, Decimal("500"), Decimal("0"))])
    risk.evaluate_session(state, LIMITS, date(2026, 10, 9), {ISIN: Decimal("440")})
    assert list(state.stops) == [ISIN]
    return state


def test_session_end_alerts_on_a_regular_trading_day_at_1530():
    """A regular weekday alerts at 15:30 IST and sends nothing at 15:29:59 IST."""
    early = Port()
    state = _stopped_state()
    assert (
        risk.session_end_check(
            state,
            Clock("2026-10-12T15:29:59+05:30"),
            early,
            holidays=TABLE_2026,
            special_sessions=frozenset({MUHURAT}),
        ).sent
        == ()
    )
    assert early.alerts == []
    assert state.alerts_sent == []

    port = Port()
    result = risk.session_end_check(
        state,
        Clock("2026-10-12T15:30:00+05:30"),
        port,
        holidays=TABLE_2026,
        special_sessions=frozenset({MUHURAT}),
    )
    assert len(result.sent) == 1
    assert (port.alerts[0].isin, port.alerts[0].session_date, port.alerts[0].quantity) == (
        ISIN,
        date(2026, 10, 12),
        20,
    )
    assert state.alerts_sent == [f"2026-10-12:{ISIN}"]
    assert list(state.stops) == [ISIN]


def test_session_end_alerts_safe_side_on_sunday_muhurat_and_next_regular_session():
    """Without session-end hours in the calendar, Sunday Muhurat alerts at 15:30 IST.

    Carry one OrderState across calls so deduplication and cross-day alerting are
    exercised on the real mutated state. A listed holiday still sends nothing.
    """
    state = _stopped_state()
    special = frozenset({MUHURAT})

    port = Port()
    first = risk.session_end_check(
        state,
        Clock("2026-11-08T15:30:00+05:30"),
        port,
        holidays=TABLE_2026,
        special_sessions=special,
    )
    assert len(first.sent) == 1
    assert (port.alerts[0].isin, port.alerts[0].session_date, port.alerts[0].quantity) == (
        ISIN,
        MUHURAT,
        20,
    )
    assert state.alerts_sent == [f"2026-11-08:{ISIN}"]
    assert list(state.stops) == [ISIN]

    duplicate = risk.session_end_check(
        state,
        Clock("2026-11-08T16:00:00+05:30"),
        port,
        holidays=TABLE_2026,
        special_sessions=special,
    )
    assert duplicate.sent == ()
    assert len(port.alerts) == 1
    assert state.alerts_sent == [f"2026-11-08:{ISIN}"]
    assert list(state.stops) == [ISIN]

    monday = Port()
    second = risk.session_end_check(
        state,
        Clock("2026-11-09T15:30:00+05:30"),
        monday,
        holidays=TABLE_2026,
        special_sessions=special,
    )
    assert len(second.sent) == 1
    assert (monday.alerts[0].isin, monday.alerts[0].session_date, monday.alerts[0].quantity) == (
        ISIN,
        date(2026, 11, 9),
        20,
    )
    assert state.alerts_sent == [f"2026-11-08:{ISIN}", f"2026-11-09:{ISIN}"]
    assert list(state.stops) == [ISIN]

    holiday = Port()
    assert (
        risk.session_end_check(
            state,
            Clock("2026-11-10T16:00:00+05:30"),
            holiday,
            holidays=TABLE_2026,
            special_sessions=special,
        ).sent
        == ()
    )
    assert holiday.alerts == []
    assert state.alerts_sent == [f"2026-11-08:{ISIN}", f"2026-11-09:{ISIN}"]
    assert list(state.stops) == [ISIN]


def test_session_end_alerts_safe_side_on_weekday_special_session():
    """A weekday special session (e.g. Friday 2027-10-29) alerts at 15:30 IST.

    Date-only calendars cannot tell whether the session ended earlier or also had
    regular hours, so skipping the date would silence alerts until Monday.
    """
    friday = date(2027, 10, 29)
    monday = date(2027, 11, 1)
    state = _stopped_state()
    special = frozenset({friday})

    port = Port()
    first = risk.session_end_check(
        state,
        Clock("2027-10-29T15:30:00+05:30"),
        port,
        holidays=frozenset(),
        special_sessions=special,
    )
    assert len(first.sent) == 1
    assert (port.alerts[0].isin, port.alerts[0].session_date, port.alerts[0].quantity) == (
        ISIN,
        friday,
        20,
    )
    assert state.alerts_sent == [f"2027-10-29:{ISIN}"]
    assert list(state.stops) == [ISIN]

    duplicate = risk.session_end_check(
        state,
        Clock("2027-10-29T16:00:00+05:30"),
        port,
        holidays=frozenset(),
        special_sessions=special,
    )
    assert duplicate.sent == ()
    assert len(port.alerts) == 1
    assert state.alerts_sent == [f"2027-10-29:{ISIN}"]
    assert list(state.stops) == [ISIN]

    next_port = Port()
    second = risk.session_end_check(
        state,
        Clock("2027-11-01T15:30:00+05:30"),
        next_port,
        holidays=frozenset(),
        special_sessions=special,
    )
    assert len(second.sent) == 1
    assert (next_port.alerts[0].isin, next_port.alerts[0].session_date, next_port.alerts[0].quantity) == (
        ISIN,
        monday,
        20,
    )
    assert state.alerts_sent == [f"2027-10-29:{ISIN}", f"2027-11-01:{ISIN}"]
    assert list(state.stops) == [ISIN]
