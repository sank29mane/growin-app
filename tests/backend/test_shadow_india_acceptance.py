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
    _match_booking_fill,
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
        lines.append("procedure_version: none")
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
        lines += [
            f"s-{day:%Y%m%d}",
            witness_line(opened),
            "snapshot_sha256: none",
            "index_sha256: none",
            "procedure_version: none",
        ]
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
        lines += [
            f"s-{day:%Y%m%d}",
            witness_line(opened),
            "snapshot_sha256: none",
            "index_sha256: none",
            "procedure_version: none",
        ]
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


def _signal_payload(signal_id: str, symbol: str, isin: str, day: date) -> dict[str, str]:
    return {
        "signal_id": signal_id,
        "symbol": symbol,
        "isin": isin,
        "series": "EQ",
        "as_of_date": day.isoformat(),
        "strategy_sha256": "a" * 64,
        "params_sha256": "b" * 64,
        "dataset_sha256": "c" * 64,
        "universe_sha256": "d" * 64,
        "band_sha256": "e" * 64,
        "tick_sha256": "f" * 64,
        "limits_sha256": "1" * 64,
        "cost_sha256": "2" * 64,
        "scenario_sha256": "3" * 64,
    }


def _append_k3_trade(
    store: EvidenceStore,
    ledger_path: Path,
    *,
    day: date,
    signal_id: str,
    intent_id: str,
    booking_id: str,
    attempt_id: str,
    symbol: str,
    isin: str,
    side: str,
    leg: str,
    qty: str,
    price: str,
    charges: str,
    limit_price: str | None = None,
    schedule_sha: str = "a" * 64,
    scenario_sha: str = "b" * 64,
    ledger_event_id: int = 1,
    include_fill: bool = True,
    fill_after_booking: bool = False,
    fill_k3_outcome: str | None = "FILLED",
    include_k3_qty: bool = True,
    fill_outcome: str = "FILLED",
    fill_attempt_id: str | None = None,
    fill_qty: str | None = None,
    fill_price: str | None = None,
    fill_charges: str | None = None,
    fill_schedule_sha: str | None = None,
    write_signal: bool = True,
    update_ledger: bool = True,
    realised_pnl: str = "0",
) -> None:
    if write_signal:
        store.append("signal", _signal_payload(signal_id, symbol, isin, day))
    store.append(
        "intent",
        {
            "intent_id": intent_id,
            "signal_id": signal_id,
            "leg": leg,
            "intent_sha256": "a" * 64,
            "symbol": symbol,
            "nse_symbol": symbol,
            "side": side,
            "quantity": qty,
            "limit_price": limit_price or price,
        },
    )
    store.append("reservation", {"intent_id": intent_id, "reservation_created_at": f"{day.isoformat()}T04:00:00Z"})
    fill_body: dict[str, object] = {
        "intent_id": intent_id,
        "attempt_id": fill_attempt_id if fill_attempt_id is not None else attempt_id,
        "outcome": fill_outcome,
        "filled_quantity": fill_qty if fill_qty is not None else qty,
        "price": fill_price if fill_price is not None else price,
        "charges": fill_charges if fill_charges is not None else charges,
        "schedule_sha256": fill_schedule_sha if fill_schedule_sha is not None else schedule_sha,
        "scenario_set_sha256": scenario_sha,
    }
    if fill_k3_outcome is not None:
        fill_body["k3_outcome"] = fill_k3_outcome
        if include_k3_qty:
            fill_body["k3_filled_quantity"] = fill_qty if fill_qty is not None else qty
    if include_fill and not fill_after_booking:
        store.append("fill_result", fill_body)
    store.append(
        "booking_intent",
        {
            "intent_id": intent_id,
            "booking_id": booking_id,
            "cumulative_quantity": qty,
            "price": price,
            "charges": charges,
            "schedule_sha256": schedule_sha,
            "scenario_set_sha256": scenario_sha,
            "attempt_id": attempt_id,
        },
    )
    store.append("booking_done", {"intent_id": intent_id, "booking_id": booking_id, "ledger_event_id": ledger_event_id})
    if include_fill and fill_after_booking:
        store.append("fill_result", fill_body)
    if update_ledger:
        import sqlite3

        d_qty = Decimal(qty)
        d_price = Decimal(price)
        d_charges = Decimal(charges)
        gross = d_qty * d_price
        net_out = (gross + d_charges) if side == "BUY" else -(gross - d_charges)
        conn = sqlite3.connect(ledger_path)
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            "INSERT INTO simulated_fills (booking_id, proposal_id, workspace, side, ticker, delta_quantity, "
            "cumulative_quantity, price, gross, charges, net_cash_out, realised_pnl, schedule_sha256, "
            "scenario_set_sha256, attempt_id, payload_sha256, created_at) "
            "VALUES (?, ?, 'india', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                booking_id,
                intent_id,
                side,
                f"NSE:CASH:{symbol}",
                str(d_qty),
                str(d_qty),
                str(d_price),
                str(gross),
                str(d_charges),
                str(net_out),
                realised_pnl,
                schedule_sha,
                scenario_sha,
                attempt_id,
                "c" * 64,
                f"{day.isoformat()}T09:00:00Z",
            ),
        )
        conn.execute(
            "INSERT INTO simulated_cash_events (event_id, workspace, proposal_id, kind, reserved_delta, cash_out_delta, created_at) "
            "VALUES (?, 'india', ?, ?, '0', ?, ?)",
            (
                f"ev-{booking_id}",
                intent_id,
                "BOOK_BUY" if side == "BUY" else "BOOK_SELL",
                str(net_out),
                f"{day.isoformat()}T09:00:00Z",
            ),
        )
        row = conn.execute("SELECT net_cash_out FROM simulated_cash WHERE singleton = 1").fetchone()
        new_net_out = Decimal(str(row[0])) + net_out
        conn.execute("UPDATE simulated_cash SET net_cash_out = ? WHERE singleton = 1", (str(new_net_out),))
        ticker = f"NSE:CASH:{symbol}"
        pos = conn.execute(
            "SELECT quantity, notional FROM paper_positions WHERE workspace = 'india' AND ticker = ?",
            (ticker,),
        ).fetchone()
        if side == "BUY":
            prev_q = Decimal(str(pos[0])) if pos else Decimal("0")
            prev_n = Decimal(str(pos[1])) if pos else Decimal("0")
            conn.execute(
                "INSERT OR REPLACE INTO paper_positions (workspace, account, currency, ticker, quantity, notional, updated_at) "
                "VALUES ('india', ?, 'INR', ?, ?, ?, ?)",
                (f"sim-{RUN}", ticker, str(prev_q + d_qty), str(prev_n + gross + d_charges), f"{day.isoformat()}T09:00:00Z"),
            )
        else:
            prev_q = Decimal(str(pos[0])) if pos else Decimal("0")
            new_q = prev_q - d_qty
            if new_q <= 0:
                conn.execute("DELETE FROM paper_positions WHERE workspace = 'india' AND ticker = ?", (ticker,))
            else:
                prev_n = Decimal(str(pos[1]))
                conn.execute(
                    "UPDATE paper_positions SET quantity = ?, notional = ?, updated_at = ? "
                    "WHERE workspace = 'india' AND ticker = ?",
                    (str(new_q), str(prev_n - prev_n * d_qty / prev_q), f"{day.isoformat()}T09:00:00Z", ticker),
                )
        conn.commit()
        conn.close()


