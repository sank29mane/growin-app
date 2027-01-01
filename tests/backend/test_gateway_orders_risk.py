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
    """A regular weekday at 15:30 IST still alerts. The special-session skip must not hide this."""
    port = Port()
    result = risk.session_end_check(
        _stopped_state(),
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
    early = Port()
    assert (
        risk.session_end_check(
            _stopped_state(),
            Clock("2026-10-12T15:29:59+05:30"),
            early,
            holidays=TABLE_2026,
            special_sessions=frozenset({MUHURAT}),
        ).sent
        == ()
    )
    assert early.alerts == []


def test_session_end_does_not_alert_on_a_special_session_at_1530():
    """Muhurat 2026-11-08 is closed to orders; 15:30 is before the evening session.

    The stop stays open, so the next regular session (Monday 2026-11-09) still alerts
    at 15:30. A listed holiday still sends nothing.
    """
    port = Port()
    special = frozenset({MUHURAT})
    assert (
        risk.session_end_check(
            _stopped_state(),
            Clock("2026-11-08T15:30:00+05:30"),
            port,
            holidays=TABLE_2026,
            special_sessions=special,
        ).sent
        == ()
    )
    assert (
        risk.session_end_check(
            _stopped_state(),
            Clock("2026-11-08T16:00:00+05:30"),
            port,
            holidays=TABLE_2026,
            special_sessions=special,
        ).sent
        == ()
    )
    assert port.alerts == []
    holiday = Port()
    assert (
        risk.session_end_check(
            _stopped_state(),
            Clock("2026-11-10T16:00:00+05:30"),
            holiday,
            holidays=TABLE_2026,
            special_sessions=special,
        ).sent
        == ()
    )
    monday = Port()
    result = risk.session_end_check(
        _stopped_state(),
        Clock("2026-11-09T15:30:00+05:30"),
        monday,
        holidays=TABLE_2026,
        special_sessions=special,
    )
    assert len(result.sent) == 1 and monday.alerts[0].session_date == date(2026, 11, 9)
    assert list(_stopped_state().stops) == [ISIN]


def test_session_end_skips_a_weekday_listed_as_a_special_session():
    """A weekday special is closed to orders, so 15:30 does not alert that day either."""
    thursday = date(2026, 11, 12)
    port = Port()
    assert (
        risk.session_end_check(
            _stopped_state(),
            Clock("2026-11-12T15:30:00+05:30"),
            port,
            holidays=TABLE_2026,
            special_sessions=frozenset({thursday}),
        ).sent
        == ()
    )
    assert port.alerts == []
    regular = Port()
    assert (
        len(
            risk.session_end_check(
                _stopped_state(),
                Clock("2026-11-12T15:30:00+05:30"),
                regular,
                holidays=TABLE_2026,
                special_sessions=frozenset(),
            ).sent
        )
        == 1
    )
