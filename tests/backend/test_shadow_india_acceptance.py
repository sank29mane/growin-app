"""Phase 64-05 Task 2: qualifying acceptance, counting, CAS replay, and report wording."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

import cas_testkit as cas
from shadow_india.acceptance import (
    ACCEPTANCE_LABEL,
    FILL_MODEL_ZERO_COVERAGE,
    evaluate_acceptance,
    render_entry_gate_report,
    render_shadow_report,
)
from shadow_india.evidence import EvidenceStore
from shadow_india.qualify import start_run
from test_shadow_india_qualify import (
    RUN,
    SESSION,
    checkers,
    hashes_for,
    make_ledger,
    write_registration,
)

ISIN_A = "INE000000001"
ISIN_B = "INE000000002"
ISIN_C = "INE000000003"


def open_started(tmp_path: Path):
    registration = write_registration(tmp_path)
    ledger = make_ledger(tmp_path)
    store, verified = start_run(
        tmp_path / "evidence",
        run_id=RUN,
        session_date=SESSION,
        registration_path=registration,
        hashes=hashes_for(registration),
        window_start=date(2026, 4, 1),
        build_commit="d" * 40,
        orders_sha256={"intent.py": "e" * 64},
        build_digest="f" * 64,
        mint_limits_sha256="1" * 64,
        ledger_path=ledger,
        **checkers(),
    )
    return registration, ledger, store, verified


def witness_line(store: EvidenceStore) -> str:
    seq, head = store.head()
    return f"witness run={store.manifest.run_id} seq={seq} head={head}"


def append_session(
    root: Path,
    day: date,
    *,
    run_class: str = "qualifying",
    paused: bool = False,
    excluded: str | None = None,
    abort: bool = False,
    incomplete: bool = False,
    entries: tuple[str, ...] = (),
    close_ok: bool = True,
) -> EvidenceStore:
    store = EvidenceStore.open(root, run_id=RUN, session_id=f"s-{day:%Y%m%d}")
    if abort:
        store.append("abort", {"event": "audit_corrupt", "reason": "chain break"})
        store.append("session_close", {"outcome": "aborted"})
        return store
    if paused:
        store.append("pause", {"event": "stale_data", "scope": "all", "reason": "bars older than one session"})
    store.append("non_evaluation_day", {"as_of_date": day.isoformat(), "reason": "cadence"})
    if excluded:
        store.append("session_excluded", {"code": excluded, "excluded_from_qualification": True})
        store.append("attempt_inconclusive", {"intent_id": "mint1", "code": excluded})
    for intent_id in entries:
        store.append("signal", {
            "signal_id": f"sig-{intent_id}", "symbol": "AAA", "isin": ISIN_A, "series": "EQ",
            "as_of_date": day.isoformat(),
            "strategy_sha256": "a" * 64, "params_sha256": "b" * 64, "dataset_sha256": "c" * 64,
            "universe_sha256": "d" * 64, "band_sha256": "e" * 64, "tick_sha256": "f" * 64,
            "limits_sha256": "1" * 64, "cost_sha256": "2" * 64, "scenario_sha256": "3" * 64,
        })
    if incomplete:
        store.append("fill_result", {
            "intent_id": "inc1", "attempt_id": "att1", "outcome": "INCONCLUSIVE",
            "reason": "session_scope_unknown", "cas_class": "session_scope_unknown",
        })
    store.append("mutation_check", {"qualifying": True, "as_of_date": day.isoformat()})
    store.append("session_close", {"outcome": "paused" if paused else ("ok" if close_ok else "paused")})
    return store


def write_witness(path: Path, lines: list[str]) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def evaluate(tmp_path: Path, registration: Path, ledger: Path, witness: Path, **kwargs):
    return evaluate_acceptance(
        root=tmp_path / "evidence",
        run_id=RUN,
        registration_path=registration,
        witness_log_path=witness,
        ledger_path=ledger,
        cas_root=kwargs.pop("cas_root", tmp_path / "cas"),
        **checkers(),
        **kwargs,
    )


def seed_sessions(tmp_path: Path, count: int, **session_kw) -> tuple[Path, Path, Path]:
    registration, ledger, store, _ = open_started(tmp_path)
    lines = [witness_line(store)]
    root = tmp_path / "evidence"
    for index in range(count):
        day = SESSION + timedelta(days=index)
        opened = append_session(root, day, **session_kw)
        lines.append(f"s-{day:%Y%m%d}")
        lines.append(witness_line(opened))
        lines.append("snapshot_sha256: none")
        lines.append("index_sha256: none")
    witness = write_witness(tmp_path / "witness.md", lines)
    return registration, ledger, witness


def test_nine_qualifying_sessions_are_not_pass_even_with_coverage_listed(tmp_path):
    registration, ledger, witness = seed_sessions(tmp_path, 9)
    result = evaluate(tmp_path, registration, ledger, witness)
    assert result.verdict == "NOT PASS"
    assert "qualifying_duration_not_met" in result.defects
    assert len(result.qualifying_sessions) == 9


def test_paused_and_plumbing_sessions_are_listed_not_counted(tmp_path):
    registration, ledger, store, _ = open_started(tmp_path)
    root = tmp_path / "evidence"
    paused = append_session(root, SESSION, paused=True)
    plumbing = EvidenceStore.create(
        tmp_path / "other", run_id="plumb1", run_class="plumbing", session_id="s-20261110",
        hashes={"params_sha256": "a" * 64},
    )
    plumbing.append("session_close", {"outcome": "ok"})
    witness = write_witness(tmp_path / "witness.md", [witness_line(store), witness_line(paused), "s-20261110"])
    result = evaluate(tmp_path, registration, ledger, witness)
    assert f"s-{SESSION:%Y%m%d}" in result.paused_sessions
    assert f"s-{SESSION:%Y%m%d}" not in result.qualifying_sessions


def test_abort_is_terminal_and_later_sessions_do_not_count(tmp_path):
    registration, ledger, store, _ = open_started(tmp_path)
    root = tmp_path / "evidence"
    aborted = append_session(root, SESSION, abort=True)
    witness = write_witness(tmp_path / "witness.md", [witness_line(store), witness_line(aborted)])
    result = evaluate(tmp_path, registration, ledger, witness)
    assert "run_aborted" in result.defects
    assert result.qualifying_sessions == ()


def test_cas_incomplete_sessions_do_not_count_toward_the_minimum(tmp_path):
    registration, ledger, store, _ = open_started(tmp_path)
    root = tmp_path / "evidence"
    lines = [witness_line(store)]
    counted = 0
    for index in range(10):
        day = SESSION + timedelta(days=index)
        opened = append_session(root, day, incomplete=index < 2)
        lines += [f"s-{day:%Y%m%d}", witness_line(opened), "snapshot_sha256: none", "index_sha256: none"]
        if index >= 2:
            counted += 1
    witness = write_witness(tmp_path / "witness.md", lines)
    result = evaluate(tmp_path, registration, ledger, witness)
    assert len(result.cas_incomplete_sessions) == 2
    assert len(result.qualifying_sessions) == counted
    assert "qualifying_duration_not_met" in result.defects


def test_zero_coverage_watchdog_counts_cas_incomplete_sessions(tmp_path):
    registration, ledger, store, _ = open_started(tmp_path)
    root = tmp_path / "evidence"
    lines = [witness_line(store)]
    for index in range(30):
        day = SESSION + timedelta(days=index)
        opened = append_session(root, day, incomplete=True)
        lines += [f"s-{day:%Y%m%d}", witness_line(opened), "snapshot_sha256: none", "index_sha256: none"]
    witness = write_witness(tmp_path / "witness.md", lines)
    result = evaluate(tmp_path, registration, ledger, witness)
    assert FILL_MODEL_ZERO_COVERAGE in result.defects
    assert result.verdict == "NOT PASS"
    report = render_shadow_report(result)
    assert "waiver" not in report.casefold()


def test_changed_registration_refuses_counting(tmp_path):
    registration, ledger, witness = seed_sessions(tmp_path, 1)
    registration.write_text(registration.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    result = evaluate(tmp_path, registration, ledger, witness)
    assert "registration_hash_mismatch" in result.defects or any(d.startswith("registration_invalid") for d in result.defects)


def test_missing_ledger_booking_intent_is_not_pass(tmp_path):
    registration, ledger, store, _ = open_started(tmp_path)
    import sqlite3
    conn = sqlite3.connect(ledger)
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute(
        "INSERT INTO simulated_fills (booking_id, proposal_id, workspace, side, ticker, delta_quantity, "
        "cumulative_quantity, price, gross, charges, net_cash_out, realised_pnl, schedule_sha256, "
        "scenario_set_sha256, attempt_id, payload_sha256, created_at) "
        "VALUES ('b1','i1','india','BUY','NSE:CASH:AAA','1','1','10','10','0','10','0', ?, ?, 'a1', ?, '2026-11-10T09:00:00Z')",
        ("a" * 64, "b" * 64, "c" * 64),
    )
    conn.commit()
    conn.close()
    witness = write_witness(tmp_path / "witness.md", [witness_line(store)])
    result = evaluate(tmp_path, registration, ledger, witness)
    assert result.verdict == "NOT PASS"
    assert "ledger_booking_without_intent:b1" in result.defects


def test_paper_budgets_row_is_not_pass(tmp_path):
    registration, ledger, store, _ = open_started(tmp_path)
    import sqlite3
    conn = sqlite3.connect(ledger)
    conn.execute(
        "INSERT INTO paper_budgets (workspace, account, currency, amount, reserved, consumed, released, created_at, updated_at) "
        "VALUES ('india','sim-qual1','INR','1000','0','0','0','2026-11-10T09:00:00Z','2026-11-10T09:00:00Z')"
    )
    conn.commit()
    conn.close()
    witness = write_witness(tmp_path / "witness.md", [witness_line(store)])
    result = evaluate(tmp_path, registration, ledger, witness)
    assert result.verdict == "NOT PASS"
    assert "simulation_identity_invalid:paper_budgets" in result.defects


def test_offline_exercise_record_inside_a_counted_run_is_not_pass(tmp_path, monkeypatch):
    registration, ledger, store, _ = open_started(tmp_path)
    witness = write_witness(tmp_path / "witness.md", [witness_line(store)])
    from shadow_india import acceptance as acceptance_module
    real = acceptance_module.read_records

    def planted(root, run_id):
        rows = real(root, run_id)
        planted_row = dict(rows[-1])
        planted_row["run_class"] = "offline_exercise"
        return [*rows, planted_row]

    monkeypatch.setattr(acceptance_module, "read_records", planted)
    result = evaluate(tmp_path, registration, ledger, witness)
    assert "offline_exercise_in_counted_run" in result.defects
    assert result.verdict == "NOT PASS"


def test_session_without_pasted_witness_is_not_counted(tmp_path):
    registration, ledger, store, _ = open_started(tmp_path)
    start_witness = witness_line(store)  # capture BEFORE appending the session
    opened = append_session(tmp_path / "evidence", SESSION)
    witness = write_witness(tmp_path / "witness.md", [start_witness])  # start head only
    result = evaluate(tmp_path, registration, ledger, witness)
    assert f"s-{SESSION:%Y%m%d}" not in result.qualifying_sessions
    assert opened.head()[0] >= 1


def test_claim_wording_rejects_full_pipeline_and_keeps_d06_label(tmp_path):
    registration, ledger, witness = seed_sessions(tmp_path, 1)
    result = evaluate(tmp_path, registration, ledger, witness)
    report = render_shadow_report(result)
    gate = render_entry_gate_report(result)
    assert ACCEPTANCE_LABEL in report
    assert result.d06_label in report and result.d06_label in gate
    assert "full pipeline" not in report.casefold()
    assert "full pipeline" not in gate.casefold()
    assert "Phase 65: BLOCKED until the 64 D-23 replay passes" in gate


def test_entry_gate_stays_blocked_without_replay_pass(tmp_path):
    registration, ledger, witness = seed_sessions(tmp_path, 1)
    result = evaluate(tmp_path, registration, ledger, witness)
    gate = render_entry_gate_report(result)
    assert "BLOCKED" in gate
    assert "shadow-state gap closed by the 64 D-23 replay passing" not in gate


def test_ambiguous_mint_session_is_excluded(tmp_path):
    registration, ledger, store, _ = open_started(tmp_path)
    opened = append_session(tmp_path / "evidence", SESSION, excluded="mint_ambiguous")
    witness = write_witness(tmp_path / "witness.md", [witness_line(store), f"s-{SESSION:%Y%m%d}", witness_line(opened)])
    result = evaluate(tmp_path, registration, ledger, witness)
    assert f"s-{SESSION:%Y%m%d}" in result.excluded_sessions
    assert f"s-{SESSION:%Y%m%d}" not in result.qualifying_sessions


def test_cas_snapshot_wrong_date_or_index_hash_is_not_pass(tmp_path, monkeypatch):
    cas_dir = tmp_path / "casworld"
    cas_dir.mkdir(parents=True, exist_ok=True)
    world = cas.make_world(cas_dir, monkeypatch, approve=True, icici_days=(cas.D,))
    imported = world.import_(cas.D)
    registration, ledger, store, verified = open_started(tmp_path)
    day = cas.D
    opened = EvidenceStore.open(tmp_path / "evidence", run_id=RUN, session_id=f"s-{day:%Y%m%d}")
    opened.append("non_evaluation_day", {"as_of_date": day.isoformat(), "reason": "cadence"})
    opened.append("fill_result", {
        "intent_id": "i1", "attempt_id": "a1", "outcome": "INCONCLUSIVE", "reason": "unfilled",
        "cas_class": "cas", "snapshot_sha256": imported.raw_sha256, "index_sha256": "0" * 64,
        "procedure_version": 1, "spec_sha256": verified.spec_sha256, "impl_sha256": verified.impl_sha256,
        "icici_snapshot_sha256": world.icici_sha[cas.D], "icici_row_sha256": "1" * 64,
    })
    opened.append("mutation_check", {"qualifying": True})
    opened.append("session_close", {"outcome": "ok"})
    witness = write_witness(tmp_path / "witness.md", [
        witness_line(store), f"s-{day:%Y%m%d}", witness_line(opened),
        f"snapshot_sha256: {imported.raw_sha256}",
        "index_sha256: " + "0" * 64,
        "procedure_version: 1",
    ])
    result = evaluate(tmp_path, registration, ledger, witness, cas_root=world.root)
    assert result.verdict == "NOT PASS"
    assert any("cas_evidence_index_mismatch" in d or "cas_witness_index_mismatch" in d for d in result.defects)


def test_cas_snapshot_tampered_bytes_and_wrong_date_refused(tmp_path, monkeypatch):
    cas_dir = tmp_path / "casworld"
    cas_dir.mkdir(parents=True, exist_ok=True)
    world = cas.make_world(cas_dir, monkeypatch, approve=True, icici_days=(cas.D, cas.D_PREV))
    prev = world.import_(cas.D_PREV)
    curr = world.import_(cas.D)
    # Tamper current raw snapshot bytes on disk.
    raw_path = next((world.root / "cas" / cas.D.isoformat() / "raw").glob("*.csv.gz"))
    raw_path.write_bytes(raw_path.read_bytes() + b"x")
    registration, ledger, store, verified = open_started(tmp_path)
    opened = EvidenceStore.open(tmp_path / "evidence", run_id=RUN, session_id=f"s-{cas.D:%Y%m%d}")
    opened.append("non_evaluation_day", {"as_of_date": cas.D.isoformat(), "reason": "cadence"})
    opened.append("fill_result", {
        "intent_id": "i1", "attempt_id": "a1", "outcome": "INCONCLUSIVE", "reason": "unfilled",
        "cas_class": "cas", "snapshot_sha256": curr.raw_sha256, "index_sha256": curr.index_sha256,
        "procedure_version": 1, "spec_sha256": verified.spec_sha256, "impl_sha256": verified.impl_sha256,
        "icici_snapshot_sha256": world.icici_sha[cas.D], "icici_row_sha256": "1" * 64,
    })
    opened.append("mutation_check", {"qualifying": True})
    opened.append("session_close", {"outcome": "ok"})
    witness = write_witness(tmp_path / "witness.md", [
        witness_line(store), f"s-{cas.D:%Y%m%d}", witness_line(opened),
        f"snapshot_sha256: {prev.raw_sha256}",
        f"index_sha256: {prev.index_sha256}",
        "procedure_version: 1",
    ])
    result = evaluate(tmp_path, registration, ledger, witness, cas_root=world.root)
    assert result.verdict == "NOT PASS"
    assert any("cas_snapshot_hash_mismatch" in d for d in result.defects)
    assert any("cas_witness_snapshot_mismatch" in d for d in result.defects)


def test_two_filled_entries_are_not_coverage(tmp_path):
    registration, ledger, witness = seed_sessions(tmp_path, 1)
    result = evaluate(tmp_path, registration, ledger, witness)
    assert "entry_coverage_not_met" in result.defects
    assert "exit_coverage_not_met" in result.defects


def test_sl9_duplicate_reservation_is_not_pass(tmp_path):
    registration, ledger, store, _ = open_started(tmp_path)
    opened = EvidenceStore.open(tmp_path / "evidence", run_id=RUN, session_id=f"s-{SESSION:%Y%m%d}")
    opened.append("intent", {
        "intent_id": "i1", "signal_id": "sig-i1", "leg": "entry", "intent_sha256": "a" * 64,
        "symbol": "AAA", "nse_symbol": "AAA", "side": "BUY", "quantity": "1", "limit_price": "10",
    })
    opened.append("reservation", {"intent_id": "i1", "reservation_created_at": "2026-11-10T04:00:00Z"})
    opened.append("reservation", {"intent_id": "i1", "reservation_created_at": "2026-11-10T04:01:00Z"})
    opened.append("session_close", {"outcome": "ok"})
    witness = write_witness(tmp_path / "witness.md", [witness_line(store), witness_line(opened)])
    result = evaluate(tmp_path, registration, ledger, witness)
    assert any(d.startswith("sl9_duplicate_reservation") for d in result.defects)


def test_k1_fill_k3_miss_and_unmatched_booking_do_not_count_for_entry_coverage(tmp_path):
    registration, ledger, store, _ = open_started(tmp_path)
    opened = EvidenceStore.open(tmp_path / "evidence", run_id=RUN, session_id=f"s-{SESSION:%Y%m%d}")
    opened.append("signal", {
        "signal_id": "sig-k1", "symbol": "AAA", "isin": ISIN_A, "series": "EQ",
        "as_of_date": SESSION.isoformat(),
        "strategy_sha256": "a" * 64, "params_sha256": "b" * 64, "dataset_sha256": "c" * 64,
        "universe_sha256": "d" * 64, "band_sha256": "e" * 64, "tick_sha256": "f" * 64,
        "limits_sha256": "1" * 64, "cost_sha256": "2" * 64, "scenario_sha256": "3" * 64,
    })
    opened.append("intent", {
        "intent_id": "i-k1", "signal_id": "sig-k1", "leg": "entry", "intent_sha256": "a" * 64,
        "symbol": "AAA", "nse_symbol": "AAA", "side": "BUY", "quantity": "10", "limit_price": "100",
    })
    opened.append("reservation", {"intent_id": "i-k1", "reservation_created_at": "2026-11-10T04:00:00Z"})
    opened.append("booking_intent", {
        "intent_id": "i-k1", "booking_id": "bk-1", "cumulative_quantity": "10", "price": "100", "charges": "0",
        "schedule_sha256": "a" * 64, "scenario_set_sha256": "b" * 64, "attempt_id": "att-1",
    })
    opened.append("booking_done", {"intent_id": "i-k1", "booking_id": "bk-1", "ledger_event_id": 1})
    # fill_result written AFTER booking_done with k1 FILLED, k3 MISSED.
    opened.append("fill_result", {
        "intent_id": "i-k1", "attempt_id": "att-1", "outcome": "MISSED",
        "k1_outcome": "FILLED", "k3_outcome": "MISSED",
    })
    opened.append("session_close", {"outcome": "ok"})
    witness = write_witness(tmp_path / "witness.md", [witness_line(store), witness_line(opened)])
    result = evaluate(tmp_path, registration, ledger, witness)
    assert result.filled_entry_intents == ()
    assert "entry_coverage_not_met" in result.defects


def test_overfill_oversell_terminal_reservation_and_cash_recompute_are_not_pass(tmp_path):
    registration, ledger, store, _ = open_started(tmp_path)
    opened = EvidenceStore.open(tmp_path / "evidence", run_id=RUN, session_id=f"s-{SESSION:%Y%m%d}")
    opened.append("signal", {
        "signal_id": "sig-a", "symbol": "AAA", "isin": ISIN_A, "series": "EQ",
        "as_of_date": SESSION.isoformat(),
        "strategy_sha256": "a" * 64, "params_sha256": "b" * 64, "dataset_sha256": "c" * 64,
        "universe_sha256": "d" * 64, "band_sha256": "e" * 64, "tick_sha256": "f" * 64,
        "limits_sha256": "1" * 64, "cost_sha256": "2" * 64, "scenario_sha256": "3" * 64,
    })
    opened.append("intent", {
        "intent_id": "i-buy", "signal_id": "sig-a", "leg": "entry", "intent_sha256": "a" * 64,
        "symbol": "AAA", "nse_symbol": "AAA", "side": "BUY", "quantity": "5", "limit_price": "100",
    })
    opened.append("reservation", {"intent_id": "i-buy", "reservation_created_at": "2026-11-10T04:00:00Z"})
    opened.append("booking_intent", {
        "intent_id": "i-buy", "booking_id": "bk-over", "cumulative_quantity": "6", "price": "100", "charges": "0",
        "schedule_sha256": "a" * 64, "scenario_set_sha256": "b" * 64, "attempt_id": "att-1",
    })
    opened.append("booking_done", {"intent_id": "i-buy", "booking_id": "bk-over", "ledger_event_id": 1})
    opened.append("expiry", {"intent_id": "i-buy", "reason": "day_expiry"})
    opened.append("booking_intent", {
        "intent_id": "i-buy", "booking_id": "bk-after-exp", "cumulative_quantity": "1", "price": "100", "charges": "0",
        "schedule_sha256": "a" * 64, "scenario_set_sha256": "b" * 64, "attempt_id": "att-2",
    })
    opened.append("intent", {
        "intent_id": "i-sell", "signal_id": "sig-a", "leg": "exit", "intent_sha256": "b" * 64,
        "symbol": "AAA", "nse_symbol": "AAA", "side": "SELL", "quantity": "1", "limit_price": "100",
    })
    opened.append("reservation", {"intent_id": "i-sell", "reservation_created_at": "2026-11-10T04:01:00Z"})
    opened.append("booking_intent", {
        "intent_id": "i-sell", "booking_id": "bk-os", "cumulative_quantity": "1", "price": "100", "charges": "0",
        "schedule_sha256": "a" * 64, "scenario_set_sha256": "b" * 64, "attempt_id": "att-3",
    })
    opened.append("booking_done", {"intent_id": "i-sell", "booking_id": "bk-os", "ledger_event_id": 2})
    opened.append("session_close", {"outcome": "ok"})
    witness = write_witness(tmp_path / "witness.md", [witness_line(store), witness_line(opened)])
    result = evaluate(tmp_path, registration, ledger, witness)
    assert result.verdict == "NOT PASS"
    assert "overfill:i-buy" in result.defects
    assert "terminal_reservation_booking:i-buy" in result.defects
    assert "oversell:i-sell" in result.defects


def test_decimal_cash_recompute_and_conflicting_payload_are_not_pass(tmp_path):
    registration, ledger, store, _ = open_started(tmp_path)
    opened = EvidenceStore.open(tmp_path / "evidence", run_id=RUN, session_id=f"s-{SESSION:%Y%m%d}")
    opened.append("signal", {
        "signal_id": "sig-a", "symbol": "AAA", "isin": ISIN_A, "series": "EQ",
        "as_of_date": SESSION.isoformat(),
        "strategy_sha256": "a" * 64, "params_sha256": "b" * 64, "dataset_sha256": "c" * 64,
        "universe_sha256": "d" * 64, "band_sha256": "e" * 64, "tick_sha256": "f" * 64,
        "limits_sha256": "1" * 64, "cost_sha256": "2" * 64, "scenario_sha256": "3" * 64,
    })
    opened.append("intent", {
        "intent_id": "i-1", "signal_id": "sig-a", "leg": "entry", "intent_sha256": "a" * 64,
        "symbol": "AAA", "nse_symbol": "AAA", "side": "BUY", "quantity": "2", "limit_price": "100",
    })
    opened.append("reservation", {"intent_id": "i-1", "reservation_created_at": "2026-11-10T04:00:00Z"})
    opened.append("booking_intent", {
        "intent_id": "i-1", "booking_id": "bk-1", "cumulative_quantity": "2", "price": "99.50", "charges": "1.25",
        "schedule_sha256": "a" * 64, "scenario_set_sha256": "b" * 64, "attempt_id": "att-1",
    })
    opened.append("booking_done", {"intent_id": "i-1", "booking_id": "bk-1", "ledger_event_id": 1})
    opened.append("fill_result", {
        "intent_id": "i-1", "attempt_id": "att-1", "outcome": "FILLED",
        "k1_outcome": "FILLED", "k3_outcome": "FILLED",
    })
    opened.append("session_close", {"outcome": "ok"})
    # Plant conflicting payload in ledger simulated_fills (price 99.00 vs evidence 99.50).
    import sqlite3
    conn = sqlite3.connect(ledger)
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute(
        "INSERT INTO simulated_fills (booking_id, proposal_id, workspace, side, ticker, delta_quantity, "
        "cumulative_quantity, price, gross, charges, net_cash_out, realised_pnl, schedule_sha256, "
        "scenario_set_sha256, attempt_id, payload_sha256, created_at) "
        "VALUES ('bk-1','i-1','india','BUY','NSE:CASH:AAA','2','2','99.00','198.00','1.25','199.25','0', ?, ?, 'att-1', ?, '2026-11-10T09:00:00Z')",
        ("a" * 64, "b" * 64, "c" * 64),
    )
    conn.commit()
    conn.close()
    witness = write_witness(tmp_path / "witness.md", [witness_line(store), witness_line(opened)])
    result = evaluate(tmp_path, registration, ledger, witness)
    assert result.verdict == "NOT PASS"
    assert "account_recompute_cash_mismatch" in result.defects
    assert "booking_payload_mismatch:bk-1" in result.defects
    assert result.recomputed_cash == Decimal("50000") - Decimal("200.25")


def test_claim_wording_helper_raises_and_replay_pass_closes_d24_gate(tmp_path):
    from shadow_india.acceptance import AcceptanceRefused, _assert_no_forbidden_claim
    from dataclasses import replace

    with pytest.raises(AcceptanceRefused) as caught:
        _assert_no_forbidden_claim("This proves the full pipeline works.")
    assert caught.value.code == "forbidden_claim_wording"

    registration, ledger, witness = seed_sessions(tmp_path, 1)
    result = evaluate(tmp_path, registration, ledger, witness)
    passed_replay = replace(result.replay, verdict="PASS", reasons=(), missing=())
    gate = render_entry_gate_report(replace(result, replay=passed_replay))
    assert "shadow-state gap closed by the 64 D-23 replay passing" in gate
    assert result.d06_label in gate
    assert "full pipeline" not in gate.casefold()