def _none_witness_lines(store: EvidenceStore, day: date) -> list[str]:
    return [
        f"s-{day:%Y%m%d}",
        witness_line(store),
        "snapshot_sha256: none",
        "index_sha256: none",
        "procedure_version: none",
    ]


def test_booking_missing_k3_outcome_fails_and_does_not_count(tmp_path):
    """terra-r1-2: booking refuses fallback to generic outcome when k3_outcome is absent."""
    registration, ledger, store, _ = open_started(tmp_path)
    opened = EvidenceStore.open(tmp_path / "evidence", run_id=RUN, session_id=f"s-{SESSION:%Y%m%d}")
    _append_k3_trade(
        opened, ledger, day=SESSION, signal_id="sig-1", intent_id="i-1", booking_id="bk-1", attempt_id="att-1",
        symbol="AAA", isin=ISIN_A, side="BUY", leg="entry", qty="2", price="100", charges="1",
        fill_k3_outcome=None, fill_outcome="FILLED",
    )
    opened.append("mutation_check", {"qualifying": True, "as_of_date": SESSION.isoformat()})
    opened.append("session_close", {"outcome": "ok"})
    witness = write_witness(tmp_path / "witness.md", [witness_line(store), *_none_witness_lines(opened, SESSION)])
    result = evaluate(tmp_path, registration, ledger, witness)
    assert result.verdict == "NOT PASS"
    assert "booking_missing_k3_outcome:bk-1" in result.defects
    assert result.filled_entry_intents == ()


