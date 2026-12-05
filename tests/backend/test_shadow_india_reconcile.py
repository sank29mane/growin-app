"""Phase 64-04 Task 1: the D-30 monitor, the evidence-only close report, charges, and the mutation reading."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from costs.charges import ChargeLine, ContractNoteEstimate, OrderBrokerage, TurnoverBuckets
from costs.core import Side
from costs.schedule import PricingBasis
from shadow_india.evidence import IST, EvidenceStore
from shadow_india.policy import run_state
from shadow_india.reconcile import (
    AUTHORIZE_ABORT_TEXT,
    COST_SCHEDULE_DEFECT,
    NOT_VERIFIABLE,
    AuditFact,
    ReconciliationError,
    ReviewRefused,
    apply_monitor,
    classify_mutation,
    compare_charges,
    log_review,
    open_cost_schedule_defects,
    refusal_for_decide,
    simulated_cash_amounts,
    summary,
)
from shadow_india.report import D06_LABEL, AttemptRow, ShadowReport, build_report
from shadow_india.runner import DecideRefused, ShadowRunner

SHA = "ab" * 32
DETAIL = "snapshot file for the session date is absent"
DAY = date(2026, 10, 22)


def make_store(tmp_path, session_id: str = "s-20261001") -> EvidenceStore:
    return EvidenceStore.create(
        tmp_path, run_id="run1", run_class="plumbing", session_id=session_id, hashes={"strategy_sha256": SHA}
    )


def add_attempt(store: EvidenceStore, session: str, index: int, outcome: str, reason: str | None = None) -> str:
    intent_id = f"i-{index}"
    attempt_id = f"a-{index}"
    body = {"session_id": session, "intent_id": intent_id, "attempt_id": attempt_id, "outcome": outcome}
    if reason is not None:
        body["reason"] = reason
    store.append("attempt", body)
    return attempt_id


def fill_window(store: EvidenceStore, session: str, inconclusive: int, filled: int, code: str, start: int = 0) -> None:
    for offset in range(inconclusive):
        add_attempt(store, session, start + offset, "INCONCLUSIVE", code)
    for offset in range(filled):
        add_attempt(store, session, start + inconclusive + offset, "FILLED", "answered")


def test_monitor_31pct_one_code_stops(tmp_path):
    store = make_store(tmp_path)
    fill_window(store, "s-20261021", 31, 69, "no_evidence")
    report = apply_monitor(store)
    assert report.stop_lines == ("STOP_REVIEW no_evidence 0.31",)
    required = [row for row in store.records() if row["kind"] == "review_required"]
    assert len(required) == 1 and required[0]["code"] == "no_evidence" and required[0]["line"].endswith("0.31")
    apply_monitor(store)
    assert len([row for row in store.records() if row["kind"] == "review_required"]) == 1


def test_monitor_30pct_exact_no_stop(tmp_path):
    store = make_store(tmp_path)
    fill_window(store, "s-20261021", 30, 70, "no_evidence")
    report = summary(store.records())
    assert report.stop_lines == () and all(not row.stops for row in report.codes)
    apply_monitor(store)
    assert [row for row in store.records() if row["kind"] == "review_required"] == []


def test_monitor_two_codes_20pct_each_no_stop(tmp_path):
    store = make_store(tmp_path)
    fill_window(store, "s-20261021", 20, 0, "gap_a")
    fill_window(store, "s-20261021", 20, 60, "gap_b", start=20)
    report = summary(store.records())
    by_code = {row.code: row for row in report.codes}
    assert by_code["gap_a"].rate == Decimal("0.2000") and by_code["gap_b"].rate == Decimal("0.2000")
    assert report.stop_lines == () and not by_code["gap_a"].stops and not by_code["gap_b"].stops


def test_monitor_window_latest_five(tmp_path):
    store = make_store(tmp_path)
    fill_window(store, "s-20261001", 10, 0, "old_code")
    fill_window(store, "s-20261002", 0, 10, "old_code", start=100)
    fill_window(store, "s-20261003", 5, 0, "old_code", start=200)
    fill_window(store, "s-20261004", 0, 1, "old_code", start=300)
    fill_window(store, "s-20261005", 0, 1, "old_code", start=400)
    fill_window(store, "s-20261006", 0, 1, "old_code", start=500)
    store.append("intent", {
        "session_id": "s-20261007", "intent_id": "i-decide", "signal_id": "sig-1", "leg": "entry",
        "intent_sha256": SHA, "symbol": "RELIANCE", "side": "BUY", "quantity": "1", "limit_price": "100",
    })
    report = summary(store.records())
    assert report.window_sessions == (
        "s-20261002", "s-20261003", "s-20261004", "s-20261005", "s-20261006",
    )
    assert report.listed_decide_only == ("s-20261007",)
    assert "s-20261001" not in report.window_sessions and report.stop_lines == ()


def test_monitor_decide_refuses_until_review_line(tmp_path):
    store = make_store(tmp_path, "s-20261022")
    store.append("run_start", {
        "run_start_session": "2026-10-01", "audit_base_seq": 0, "audit_base_sha256": "0" * 64,
        "window_start": "2026-04-01",
    })
    fill_window(store, "s-20261021", 4, 6, "no_evidence")
    apply_monitor(store)
    stub = _DecideStub(store)

    with pytest.raises(DecideRefused) as caught:
        ShadowRunner._refuse_unless_decidable(stub, DAY, require_cas=False)
    assert caught.value.code == "inconclusive_review_required"

    with pytest.raises(ReviewRefused) as refused:
        log_review(store, "no_evidence", "R-14 gap policy only")
    assert refused.value.code == "review_line_refused"
    assert refusal_for_decide(store.records()) == "inconclusive_review_required"

    log_review(store, "no_evidence", "operator accepts the R-14 gap policy and the R-15 band")
    assert refusal_for_decide(store.records()) is None
    assert ShadowRunner._refuse_unless_decidable(stub, DAY, require_cas=False) is None


def test_monitor_excludes_decide_only_sessions(tmp_path):
    store = make_store(tmp_path)
    store.append("intent", {
        "session_id": "s-20261020", "intent_id": "i-only", "signal_id": "sig-1", "leg": "entry",
        "intent_sha256": SHA, "symbol": "RELIANCE", "side": "BUY", "quantity": "1", "limit_price": "100",
    })
    fill_window(store, "s-20261021", 1, 3, "no_evidence")
    report = summary(store.records())
    assert report.listed_decide_only == ("s-20261020",)
    assert report.window_sessions == ("s-20261021",)
    assert report.codes[0].attempts == 4 and report.stop_lines == ()


def test_monitor_cas_stop_needs_cause_specific_review(tmp_path):
    store = make_store(tmp_path)
    _cas_attempt(store, "s-20261021", "i-cas", "a-cas")
    report = apply_monitor(store)
    assert report.stop_lines and report.stop_lines[0].startswith("STOP_REVIEW session_scope_unknown")
    assert "snapshot_missing=1" in report.stop_lines[0] and DETAIL in report.stop_lines[0]
    recorded = next(row for row in store.records() if row["kind"] == "review_required")
    assert recorded["detail"] == DETAIL and "snapshot_missing=1" in recorded["sub_reasons"]

    for line in (
        "R-14 gap policy",
        "R-15 band",
        "R-14 gap policy and the R-15 band",
        "snapshot cause resolved and the missing snapshot is grounds to widen the volume band",
        "snapshot unresolved",
        "procedure not resolved",
        "snapshot has no resolution",
        "missing snapshot resolved by increasing the volume band",
        "procedure has not been resolved",
        "snapshot not yet resolved",
        "snapshot has no clear resolution",
        "snapshot without a resolution",
        "procedure isn't resolved",
        "not a resolved snapshot",
        "missing snapshot resolved by widening the volume band",
        "missing snapshot resolved by raising the volume band",
        "the missing snapshot increases the volume band and the snapshot cause is resolved",
    ):
        with pytest.raises(ReviewRefused):
            log_review(store, "session_scope_unknown", line)
    assert not any(row["kind"] == "operator_review" for row in store.records())
    assert refusal_for_decide(store.records()) == "inconclusive_review_required"

    log_review(store, "session_scope_unknown", "snapshot cause resolved by importing the same-date snapshot")
    assert refusal_for_decide(store.records()) is None


def test_close_cas_sub_reason_in_report(tmp_path):
    store = make_store(tmp_path)
    _cas_attempt(store, "s-20261021", "i-cas", "a-cas")
    built = _report(store)
    row = built.symbol_days[0]
    assert row.cas_class == "session_scope_unknown" and row.cas_sub_reason == "snapshot_missing"
    assert row.volume_ratio == Decimal("0.25") and row.in_lower_bound is False
    assert row.icici_ref == SHA and row.u24_status == "provisional" and row.procedure_version == 1
    assert row.snapshot_sha256 == SHA and row.index_sha256 == SHA and row.spec_sha256 == SHA
    assert built.header.d06_label == D06_LABEL == "Mac simulation plus separately tested VM guards"
    assert built.header.ohlcv_assumption[0] == "OHLCV assumption (OI-3)"
    assert "no full-pipeline claim" in built.header.open_gaps
    assert "Phase 65 blocked until the D-23 replay passes" in built.header.open_gaps
    assert "(seq, head)=" in built.summary and f"({built_seq(store)[0]}, {built_seq(store)[1]})" in built.summary
    attempt = built.attempts[0]
    assert attempt.decision_drift == Decimal("1.50") and attempt.execution_slippage == Decimal("1.00")
    assert "mean_drift" not in AttemptRow.__dataclass_fields__ and "gate" not in ShadowReport.__dataclass_fields__


def test_close_cas_detail_in_report_and_monitor(tmp_path):
    store = make_store(tmp_path)
    _cas_attempt(store, "s-20261021", "i-cas", "a-cas")
    store.append("account_snapshot", {
        "as_of_date": "2026-10-21", "equity": "49990.50", "peak": "50000", "drawdown": "-0.0002",
        "cash": "49000", "held_capital": "990.50", "reserved_exits": "100",
    })
    store.append("close_compare", {
        "as_of_date": "2026-10-21", "isin": "INE002A01018", "symbol": "RELIANCE",
        "bhavcopy_close": "100.50", "breeze_close": "100.25",
    })
    built = _report(store)
    assert built.symbol_days[0].cas_detail == DETAIL
    assert built.account is not None and built.account.cash == Decimal("49000")
    assert built.account.reserved_exits == Decimal("100") and built.account.equity == Decimal("49990.50")
    assert built.marks[0].bhavcopy_close == Decimal("100.50") and built.marks[0].breeze_close == Decimal("100.25")
    monitored = apply_monitor(store)
    assert DETAIL in monitored.stop_lines[0]
    assert next(row["detail"] for row in store.records() if row["kind"] == "review_required") == DETAIL


def test_zero_booked_charges_stay_unverified_and_a_breach_pauses_without_pricing_the_placeholder():
    broken = ContractNoteEstimate(
        workspace="india", currency="INR", trade_date=DAY, exchange="NSE", schedule_version="v1",
        schedule_hash=SHA, pricing_basis=PricingBasis.trade_date(), order_brokerage=(), lines=(),
        buckets=TurnoverBuckets(Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0")), dp_debits=0,
        provisional_flags=(), provisional_notes=(), total=Decimal("0"), estimate_hash=SHA,
    )
    unverified = compare_charges(
        booked_charges=Decimal("0"), recorded_lines=None, preview={"brokerage": "9.00"}, estimate=broken
    )
    assert unverified.status == "unverified" and unverified.pauses_entries is False
    assert unverified.cost_schedule_defect is False and unverified.not_verifiable == NOT_VERIFIABLE
    assert "brokerage" in unverified.unverified and "not verifiable" in unverified.note

    estimate = _estimate()
    recorded = _recorded()
    breach = compare_charges(
        booked_charges=estimate.total,
        recorded_lines={**recorded, "brokerage": Decimal("1.02")},
        preview=_preview(),
        estimate=estimate,
    )
    assert breach.status == "breach" and breach.pauses_entries is True and breach.cost_schedule_defect is False

    within = compare_charges(
        booked_charges=estimate.total,
        recorded_lines={**recorded, "brokerage": Decimal("1.01")},
        preview=_preview(),
        estimate=estimate,
    )
    assert within.status == "matched" and within.pauses_entries is False

    drifted = compare_charges(
        booked_charges=estimate.total,
        recorded_lines=recorded,
        preview={**_preview(), "brokerage": "9.00"},
        estimate=estimate,
    )
    assert drifted.status == "preview_drift" and drifted.pauses_entries is False and drifted.cost_schedule_defect is True

    missing = compare_charges(
        booked_charges=estimate.total,
        recorded_lines={key: value for key, value in recorded.items() if key != "stt"},
        preview=_preview(),
        estimate=estimate,
    )
    assert missing.status == "unverified" and "stt" in missing.unverified and missing.pauses_entries is False


def test_mutation_classifier_reads_recorded_entries_and_does_not_qualify_a_gap():
    expected = classify_mutation([
        AuditFact("intents", "REFUSED", ("kill_switch",)),
        AuditFact("vm", "HALTED", ()),
        AuditFact("vm", "EVALUATED", ()),
    ])
    assert expected.qualifying is True and expected.abort_text is None and expected.gap is None

    challenged = classify_mutation([AuditFact("intents", "CHALLENGED", ())])
    forwarded = classify_mutation([AuditFact("intents", "VERIFIED_NOT_FORWARDED", ())])
    authorized = classify_mutation([AuditFact("orders/authorize", "REFUSED", ("kill_switch",))])
    assert challenged.abort_text == forwarded.abort_text == authorized.abort_text == AUTHORIZE_ABORT_TEXT
    assert "authorize path reached" in AUTHORIZE_ABORT_TEXT
    assert "does not prove a broker mutation" in AUTHORIZE_ABORT_TEXT
    assert challenged.qualifying is forwarded.qualifying is authorized.qualifying is False

    reset = classify_mutation([AuditFact("vm", "RESET", ())])
    assert reset.qualifying is False and reset.gap == "reset_without_operator_log"
    assert classify_mutation([AuditFact("vm", "RESET", ())], ["operator RESET logged"]).qualifying is True
    assert classify_mutation([]).qualifying is False and classify_mutation([]).gap == "no_audit_entries"


def test_paper_budget_cash_is_refused():
    paper = SimpleNamespace(consumed=Decimal("1"), reserved=Decimal("1"), released=Decimal("0"))
    with pytest.raises(ReconciliationError) as caught:
        simulated_cash_amounts(paper)
    assert caught.value.code == "cash_requires_simulated_cash_view"
    cash, reserved = simulated_cash_amounts(SimpleNamespace(
        seed=Decimal("50000"), net_cash_out=Decimal("1000"), reserved=Decimal("50")
    ))
    assert cash == Decimal("49000") and reserved == Decimal("50")


class _DecideStub:
    def __init__(self, store: EvidenceStore) -> None:
        self._evidence = store
        self._health = SimpleNamespace(health=lambda: SimpleNamespace(state="active", egress_ok=True))
        self._clock = lambda: datetime(2026, 10, 22, 9, 45, tzinfo=IST)

    def _state(self):
        return run_state(self._evidence)

    def _run_start(self) -> date:
        return date(2026, 10, 1)


def _cas_attempt(store: EvidenceStore, session: str, intent_id: str, attempt_id: str) -> None:
    store.append("intent", {
        "session_id": session, "intent_id": intent_id, "signal_id": "sig-1", "leg": "entry",
        "intent_sha256": SHA, "symbol": "RELIANCE", "side": "BUY", "quantity": "2",
        "limit_price": "100.00", "reference_quote": "99.50", "isin": "INE002A01018",
    })
    store.append("attempt", {
        "session_id": session, "intent_id": intent_id, "attempt_id": attempt_id,
        "outcome": "INCONCLUSIVE", "reason": "session_scope_unknown",
    })
    store.append("fill_result", {
        "session_id": session, "intent_id": intent_id, "attempt_id": attempt_id,
        "outcome": "INCONCLUSIVE", "reason": "session_scope_unknown", "price": "101.00",
        "cas_sub_reason": "snapshot_missing", "cas_detail": DETAIL, "volume_ratio": "0.25",
        "snapshot_date": "2026-10-21", "snapshot_sha256": SHA, "index_sha256": SHA,
        "procedure_version": 1, "spec_sha256": SHA, "impl_sha256": SHA, "u24_status": "provisional",
        "icici_row_sha256": SHA,
    })


def _report(store: EvidenceStore):
    seq, head = built_seq(store)
    return build_report(store.records(), run_class=store.manifest.run_class, seq=seq, head=head)


def built_seq(store: EvidenceStore) -> tuple[int, str]:
    return store.head()


def _money() -> dict[str, str]:
    return {
        "brokerage": "1.00",
        "exchange_transaction": "0.10",
        "sebi_fee": "0.01",
        "stt": "0.25",
        "stamp_duty": "0.02",
        "gst": "0.20",
    }


def _estimate() -> ContractNoteEstimate:
    amounts = _money()
    lines = tuple(ChargeLine(name, Decimal(amount)) for name, amount in amounts.items())
    return ContractNoteEstimate(
        workspace="india", currency="INR", trade_date=DAY, exchange="NSE", schedule_version="v1",
        schedule_hash=SHA, pricing_basis=PricingBasis.trade_date(),
        order_brokerage=(OrderBrokerage("o1", "INE002A01018", Side.BUY, Decimal("100"), "delivery", Decimal("1.00")),),
        lines=lines,
        buckets=TurnoverBuckets(Decimal("100"), Decimal("0"), Decimal("0"), Decimal("0")),
        dp_debits=0, provisional_flags=(), provisional_notes=(),
        total=sum((line.amount for line in lines), Decimal("0")), estimate_hash=SHA,
    )


def _recorded() -> dict[str, Decimal]:
    amounts = _money()
    return {
        "brokerage": Decimal(amounts["brokerage"]),
        "exchange_turnover_charges": Decimal(amounts["exchange_transaction"]),
        "sebi_charges": Decimal(amounts["sebi_fee"]),
        "stt": Decimal(amounts["stt"]),
        "stamp_duty": Decimal(amounts["stamp_duty"]),
        "gst": Decimal(amounts["gst"]),
    }


def _preview() -> dict[str, str]:
    return {key: format(value, "f") for key, value in _recorded().items()}


def test_one_paisa_tolerance_catches_a_two_paisa_component_and_preview_drift():
    """₹0.02 is a breach at the close's ₹0.01. The preview helper's ₹0.05 default would hide it."""

    estimate = _estimate()
    recorded = {**_recorded(), "brokerage": Decimal("1.02")}
    preview = {**_preview(), "brokerage": "1.02"}
    tight = compare_charges(
        booked_charges=estimate.total,
        recorded_lines=recorded,
        preview=preview,
        estimate=estimate,
        tolerance=Decimal("0.01"),
    )
    assert tight.pauses_entries is True and tight.cost_schedule_defect is True
    wide = compare_charges(
        booked_charges=estimate.total,
        recorded_lines=recorded,
        preview=preview,
        estimate=estimate,
        tolerance=Decimal("0.05"),
    )
    assert wide.pauses_entries is False and wide.cost_schedule_defect is False


def test_compare_charges_catches_total_mismatch_and_defects_resolve(tmp_path):
    estimate = _estimate()
    recorded = _recorded()
    total_gap = compare_charges(
        booked_charges=estimate.total + Decimal("0.02"),
        recorded_lines=recorded,
        preview=_preview(),
        estimate=estimate,
        tolerance=Decimal("0.01"),
    )
    assert total_gap.status == "breach" and total_gap.pauses_entries is True and total_gap.cost_schedule_defect is False

    store = make_store(tmp_path)
    store.append("charge_check", {
        "intent_id": "intent-drift-1",
        "status": "preview_drift",
        "pauses_entries": False,
        "cost_schedule_defect": True,
    })
    assert open_cost_schedule_defects(store.records()) == ("intent-drift-1",)
    assert _report(store).open_cost_schedule_defects == ("intent-drift-1",)
    with pytest.raises(ReviewRefused):
        log_review(store, COST_SCHEDULE_DEFECT, "cost schedule drift is not resolved yet")
    log_review(store, COST_SCHEDULE_DEFECT, "preview drift checked and resolved after fee audit")
    assert open_cost_schedule_defects(store.records()) == ()
    assert _report(store).open_cost_schedule_defects == ()
    store.append("signal_replay", {"as_of_date": "2026-10-21", "status": "matched", "detail": "matched"})
    assert _report(store).signal_replay_status == "matched"


def test_report_lists_the_d35_sizing_gap_and_a_signal_replay_mismatch(tmp_path):
    store = make_store(tmp_path)
    built = _report(store)
    assert built.expected_divergences == (
        "D-35: shadow entries stay at the registered daily model's reference-close size, "
        "capped at the limit price, and are never larger",
    )
    assert built.signal_replay_status == "not_checked"
    assert built.research_model == "frozen strategy through the registered daily model, labelled research model"
    assert built.replay_divergence_reasons == () and built.replay_verdicts == ()
    store.append("vm_replay", {
        "verdict": "FAIL",
        "build_commit": "a" * 40,
        "build_digest": SHA,
        "limits_sha256": SHA,
        "mint_limits_sha256": SHA,
        "intents_compared": 1,
        "no_intents": False,
        "divergence_reasons": ["D-35"],
    })
    replayed = _report(store)
    assert replayed.replay_verdicts == ("FAIL",) and replayed.replay_divergence_reasons == ("D-35",)
    assert replayed.signal_replay_status == "not_checked"
    store.append("replay_defect", {"code": "signal_replay_mismatch", "detail": "unresolved"})
    assert _report(store).signal_replay_status == "mismatch"
    (tmp_path / "paused").mkdir()
    paused = make_store(tmp_path / "paused", session_id="s-20261022")
    paused.append("pause", {
        "event": "signal_replay_mismatch", "scope": "entries", "reason": "close signal replay diverged",
    })
    assert _report(paused).signal_replay_status == "mismatch"