@pytest.mark.parametrize(
    ("override", "expected_defect"),
    [
        ({"fill_attempt_id": "att-other"}, "booking_attempt_mismatch:bk-1"),
        ({"fill_after_booking": True}, "booking_without_preceding_fill:bk-1"),
        ({"fill_price": "101"}, "booking_fill_payload_mismatch:bk-1"),
        ({"fill_charges": "2"}, "booking_fill_payload_mismatch:bk-1"),
        ({"fill_qty": "1"}, "booking_fill_payload_mismatch:bk-1"),
        ({"fill_schedule_sha": "9" * 64}, "booking_fill_payload_mismatch:bk-1"),
        ({"fill_k3_outcome": "MISSED"}, "booking_non_bookable_k3:bk-1"),
    ],
)
def test_booking_attempt_order_and_payload_mismatches_fail(tmp_path, override, expected_defect):
    """terra-r1-2: attempt ID, ordering, k3 bookability, and economic payload must match."""
    registration, ledger, store, _ = open_started(tmp_path)
    opened = EvidenceStore.open(tmp_path / "evidence", run_id=RUN, session_id=f"s-{SESSION:%Y%m%d}")
    _append_k3_trade(
        opened, ledger, day=SESSION, signal_id="sig-1", intent_id="i-1", booking_id="bk-1", attempt_id="att-1",
        symbol="AAA", isin=ISIN_A, side="BUY", leg="entry", qty="2", price="100", charges="1",
        **override,
    )
    opened.append("mutation_check", {"qualifying": True, "as_of_date": SESSION.isoformat()})
    opened.append("session_close", {"outcome": "ok"})
    witness = write_witness(tmp_path / "witness.md", [witness_line(store), *_none_witness_lines(opened, SESSION)])
    result = evaluate(tmp_path, registration, ledger, witness)
    assert result.verdict == "NOT PASS"
    assert expected_defect in result.defects
    assert result.filled_entry_intents == ()


def test_unbacked_sell_booking_fails_and_does_not_count_as_exit(tmp_path):
    """terra-r1-2: SELL bookings also require a preceding bookable k=3 fill result."""
    registration, ledger, store, _ = open_started(tmp_path)
    opened = EvidenceStore.open(tmp_path / "evidence", run_id=RUN, session_id=f"s-{SESSION:%Y%m%d}")
    _append_k3_trade(
        opened, ledger, day=SESSION, signal_id="sig-1", intent_id="i-buy", booking_id="bk-buy", attempt_id="att-buy",
        symbol="AAA", isin=ISIN_A, side="BUY", leg="entry", qty="2", price="100", charges="1",
    )
    _append_k3_trade(
        opened, ledger, day=SESSION, signal_id="sig-1", intent_id="i-sell", booking_id="bk-sell", attempt_id="att-sell",
        symbol="AAA", isin=ISIN_A, side="SELL", leg="exit", qty="2", price="110", charges="1",
        include_fill=False, write_signal=False, ledger_event_id=2, realised_pnl="18",
    )
    opened.append("mutation_check", {"qualifying": True, "as_of_date": SESSION.isoformat()})
    opened.append("session_close", {"outcome": "ok"})
    witness = write_witness(tmp_path / "witness.md", [witness_line(store), *_none_witness_lines(opened, SESSION)])
    result = evaluate(tmp_path, registration, ledger, witness)
    assert result.verdict == "NOT PASS"
    assert "booking_without_preceding_fill:bk-sell" in result.defects
    assert result.filled_entry_intents == ("i-buy",)
    assert result.completed_exit_isins == ()


def test_valid_buy_sell_k3_flow_counts_entry_and_exit(tmp_path):
    """terra-r1-2: valid preceding k=3 BUY and SELL flow passes booking verification and counts coverage."""
    registration, ledger, store, _ = open_started(tmp_path)
    opened = EvidenceStore.open(tmp_path / "evidence", run_id=RUN, session_id=f"s-{SESSION:%Y%m%d}")
    _append_k3_trade(
        opened, ledger, day=SESSION, signal_id="sig-1", intent_id="i-buy", booking_id="bk-buy", attempt_id="att-buy",
        symbol="AAA", isin=ISIN_A, side="BUY", leg="entry", qty="2", price="100", charges="1",
    )
    _append_k3_trade(
        opened, ledger, day=SESSION, signal_id="sig-1", intent_id="i-sell", booking_id="bk-sell", attempt_id="att-sell",
        symbol="AAA", isin=ISIN_A, side="SELL", leg="exit", qty="2", price="110", charges="1",
        write_signal=False, ledger_event_id=2, realised_pnl="18",
    )
    opened.append("mutation_check", {"qualifying": True, "as_of_date": SESSION.isoformat()})
    opened.append("session_close", {"outcome": "ok"})
    witness = write_witness(tmp_path / "witness.md", [witness_line(store), *_none_witness_lines(opened, SESSION)])
    result = evaluate(tmp_path, registration, ledger, witness)
    assert result.filled_entry_intents == ("i-buy",)
    assert result.completed_exit_isins == (ISIN_A,)
    assert not any(d.startswith("booking_") for d in result.defects)
    assert not any(d.startswith("cas_witness_") for d in result.defects)
    assert "account_recompute_cash_mismatch" not in result.defects
    assert "account_recompute_positions_mismatch" not in result.defects
    assert "account_recompute_realised_pnl_mismatch" not in result.defects
    assert result.recomputed_realised_pnl == Decimal("18")


@pytest.mark.parametrize("exclusion", ["paused", "sl9_excluded", "cas_incomplete", "unclosed", "unwitnessed"])
def test_non_qualifying_sessions_do_not_satisfy_entry_or_exit_coverage(tmp_path, exclusion):
    """terra-r1-3: coverage counts strictly eligible qualifying sessions even when duration >= 10."""
    registration, ledger, store, _ = open_started(tmp_path)
    root = tmp_path / "evidence"
    lines = [witness_line(store)]

    # Seed 10 qualifying duration sessions with no fills.
    for index in range(10):
        day = SESSION + timedelta(days=index)
        opened = append_session(root, day)
        lines.extend(_none_witness_lines(opened, day))

    # Add 3 distinct BUY entries and 2 completed SELL exits on excluded sessions.
    trades = (("AAA", ISIN_A), ("BBB", ISIN_B), ("CCC", ISIN_C))
    ev_id = 1
    for i, (sym, isin) in enumerate(trades):
        day = SESSION + timedelta(days=20 + i)
        opened = EvidenceStore.open(root, run_id=RUN, session_id=f"s-{day:%Y%m%d}")
        if exclusion == "paused":
            opened.append("pause", {"event": "stale_data", "scope": "all", "reason": "bars stale"})
        opened.append("non_evaluation_day", {"as_of_date": day.isoformat(), "reason": "cadence"})
        if exclusion == "sl9_excluded":
            opened.append("session_excluded", {"code": "mint_ambiguous", "excluded_from_qualification": True})
            opened.append("attempt_inconclusive", {"intent_id": f"mint-{i}", "code": "mint_ambiguous"})
        _append_k3_trade(
            opened, ledger, day=day, signal_id=f"sig-{sym}", intent_id=f"i-buy-{sym}",
            booking_id=f"bk-buy-{sym}", attempt_id=f"att-buy-{sym}",
            symbol=sym, isin=isin, side="BUY", leg="entry", qty="2", price="100", charges="1",
            ledger_event_id=ev_id,
        )
        ev_id += 1
        if i < 2:
            _append_k3_trade(
                opened, ledger, day=day, signal_id=f"sig-{sym}", intent_id=f"i-sell-{sym}",
                booking_id=f"bk-sell-{sym}", attempt_id=f"att-sell-{sym}",
                symbol=sym, isin=isin, side="SELL", leg="exit", qty="2", price="110", charges="1",
                write_signal=False, ledger_event_id=ev_id, realised_pnl="18",
            )
            ev_id += 1
        if exclusion == "cas_incomplete":
            opened.append("fill_result", {
                "intent_id": f"inc-{i}", "attempt_id": f"att-inc-{i}", "outcome": "INCONCLUSIVE",
                "reason": "session_scope_unknown", "cas_class": "session_scope_unknown",
            })
        opened.append("mutation_check", {"qualifying": True, "as_of_date": day.isoformat()})
        if exclusion != "unclosed":
            opened.append("session_close", {"outcome": "paused" if exclusion == "paused" else "ok"})
        if exclusion != "unwitnessed":
            lines.extend(_none_witness_lines(opened, day))

    witness = write_witness(tmp_path / "witness.md", lines)
    result = evaluate(tmp_path, registration, ledger, witness)
    assert len(result.qualifying_sessions) == 10
    assert "qualifying_duration_not_met" not in result.defects
    assert result.filled_entry_intents == ()
    assert result.completed_exit_isins == ()
    assert "entry_coverage_not_met" in result.defects
    assert "exit_coverage_not_met" in result.defects
    assert result.verdict == "NOT PASS"


@pytest.mark.parametrize(
    ("pin_lines", "expected_defects"),
    [
        ([], ("cas_witness_snapshot_missing", "cas_witness_index_missing", "cas_witness_procedure_missing")),
        (["snapshot"], ("cas_witness_index_missing", "cas_witness_procedure_missing")),
        (["snapshot", "index"], ("cas_witness_procedure_missing",)),
        (["snapshot", "index", "procedure"], ()),
    ],
)
def test_cas_witness_close_head_only_and_partial_rows_fail_closed(tmp_path, monkeypatch, pin_lines, expected_defects):
    """terra-r1-4: resolved CAS sessions require the full (close head, snapshot, index, procedure_version) tuple."""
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
        "cas_class": "cas", "snapshot_sha256": imported.raw_sha256, "index_sha256": imported.index_sha256,
        "procedure_version": 1, "spec_sha256": verified.spec_sha256, "impl_sha256": verified.impl_sha256,
        "icici_snapshot_sha256": world.icici_sha[cas.D], "icici_row_sha256": "1" * 64,
    })
    opened.append("mutation_check", {"qualifying": True})
    opened.append("session_close", {"outcome": "ok"})
    w_lines = [witness_line(store), f"s-{day:%Y%m%d}", witness_line(opened)]
    if "snapshot" in pin_lines:
        w_lines.append(f"snapshot_sha256: {imported.raw_sha256}")
    if "index" in pin_lines:
        w_lines.append(f"index_sha256: {imported.index_sha256}")
    if "procedure" in pin_lines:
        w_lines.append("procedure_version: 1")
    witness = write_witness(tmp_path / "witness.md", w_lines)
    result = evaluate(tmp_path, registration, ledger, witness, cas_root=world.root)
    if expected_defects:
        assert result.verdict == "NOT PASS"
        for prefix in expected_defects:
            assert any(d.startswith(prefix) for d in result.defects), (prefix, result.defects)
    else:
        assert not any(d.startswith("cas_witness_") for d in result.defects), result.defects


def test_cas_witness_partial_or_conflicting_none_tuple_fails_closed(tmp_path):
    """terra-r1-4: unresolved sessions require an explicit, consistent none tuple."""
    registration, ledger, store, _ = open_started(tmp_path)
    start_witness = witness_line(store)
    root = tmp_path / "evidence"
    day1 = SESSION
    day2 = SESSION + timedelta(days=1)
    s1 = append_session(root, day1, incomplete=True)
    s1_witness = witness_line(s1)
    s2 = append_session(root, day2, incomplete=True)
    s2_witness = witness_line(s2)
    witness = write_witness(
        tmp_path / "witness.md",
        [
            start_witness,
            f"s-{day1:%Y%m%d}", s1_witness,
            "snapshot_sha256: none",
            "index_sha256: none",
            # missing procedure_version: none
            f"s-{day2:%Y%m%d}", s2_witness,
            "snapshot_sha256: none",
            f"index_sha256: {'a' * 64}",
            "procedure_version: none",
        ],
    )
    result = evaluate(tmp_path, registration, ledger, witness)
    assert result.verdict == "NOT PASS"
    assert not any(d.startswith("cas_witness_close_head_missing:") for d in result.defects)
    assert f"cas_witness_incomplete_none_tuple:s-{day1:%Y%m%d}" in result.defects
    assert f"cas_witness_incomplete_none_tuple:s-{day2:%Y%m%d}" in result.defects


def test_booking_missing_k3_filled_quantity_fails_and_does_not_count(tmp_path):
    """terra-r2-1: k3_filled_quantity must be explicit, valid, positive, non-bool, and match booking qty."""
    registration, ledger, store, _ = open_started(tmp_path)
    opened = EvidenceStore.open(tmp_path / "evidence", run_id=RUN, session_id=f"s-{SESSION:%Y%m%d}")
    _append_k3_trade(
        opened, ledger, day=SESSION, signal_id="sig-1", intent_id="i-buy", booking_id="bk-buy", attempt_id="att-buy",
        symbol="AAA", isin=ISIN_A, side="BUY", leg="entry", qty="2", price="100", charges="1",
        include_k3_qty=False,
    )
    _append_k3_trade(
        opened, ledger, day=SESSION, signal_id="sig-1", intent_id="i-sell", booking_id="bk-sell", attempt_id="att-sell",
        symbol="AAA", isin=ISIN_A, side="SELL", leg="exit", qty="2", price="110", charges="1",
        include_k3_qty=False, write_signal=False, ledger_event_id=2, realised_pnl="18",
    )
    opened.append("mutation_check", {"qualifying": True, "as_of_date": SESSION.isoformat()})
    opened.append("session_close", {"outcome": "ok"})
    witness = write_witness(tmp_path / "witness.md", [witness_line(store), *_none_witness_lines(opened, SESSION)])
    result = evaluate(tmp_path, registration, ledger, witness)
    assert result.verdict == "NOT PASS"
    assert "booking_fill_payload_mismatch:bk-buy" in result.defects
    assert "booking_fill_payload_mismatch:bk-sell" in result.defects
    assert result.filled_entry_intents == ()
    assert result.completed_exit_isins == ()

    # Direct check for null, bool, float, zero, negative, and malformed strings.
    b_intent = {
        "seq": 5, "attempt_id": "att-1",
        "schedule_sha256": "a" * 64, "scenario_set_sha256": "b" * 64,
    }
    for bad_qty in (None, True, False, 2.0, "0", "-2", "bad", ""):
        defects: list[str] = []
        prior_fill = {
            "seq": 4, "intent_id": "i-1", "attempt_id": "att-1",
            "k3_outcome": "FILLED", "filled_quantity": "2", "price": "100", "charges": "1",
            "schedule_sha256": "a" * 64, "scenario_set_sha256": "b" * 64,
            "k3_filled_quantity": bad_qty,
        }
        matched = _match_booking_fill(
            bid="bk-x", iid="i-1", b_intent=b_intent,
            cum_qty=Decimal("2"), price=Decimal("100"), charges=Decimal("1"),
            prior_fills=[prior_fill], defects=defects,
        )
        assert matched is None, bad_qty
        assert defects == ["booking_fill_payload_mismatch:bk-x"], bad_qty


def test_reopen_in_excluded_session_does_not_credit_earlier_qualifying_entry(tmp_path):
    """terra-r2-2: inventory provenance is FIFO-tracked so a qualifying SELL cannot credit a closed-out entry."""
    registration, ledger, store, _ = open_started(tmp_path)
    root = tmp_path / "evidence"
    lines = [witness_line(store)]

    # S1 (qualifying): BUY 2 AAA
    d1 = SESSION
    s1 = EvidenceStore.open(root, run_id=RUN, session_id=f"s-{d1:%Y%m%d}")
    s1.append("non_evaluation_day", {"as_of_date": d1.isoformat(), "reason": "cadence"})
    _append_k3_trade(
        s1, ledger, day=d1, signal_id="sig-1", intent_id="i-buy-1", booking_id="bk-buy-1", attempt_id="att-buy-1",
        symbol="AAA", isin=ISIN_A, side="BUY", leg="entry", qty="2", price="100", charges="1", ledger_event_id=1,
    )
    s1.append("mutation_check", {"qualifying": True, "as_of_date": d1.isoformat()})
    s1.append("session_close", {"outcome": "ok"})
    lines.extend(_none_witness_lines(s1, d1))

    # S2 (excluded): SELL 2 AAA (flat)
    d2 = SESSION + timedelta(days=1)
    s2 = EvidenceStore.open(root, run_id=RUN, session_id=f"s-{d2:%Y%m%d}")
    s2.append("session_excluded", {"code": "mint_ambiguous", "excluded_from_qualification": True})
    s2.append("non_evaluation_day", {"as_of_date": d2.isoformat(), "reason": "cadence"})
    _append_k3_trade(
        s2, ledger, day=d2, signal_id="sig-1", intent_id="i-sell-2", booking_id="bk-sell-2", attempt_id="att-sell-2",
        symbol="AAA", isin=ISIN_A, side="SELL", leg="exit", qty="2", price="105", charges="1",
        write_signal=False, ledger_event_id=2, realised_pnl="8",
    )
    s2.append("mutation_check", {"qualifying": True, "as_of_date": d2.isoformat()})
    s2.append("session_close", {"outcome": "ok"})
    lines.extend(_none_witness_lines(s2, d2))

    # S3 (excluded): BUY 2 AAA (reopen)
    d3 = SESSION + timedelta(days=2)
    s3 = EvidenceStore.open(root, run_id=RUN, session_id=f"s-{d3:%Y%m%d}")
    s3.append("session_excluded", {"code": "mint_ambiguous", "excluded_from_qualification": True})
    s3.append("non_evaluation_day", {"as_of_date": d3.isoformat(), "reason": "cadence"})
    _append_k3_trade(
        s3, ledger, day=d3, signal_id="sig-3", intent_id="i-buy-3", booking_id="bk-buy-3", attempt_id="att-buy-3",
        symbol="AAA", isin=ISIN_A, side="BUY", leg="entry", qty="2", price="102", charges="1", ledger_event_id=3,
    )
    s3.append("mutation_check", {"qualifying": True, "as_of_date": d3.isoformat()})
    s3.append("session_close", {"outcome": "ok"})
    lines.extend(_none_witness_lines(s3, d3))

    # S4 (qualifying): SELL 2 AAA (closes only the excluded S3 lot)
    d4 = SESSION + timedelta(days=3)
    s4 = EvidenceStore.open(root, run_id=RUN, session_id=f"s-{d4:%Y%m%d}")
    s4.append("non_evaluation_day", {"as_of_date": d4.isoformat(), "reason": "cadence"})
    _append_k3_trade(
        s4, ledger, day=d4, signal_id="sig-3", intent_id="i-sell-4", booking_id="bk-sell-4", attempt_id="att-sell-4",
        symbol="AAA", isin=ISIN_A, side="SELL", leg="exit", qty="2", price="110", charges="1",
        write_signal=False, ledger_event_id=4, realised_pnl="14",
    )
    s4.append("mutation_check", {"qualifying": True, "as_of_date": d4.isoformat()})
    s4.append("session_close", {"outcome": "ok"})
    lines.extend(_none_witness_lines(s4, d4))

    witness = write_witness(tmp_path / "witness.md", lines)
    result = evaluate(tmp_path, registration, ledger, witness)
    assert result.verdict == "NOT PASS"
    assert set(result.qualifying_sessions) == {f"s-{d1:%Y%m%d}", f"s-{d4:%Y%m%d}"}
    assert set(result.excluded_sessions) == {f"s-{d2:%Y%m%d}", f"s-{d3:%Y%m%d}"}
    assert not any(d.startswith("booking_") for d in result.defects)
    assert "account_recompute_cash_mismatch" not in result.defects
    assert "account_recompute_positions_mismatch" not in result.defects
    assert "account_recompute_realised_pnl_mismatch" not in result.defects
    assert result.filled_entry_intents == ("i-buy-1",)
    assert result.completed_exit_isins == ()
    assert "exit_coverage_not_met" in result.defects


def test_partial_close_and_mixed_lot_provenance(tmp_path):
    """terra-r2-2: qualifying partial closes count when flat; mixed excluded+qualifying lots do not."""
    registration, ledger, store, _ = open_started(tmp_path)
    root = tmp_path / "evidence"
    lines = [witness_line(store)]

    # ISIN_A: qualifying BUY 2 -> qualifying SELL 1 -> qualifying SELL 1 (counts!)
    d1 = SESSION
    s1 = EvidenceStore.open(root, run_id=RUN, session_id=f"s-{d1:%Y%m%d}")
    s1.append("non_evaluation_day", {"as_of_date": d1.isoformat(), "reason": "cadence"})
    _append_k3_trade(
        s1, ledger, day=d1, signal_id="sig-a", intent_id="i-a-buy", booking_id="bk-a-buy", attempt_id="att-a-buy",
        symbol="AAA", isin=ISIN_A, side="BUY", leg="entry", qty="2", price="100", charges="1", ledger_event_id=1,
    )
    _append_k3_trade(
        s1, ledger, day=d1, signal_id="sig-b", intent_id="i-b-buy", booking_id="bk-b-buy", attempt_id="att-b-buy",
        symbol="BBB", isin=ISIN_B, side="BUY", leg="entry", qty="1", price="50", charges="1", ledger_event_id=2,
    )
    s1.append("mutation_check", {"qualifying": True, "as_of_date": d1.isoformat()})
    s1.append("session_close", {"outcome": "ok"})
    lines.extend(_none_witness_lines(s1, d1))

    # Excluded session adds 1 share of BBB (taints BBB).
    d2 = SESSION + timedelta(days=1)
    s2 = EvidenceStore.open(root, run_id=RUN, session_id=f"s-{d2:%Y%m%d}")
    s2.append("session_excluded", {"code": "mint_ambiguous", "excluded_from_qualification": True})
    s2.append("non_evaluation_day", {"as_of_date": d2.isoformat(), "reason": "cadence"})
    _append_k3_trade(
        s2, ledger, day=d2, signal_id="sig-b2", intent_id="i-b-buy2", booking_id="bk-b-buy2", attempt_id="att-b-buy2",
        symbol="BBB", isin=ISIN_B, side="BUY", leg="entry", qty="1", price="52", charges="1", ledger_event_id=3,
    )
    s2.append("mutation_check", {"qualifying": True, "as_of_date": d2.isoformat()})
    s2.append("session_close", {"outcome": "ok"})
    lines.extend(_none_witness_lines(s2, d2))

    # Qualifying partial close of AAA (1 of 2).
    d3 = SESSION + timedelta(days=2)
    s3 = EvidenceStore.open(root, run_id=RUN, session_id=f"s-{d3:%Y%m%d}")
    s3.append("non_evaluation_day", {"as_of_date": d3.isoformat(), "reason": "cadence"})
    _append_k3_trade(
        s3, ledger, day=d3, signal_id="sig-a", intent_id="i-a-sell1", booking_id="bk-a-sell1", attempt_id="att-a-sell1",
        symbol="AAA", isin=ISIN_A, side="SELL", leg="exit", qty="1", price="110", charges="0.5",
        write_signal=False, ledger_event_id=4, realised_pnl="9",
    )
    s3.append("mutation_check", {"qualifying": True, "as_of_date": d3.isoformat()})
    s3.append("session_close", {"outcome": "ok"})
    lines.extend(_none_witness_lines(s3, d3))

    # Qualifying final close of AAA (remaining 1 -> counts) and mixed close of BBB (2 -> tainted, does NOT count).
    d4 = SESSION + timedelta(days=3)
    s4 = EvidenceStore.open(root, run_id=RUN, session_id=f"s-{d4:%Y%m%d}")
    s4.append("non_evaluation_day", {"as_of_date": d4.isoformat(), "reason": "cadence"})
    _append_k3_trade(
        s4, ledger, day=d4, signal_id="sig-a", intent_id="i-a-sell2", booking_id="bk-a-sell2", attempt_id="att-a-sell2",
        symbol="AAA", isin=ISIN_A, side="SELL", leg="exit", qty="1", price="110", charges="0.5",
        write_signal=False, ledger_event_id=5, realised_pnl="9",
    )
    _append_k3_trade(
        s4, ledger, day=d4, signal_id="sig-b", intent_id="i-b-sell", booking_id="bk-b-sell", attempt_id="att-b-sell",
        symbol="BBB", isin=ISIN_B, side="SELL", leg="exit", qty="2", price="60", charges="1",
        write_signal=False, ledger_event_id=6, realised_pnl="15",
    )
    s4.append("mutation_check", {"qualifying": True, "as_of_date": d4.isoformat()})
    s4.append("session_close", {"outcome": "ok"})
    lines.extend(_none_witness_lines(s4, d4))

    witness = write_witness(tmp_path / "witness.md", lines)
    result = evaluate(tmp_path, registration, ledger, witness)
    assert set(result.qualifying_sessions) == {f"s-{d1:%Y%m%d}", f"s-{d3:%Y%m%d}", f"s-{d4:%Y%m%d}"}
    assert set(result.excluded_sessions) == {f"s-{d2:%Y%m%d}"}
    assert not any(d.startswith("booking_") for d in result.defects)
    assert result.filled_entry_intents == ("i-a-buy", "i-b-buy")
    assert result.completed_exit_isins == (ISIN_A,)


@pytest.mark.parametrize(
    "bad_line_kind",
    [
        "snap_none",
        "snap_other_hex",
        "snap_malformed",
        "snap_empty",
        "idx_none",
        "pv_conflict",
        "pv_none",
    ],
)
def test_cas_witness_same_line_pin_conflict_or_malformed_fails_closed(tmp_path, monkeypatch, bad_line_kind):
    """terra-r2-3: multiple occurrences or malformed pin values on one witness line set pin_conflict."""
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
        "cas_class": "cas", "snapshot_sha256": imported.raw_sha256, "index_sha256": imported.index_sha256,
        "procedure_version": 1, "spec_sha256": verified.spec_sha256, "impl_sha256": verified.impl_sha256,
        "icici_snapshot_sha256": world.icici_sha[cas.D], "icici_row_sha256": "1" * 64,
    })
    opened.append("mutation_check", {"qualifying": True})
    opened.append("session_close", {"outcome": "ok"})

    snap_line = f"snapshot_sha256={imported.raw_sha256}"
    idx_line = f"index_sha256={imported.index_sha256}"
    pv_line = "procedure_version=1"
    if bad_line_kind == "snap_none":
        snap_line = f"snapshot_sha256={imported.raw_sha256} snapshot_sha256=none"
    elif bad_line_kind == "snap_other_hex":
        snap_line = f"snapshot_sha256={imported.raw_sha256} snapshot_sha256={'b' * 64}"
    elif bad_line_kind == "snap_malformed":
        snap_line = f"snapshot_sha256={imported.raw_sha256} snapshot_sha256=nothex"
    elif bad_line_kind == "snap_empty":
        snap_line = f"snapshot_sha256={imported.raw_sha256} snapshot_sha256="
    elif bad_line_kind == "idx_none":
        idx_line = f"index_sha256={imported.index_sha256} index_sha256=none"
    elif bad_line_kind == "pv_conflict":
        pv_line = "procedure_version=1 procedure_version=2"
    elif bad_line_kind == "pv_none":
        pv_line = "procedure_version=1 procedure_version=none"

    witness = write_witness(
        tmp_path / "witness.md",
        [witness_line(store), f"s-{day:%Y%m%d}", witness_line(opened), snap_line, idx_line, pv_line],
    )
    result = evaluate(tmp_path, registration, ledger, witness, cas_root=world.root)
    assert result.verdict == "NOT PASS"
    assert f"cas_witness_pin_conflict:s-{day:%Y%m%d}" in result.defects
