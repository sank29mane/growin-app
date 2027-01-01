"""Phase 64-05 Task 2: QP hash and predicate checks, start-run, and qualify-check."""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from costs.cas_class import entry_sha256
from costs import cas_class
from pilot_data import cas_snapshots
from shadow_india.admission import open_simulation_ledger, simulation_ledger_path
from shadow_india.evidence import EvidenceStore
from shadow_india.qualify import (
    EXPECTED_64_02_BREAK_PROOFS,
    QualifyRefused,
    start_run,
    verify_registration,
)
from shadow_india import __main__ as cli

FIXED = datetime(2026, 11, 10, 4, 0, tzinfo=timezone.utc)
RUN = "qual1"
SESSION = date(2026, 11, 10)
CODE = "a" * 40
MERGE = "b" * 40
DEPLOY = "c" * 40
U24_REF = hashlib.sha256(b"u24-circular").hexdigest()
SIZING = "shadow entries are 62's reference-close size further capped at the limit price, never larger than 62's"
COVERAGE = "three distinct filled entry intents and two completed exits of positions opened during that qualifying run"


def sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_hashed(folder: Path, name: str, data: bytes | str) -> dict[str, str]:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    path = folder / name
    path.write_bytes(raw)
    return {"path": name, "sha256": sha_bytes(raw)}


def procedure_log_bytes(*, version: int = 1, spec: str, impl: str, u24: str = "verified", revoked: bool = False) -> bytes:
    entry = {
        "procedure_version": version,
        "spec_sha256": spec,
        "impl_sha256": impl,
        "u24_status": u24,
        "u24_evidence_ref": U24_REF if u24 == "verified" else None,
        "operator_approval": {"line": "approved for the qualifying fixture", "date": "2026-11-04"},
        "prev_sha256": None,
    }
    entries = [entry]
    if revoked:
        entries.append({
            "revokes": version,
            "operator_approval": {"line": "revoked for the qualifying fixture", "date": "2026-11-05"},
            "prev_sha256": entry_sha256(entry),
        })
    return json.dumps({"schema": cas_class.CAS_PROCEDURE_SCHEMA, "entries": entries}).encode("utf-8")


def schedule_bytes(*, status: str = "final") -> bytes:
    lower = "0.90" if status == "final" else None
    doc = {
        "schema": "growin.costs.intraday_fill_scenarios/1",
        "version": "intraday-bar-limit-fills-2026-10-22.r1",
        "assumption_note": "Simulation assumptions, not evidence of actual fill probability.",
        "fill_price_rule": "at_limit",
        "interval": "1minute",
        "lifetime_end_ist": "15:15",
        "admission_rule": "label_minus_interval_ge_submission",
        "label_semantics": "unproven",
        "label_evidence_ref": None,
        "label_approval_ref": None,
        "gap_policy": "inconclusive",
        "volume_basis": "threshold_crossing_post_submission_ohlcv",
        "lower_bound_status": status,
        "volume_ratio_band": {
            "cas": {"lower": lower, "upper": "1.02"},
            "non_cas": {"lower": lower, "upper": "1.02"},
        },
        "day_check_window_ist": ["09:15", "15:35"],
        "price_range_tolerance_ticks": "1",
        "session_timing_version": "nse-closing-auction-2026-08-03",
        "continuous_end_ist": {"cas": "15:15", "non_cas": "15:30"},
        "no_band_single_price": "not_credited_ambiguous",
        "earliest_fetch_ist": "15:40",
        "latest_fetch_ist": "23:30",
        "next_day_fetch": None,
        "scenarios": [
            {"id": "base", "k_ticks": 1, "volume_participation": "0.01"},
            {"id": "adverse", "k_ticks": 2, "volume_participation": "0.005"},
            {"id": "pessimistic", "k_ticks": 3, "volume_participation": "0.0025"},
        ],
    }
    return json.dumps(doc).encode("utf-8")


def probe_text(*, post_close: bool = True, result: str = "PASS", ratio: str = "1.00") -> str:
    post = "## post-close\nRESULT PASS\nanswer S-2 daily sha256 verified rows 12 ratio 1.00 class cas procedure_version 1 u24_status verified\n" if post_close else ""
    return (
        "# pre-close\n"
        f"RESULT {result}\n"
        "answer S-1 intraday sha256 verified rows 20 ratio 1.00 class non_cas procedure_version 1 u24_status verified\n"
        f"{post}"
        f"ratio {ratio} class cas procedure_version 1 u24_status verified\n"
    )


def verification_text(*, status: str = "passed", drop: str | None = None) -> str:
    rows = ["| id | result |", "|---|---|"]
    for item in EXPECTED_64_02_BREAK_PROOFS:
        if item == drop:
            continue
        rows.append(f"| {item} | red then restored |")
    return f"---\nstatus: {status}\n---\n\n" + "\n".join(rows) + "\n"


def plumbing_text(*, sessions: int = 3, attestation: bool = True) -> str:
    blocks = []
    for index in range(1, sessions + 1):
        att = 'Attestation: "no place, modify or cancel today"' if attestation else "Attestation:"
        blocks.append(
            f"### Session {index}: 2026-11-0{index}\n"
            f"RESULT PASS\n"
            f"ICICI order book count: `0` | trade book count: `0`\n"
            f"{att}\n"
        )
    return "\n".join(blocks)


def checkers(*, proc_bytes: bytes | None = None) -> dict[str, Any]:
    spec, impl = cas_snapshots.running_identity()
    committed_proc = procedure_log_bytes(spec=spec, impl=impl) if proc_bytes is None else proc_bytes
    return {
        "running_identity_fn": lambda: (spec, impl),
        "ancestor_checker": lambda ancestor, descendant: ancestor == MERGE and descendant == CODE,
        "route_checker": lambda commit: commit == DEPLOY,
        "commit_file_fn": lambda commit, path: (
            b"backend/shadow_india/*\n" if path == ".github/safety-paths.txt" and commit == CODE
            else b"route /v1/bars/intraday\n" if path.endswith("app.py") and commit == DEPLOY
            else committed_proc if path == "backend/costs/schedules/nse_cas_procedure.json" and commit == CODE
            else None
        ),
    }


def write_registration(tmp_path: Path, **overrides: Any) -> Path:
    folder = tmp_path / "reg"
    folder.mkdir(parents=True, exist_ok=True)
    spec, impl = cas_snapshots.running_identity()
    params = hashlib.sha256(b"params").hexdigest()
    dataset = hashlib.sha256(b"dataset").hexdigest()
    criteria = hashlib.sha256(b"d19").hexdigest()
    dividend = hashlib.sha256(b"d20").hexdigest()
    verdict = {
        "kind": "holdout",
        "verdict": overrides.get("verdict", "PASS"),
        "passed": overrides.get("passed", True),
        "dataset_sha256": overrides.get("dataset_sha256", dataset),
        "params_sha256": params,
        "criteria_sha256": criteria,
        "dividend_events_sha256": dividend,
        "is_testkit": overrides.get("is_testkit", False),
    }
    files = {
        "holdout": write_hashed(folder, "holdout.json", json.dumps(verdict)),
        "design": write_hashed(folder, "design.md", "ANSWERED 2026-11-01 operator approval\n"),
        "probe": write_hashed(folder, "probe.md", overrides.get("probe", probe_text())),
        "schedule": write_hashed(folder, "schedule.json", overrides.get("schedule", schedule_bytes(status=overrides.get("lower_bound_status", "final")))),
        "procedure": write_hashed(folder, "nse_cas_procedure.json", overrides.get("procedure", procedure_log_bytes(spec=spec, impl=impl, u24=overrides.get("u24_status", "verified"), revoked=overrides.get("revoked", False)))),
        "ver64_02": write_hashed(folder, "64-02-VERIFICATION.md", overrides.get("ver64_02", verification_text(status=overrides.get("qp3_status", "passed"), drop=overrides.get("drop_bp")))),
        "doc63_05": write_hashed(folder, "63-05.md", "---\nstatus: passed\n---\n"),
        "doc63_06": write_hashed(folder, "63-06.md", "---\nstatus: complete\n---\n"),
        "doc61": write_hashed(folder, "61-stage3.md", "---\nstatus: passed\n---\n"),
        "orders": write_hashed(folder, "orders-check.json", json.dumps({"kill": overrides.get("kill", "blocked"), "halted": False, "account_mismatch": False})),
        "ver64_07": write_hashed(folder, "64-07.md", "---\nstatus: passed\n---\n"),
        "ver64_03": write_hashed(folder, "64-03.md", "---\nstatus: passed\n---\n"),
        "ver64_04": write_hashed(folder, "64-04.md", "---\nstatus: passed\n---\n"),
        "d09": write_hashed(folder, "d09.json", json.dumps({"passed": 12, "failed": 0, "head": CODE})),
        "plumbing": write_hashed(folder, "plumbing.md", overrides.get("plumbing", plumbing_text(sessions=overrides.get("plumbing_sessions", 3), attestation=overrides.get("attestation", True)))),
        "safety": write_hashed(folder, "safety-paths.txt", overrides.get("safety", "backend/shadow_india/*\n")),
    }
    spec_sha = overrides.get("spec_sha256", spec)
    impl_sha = overrides.get("impl_sha256", impl)
    signature = "" if overrides.get("unsigned") else "  line: operator signed the coverage registration\n  date: 2026-11-09\n"
    sizing = "" if overrides.get("no_sizing") else f"sizing_note: {SIZING}\n"
    text = f"""# coverage registration
```yaml
code_commit: {CODE}
params_sha256: {params}
dataset_sha256: {dataset}
{sizing}coverage_rule: {COVERAGE}
```
```yaml
qp: QP-1
holdout_verdict:
  path: holdout.json
  sha256: {files['holdout']['sha256']}
real_dataset_sha256: {dataset}
params_sha256: {params}
d19_criteria_sha256: {criteria}
d20_dividend_events_sha256: {dividend}
```
```yaml
qp: QP-2
design:
  path: design.md
  sha256: {files['design']['sha256']}
probe:
  path: probe.md
  sha256: {files['probe']['sha256']}
schedule:
  path: schedule.json
  sha256: {files['schedule']['sha256']}
deploy_commit: {DEPLOY}
```
```yaml
qp: QP-2b
procedure_version: {overrides.get("procedure_version", 1)}
procedure_log:
  path: nse_cas_procedure.json
  sha256: {files['procedure']['sha256']}
spec_sha256: {spec_sha}
impl_sha256: {impl_sha}
u24_status: {overrides.get("u24_status", "verified")}
```
```yaml
qp: QP-3
verification:
  path: 64-02-VERIFICATION.md
  sha256: {files['ver64_02']['sha256']}
merge_commit_64_02: {MERGE}
```
```yaml
qp: QP-4
doc_63_05:
  path: 63-05.md
  sha256: {files['doc63_05']['sha256']}
doc_63_06:
  path: 63-06.md
  sha256: {files['doc63_06']['sha256']}
doc_61_stage3:
  path: 61-stage3.md
  sha256: {files['doc61']['sha256']}
orders_check:
  path: orders-check.json
  sha256: {files['orders']['sha256']}
```
```yaml
qp: QP-5
ver_64_07:
  path: 64-07.md
  sha256: {files['ver64_07']['sha256']}
ver_64_03:
  path: 64-03.md
  sha256: {files['ver64_03']['sha256']}
ver_64_04:
  path: 64-04.md
  sha256: {files['ver64_04']['sha256']}
d09_exercise:
  path: d09.json
  sha256: {files['d09']['sha256']}
plumbing_log:
  path: plumbing.md
  sha256: {files['plumbing']['sha256']}
```
```yaml
qp: QP-6
operator_signature:
{signature}coverage_rule: {COVERAGE}
{sizing}```
```yaml
qp: QP-7
safety_paths:
  path: safety-paths.txt
  sha256: {files['safety']['sha256']}
pr_61_14:
  status: {overrides.get("pr_61_14", "merged")}
```
"""
    path = folder / "64-COVERAGE-REGISTRATION.md"
    path.write_text(text, encoding="utf-8")
    if overrides.get("alter_probe"):
        (folder / "probe.md").write_text(probe_text() + "tamper\n", encoding="utf-8")
    return path


def verify(path: Path, **kwargs: Any):
    return verify_registration(path, **{**checkers(), **kwargs})


def make_ledger(tmp_path: Path, run_id: str = RUN) -> Path:
    ledger = open_simulation_ledger(tmp_path / "sim", run_id, Decimal("50000"))
    ledger.close()
    return simulation_ledger_path(tmp_path / "sim", run_id)


def hashes_for(path: Path) -> dict[str, str]:
    verified = verify(path)
    return {"params_sha256": verified.params_sha256, "dataset_sha256": verified.dataset_sha256}


def test_qualify_check_passes_every_predicate_on_a_complete_registration(tmp_path):
    path = write_registration(tmp_path)
    verified = verify(path)
    assert verified.cas_procedure_version == 1
    assert verified.u24_status == "verified"
    assert verified.sizing_note


def test_altered_evidence_file_refuses_the_hash(tmp_path):
    path = write_registration(tmp_path, alter_probe=True)
    with pytest.raises(QualifyRefused) as caught:
        verify(path)
    assert caught.value.code == "QP_HASH_MISMATCH"


@pytest.mark.parametrize("change,field", [
    ({"verdict": "FAIL", "passed": False}, "verdict"),
    ({"verdict": "INCONCLUSIVE", "passed": False}, "verdict"),
    ({"is_testkit": True}, "dataset_sha256"),
    ({"dataset_sha256": hashlib.sha256(b"other").hexdigest()}, "dataset_sha256"),
])
def test_qp1_hashed_failure_still_refuses(tmp_path, change, field):
    path = write_registration(tmp_path, **change)
    with pytest.raises(QualifyRefused) as caught:
        verify(path)
    assert caught.value.code == "QP_1_NOT_MET" and caught.value.field == field


def test_qp1_other_params_sha256_refuses(tmp_path):
    path = write_registration(tmp_path)
    text = path.read_text(encoding="utf-8").replace(
        hashlib.sha256(b"params").hexdigest(), hashlib.sha256(b"other-params").hexdigest()
    )
    path.write_text(text, encoding="utf-8")
    with pytest.raises(QualifyRefused) as caught:
        verify(path)
    assert caught.value.code in {"QP_1_NOT_MET", "QP_HASH_MISMATCH"}


def test_qp2_missing_post_close_or_fail_or_ratio_refuses(tmp_path):
    for probe in (probe_text(post_close=False), probe_text(result="FAIL"), probe_text(ratio="1.03")):
        path = write_registration(tmp_path / probe[:12].replace(" ", "_").replace("#", ""), probe=probe)
        with pytest.raises(QualifyRefused) as caught:
            verify(path)
        assert caught.value.code == "QP_2_NOT_MET"


def test_qp3_gaps_found_or_missing_break_proof_refuses(tmp_path):
    path = write_registration(tmp_path / "gaps", qp3_status="gaps_found")
    with pytest.raises(QualifyRefused) as caught:
        verify(path)
    assert caught.value.code == "QP_3_NOT_MET" and caught.value.field == "status"
    path = write_registration(tmp_path / "drop", drop_bp="35")
    with pytest.raises(QualifyRefused) as caught:
        verify(path)
    assert caught.value.code == "QP_3_NOT_MET"


def test_qp2b_unapproved_or_revoked_refuses(tmp_path):
    path = write_registration(tmp_path / "revoked", revoked=True)
    with pytest.raises(QualifyRefused) as caught:
        verify(path)
    assert caught.value.code == "QP_2B_NOT_MET"
    path = write_registration(tmp_path / "missing", procedure_version=9)
    with pytest.raises(QualifyRefused) as caught:
        verify(path)
    assert caught.value.code == "QP_2B_NOT_MET"


def test_qp2b_spec_and_impl_mismatches_have_separate_reasons(tmp_path):
    spec, impl = cas_snapshots.running_identity()
    bad_spec = "a" * 63 + "0"
    bad_impl = "f" * 63 + "1"
    path = write_registration(tmp_path / "spec", spec_sha256=bad_spec)
    with pytest.raises(QualifyRefused) as caught:
        verify(path)
    assert caught.value.code == "procedure_spec_mismatch"
    path = write_registration(tmp_path / "impl", impl_sha256=bad_impl)
    with pytest.raises(QualifyRefused) as caught:
        verify(path)
    assert caught.value.code == "procedure_impl_mismatch"
    assert spec != bad_spec and impl != bad_impl


def test_u24_unverified_refuses(tmp_path):
    path = write_registration(tmp_path, u24_status="unverified")
    with pytest.raises(QualifyRefused) as caught:
        verify(path)
    assert caught.value.code == "QP_2B_NOT_MET" and caught.value.field == "u24_status"


def test_provisional_r15_lower_bound_refuses(tmp_path):
    path = write_registration(tmp_path, lower_bound_status="provisional")
    with pytest.raises(QualifyRefused) as caught:
        verify(path)
    assert caught.value.code == "QP_2_NOT_MET" and caught.value.field == "lower_bound_status"


def test_qp4_kill_enabled_or_unreadable_refuses(tmp_path):
    for kill in ("enabled", "unreadable"):
        path = write_registration(tmp_path / kill, kill=kill)
        with pytest.raises(QualifyRefused) as caught:
            verify(path)
        assert caught.value.code == "QP_4_NOT_MET" and caught.value.field == "kill"


def test_qp5_two_plumbing_sessions_or_missing_attestation_refuses(tmp_path):
    path = write_registration(tmp_path / "two", plumbing_sessions=2)
    with pytest.raises(QualifyRefused) as caught:
        verify(path)
    assert caught.value.code == "QP_5_NOT_MET"
    path = write_registration(tmp_path / "att", attestation=False)
    with pytest.raises(QualifyRefused) as caught:
        verify(path)
    assert caught.value.code == "QP_5_NOT_MET"


def test_qp6_unsigned_or_missing_sizing_note_refuses(tmp_path):
    path = write_registration(tmp_path / "unsigned", unsigned=True)
    with pytest.raises(QualifyRefused) as caught:
        verify(path)
    assert caught.value.code == "QP_6_NOT_MET"
    path = write_registration(tmp_path / "sizing", no_sizing=True)
    with pytest.raises(QualifyRefused) as caught:
        verify(path)
    assert caught.value.code == "sizing_note_missing"


def test_qp7_missing_safety_line_or_unmerged_61_14_refuses(tmp_path):
    path = write_registration(tmp_path / "safety", safety="# no shadow path\n")
    with pytest.raises(QualifyRefused) as caught:
        verify(path)
    assert caught.value.code == "QP_7_NOT_MET"
    path = write_registration(tmp_path / "open", pr_61_14="open")
    with pytest.raises(QualifyRefused) as caught:
        verify(path)
    assert caught.value.code == "QP_7_NOT_MET" and caught.value.field == "pr_61_14_status"


def test_start_run_writes_qualifying_start_and_refuses_a_second_open(tmp_path):
    path = write_registration(tmp_path)
    ledger = make_ledger(tmp_path)
    store, verified = start_run(
        tmp_path / "evidence",
        run_id=RUN,
        session_date=SESSION,
        registration_path=path,
        hashes=hashes_for(path),
        window_start=date(2026, 4, 1),
        build_commit="d" * 40,
        orders_sha256={"intent.py": "e" * 64},
        build_digest="f" * 64,
        mint_limits_sha256="1" * 64,
        ledger_path=ledger,
        clock=lambda: FIXED,
        **checkers(),
    )
    kinds = [row["kind"] for row in store.records()]
    assert kinds == ["run_start", "vm_build", "qualifying_start"]
    assert store.manifest.run_class == "qualifying"
    assert store.manifest.hashes["coverage_registration_sha256"] == verified.registration_sha256
    with pytest.raises(QualifyRefused) as caught:
        start_run(
            tmp_path / "evidence",
            run_id=RUN,
            session_date=SESSION,
            registration_path=path,
            hashes=hashes_for(path),
            window_start=date(2026, 4, 1),
            build_commit="d" * 40,
            orders_sha256={"intent.py": "e" * 64},
            build_digest="f" * 64,
            mint_limits_sha256="1" * 64,
            ledger_path=ledger,
            clock=lambda: FIXED,
            **checkers(),
        )
    assert caught.value.code == "run_exists"


def test_start_run_refuses_a_non_sim_account(tmp_path):
    path = write_registration(tmp_path)
    ledger = make_ledger(tmp_path, run_id="otherrun")
    with pytest.raises(QualifyRefused) as caught:
        start_run(
            tmp_path / "evidence",
            run_id=RUN,
            session_date=SESSION,
            registration_path=path,
            hashes=hashes_for(path),
            window_start=date(2026, 4, 1),
            build_commit="d" * 40,
            orders_sha256={"intent.py": "e" * 64},
            build_digest="f" * 64,
            mint_limits_sha256="1" * 64,
            ledger_path=ledger,
            clock=lambda: FIXED,
            **checkers(),
        )
    assert caught.value.code == "simulation_identity_invalid"


def test_start_run_refuses_requested_procedure_version_mismatch(tmp_path):
    path = write_registration(tmp_path)
    ledger = make_ledger(tmp_path)
    with pytest.raises(QualifyRefused) as caught:
        start_run(
            tmp_path / "evidence",
            run_id=RUN,
            session_date=SESSION,
            registration_path=path,
            hashes=hashes_for(path),
            window_start=date(2026, 4, 1),
            build_commit="d" * 40,
            orders_sha256={"intent.py": "e" * 64},
            build_digest="f" * 64,
            mint_limits_sha256="1" * 64,
            requested_cas_procedure_version=2,
            ledger_path=ledger,
            clock=lambda: FIXED,
            **checkers(),
        )
    assert caught.value.code == "cas_procedure_version_mismatch"


def test_cli_qualify_check_is_read_only(tmp_path, capsys):
    path = write_registration(tmp_path)
    # CLI uses git checkers against cwd; inject by calling the library through main after monkeypatch.
    code = cli.main(["qualify-check", "--registration", str(path), "--repo-root", str(tmp_path)])
    # Without a real git history the commit-pinned checks refuse; the command still writes nothing.
    assert code in (0, 1)
    assert list(tmp_path.glob("**/manifest.json")) == []


def test_earlier_unresolved_abort_blocks_start_run(tmp_path):
    path = write_registration(tmp_path)
    ledger = make_ledger(tmp_path)
    other = EvidenceStore.create(
        tmp_path / "evidence", run_id="oldrun", run_class="plumbing", session_id="s-20261101",
        hashes={"params_sha256": "a" * 64},
    )
    other.append("abort", {"event": "audit_corrupt", "reason": "chain break"})
    with pytest.raises(QualifyRefused) as caught:
        start_run(
            tmp_path / "evidence",
            run_id=RUN,
            session_date=SESSION,
            registration_path=path,
            hashes=hashes_for(path),
            window_start=date(2026, 4, 1),
            build_commit="d" * 40,
            orders_sha256={"intent.py": "e" * 64},
            build_digest="f" * 64,
            mint_limits_sha256="1" * 64,
            ledger_path=ledger,
            clock=lambda: FIXED,
            **checkers(),
        )
    assert caught.value.code == "earlier_unresolved_abort"


def test_qp1_policy_hashes_mismatch_refuses(tmp_path):
    path = write_registration(tmp_path)
    text = path.read_text(encoding="utf-8")
    for key in ("d19_criteria_sha256", "d20_dividend_events_sha256"):
        bad = text.replace(f"{key}: {hashlib.sha256(b'd19' if '19' in key else b'd20').hexdigest()}", f"{key}: {'9' * 64}")
        target = tmp_path / f"bad_{key}.md"
        target.write_text(bad, encoding="utf-8")
        with pytest.raises(QualifyRefused) as caught:
            verify(target)
        assert caught.value.code == "QP_1_NOT_MET"


def test_qp2_missing_sha_verified_or_zero_rows_or_below_lower_bound_refuses(tmp_path):
    missing_sha = probe_text().replace("sha256 verified ", "")
    zero_rows = probe_text().replace("rows 20", "rows 0")
    below_band = probe_text(ratio="0.85")
    for name, content in (("no_sha", missing_sha), ("zero_rows", zero_rows), ("below_band", below_band)):
        path = write_registration(tmp_path / name, probe=content)
        with pytest.raises(QualifyRefused) as caught:
            verify(path)
        assert caught.value.code == "QP_2_NOT_MET"


def test_qp2b_commit_procedure_log_revoked_or_missing_refuses(tmp_path):
    spec, impl = cas_snapshots.running_identity()
    path = write_registration(tmp_path / "ok")
    revoked_bytes = procedure_log_bytes(spec=spec, impl=impl, revoked=True)
    with pytest.raises(QualifyRefused) as caught:
        verify_registration(path, **checkers(proc_bytes=revoked_bytes))
    assert caught.value.code == "QP_2B_NOT_MET" and caught.value.field == "procedure_log_at_commit"
    custom = checkers()
    custom["commit_file_fn"] = lambda commit, p: (
        b"backend/shadow_india/*\n" if p == ".github/safety-paths.txt" and commit == CODE
        else b"route /v1/bars/intraday\n" if p.endswith("app.py") and commit == DEPLOY
        else None
    )
    with pytest.raises(QualifyRefused) as caught:
        verify_registration(path, **custom)
    assert caught.value.code == "QP_2B_NOT_MET" and caught.value.field == "procedure_log_at_commit"


def test_earlier_mutation_check_with_abort_text_blocks_start_run(tmp_path):
    """terra-r1-1: crash leaving mutation_check.abort_text without abort record blocks next run."""
    from shadow_india.qualify import check_no_unresolved_aborts

    path = write_registration(tmp_path)
    ledger = make_ledger(tmp_path)
    ev_root = tmp_path / "evidence"
    prior = EvidenceStore.create(
        ev_root,
        run_id="crashedrun",
        run_class="qualifying",
        session_id="s-20261101",
        hashes={"params_sha256": "a" * 64},
    )
    prior.append(
        "mutation_check",
        {"qualifying": False, "abort_text": "vm challenge observed before crash"},
    )
    with pytest.raises(QualifyRefused) as caught:
        start_run(
            ev_root,
            run_id=RUN,
            session_date=SESSION,
            registration_path=path,
            hashes=hashes_for(path),
            window_start=date(2026, 4, 1),
            build_commit="d" * 40,
            orders_sha256={"intent.py": "e" * 64},
            build_digest="f" * 64,
            mint_limits_sha256="1" * 64,
            ledger_path=ledger,
            clock=lambda: FIXED,
            **checkers(),
        )
    assert caught.value.code == "earlier_unresolved_abort"
    assert caught.value.field == "crashedrun"
    # Explicit operator resolution entry allows clearing it.
    check_no_unresolved_aborts(ev_root, {"crashedrun": "operator verified and resolved"})


def test_qp2_empty_pre_close_with_complete_post_close_refuses(tmp_path):
    """terra-r1-5: pre-close and post-close sections are validated separately."""
    cases = {
        "empty_pre": (
            "# pre-close\n\n"
            "## post-close\n"
            "RESULT PASS\n"
            "answer S-2 daily sha256 verified rows 12 ratio 1.00 class cas procedure_version 1 u24_status verified\n",
            "pre_close",
        ),
        "pre_no_calls": (
            "# pre-close\n"
            "RESULT PASS\n"
            "## post-close\n"
            "RESULT PASS\n"
            "answer S-2 daily sha256 verified rows 12 ratio 1.00 class cas procedure_version 1 u24_status verified\n",
            "pre_close",
        ),
        "pre_no_result": (
            "# pre-close\n"
            "answer S-1 intraday sha256 verified rows 20 ratio 1.00 class non_cas procedure_version 1 u24_status verified\n"
            "## post-close\n"
            "RESULT PASS\n"
            "answer S-2 daily sha256 verified rows 12 ratio 1.00 class cas procedure_version 1 u24_status verified\n",
            "pre_close",
        ),
        "post_no_result": (
            "# pre-close\n"
            "RESULT PASS\n"
            "answer S-1 intraday sha256 verified rows 20 ratio 1.00 class non_cas procedure_version 1 u24_status verified\n"
            "## post-close\n"
            "answer S-2 daily sha256 verified rows 12 ratio 1.00 class cas procedure_version 1 u24_status verified\n",
            "post_close",
        ),
        "post_no_calls": (
            "# pre-close\n"
            "RESULT PASS\n"
            "answer S-1 intraday sha256 verified rows 20 ratio 1.00 class non_cas procedure_version 1 u24_status verified\n"
            "## post-close\n"
            "RESULT PASS\n",
            "post_close",
        ),
    }
    for name, (content, expected_field) in cases.items():
        path = write_registration(tmp_path / name, probe=content)
        with pytest.raises(QualifyRefused) as caught:
            verify(path)
        assert caught.value.code == "QP_2_NOT_MET", name
        assert caught.value.field == expected_field, name


def test_qp2_duplicate_or_ambiguous_headings_and_trailing_section_refuse(tmp_path):
    """terra-r2-4: _probe_sections requires exactly one pre-close and one post-close heading, stopping at the next heading."""
    cases = {
        "valid_pre_empty_post_dup_pre": (
            "# pre-close\n"
            "RESULT PASS\n"
            "answer S-1 intraday sha256 verified rows 20 ratio 1.00 class non_cas procedure_version 1 u24_status verified\n"
            "## post-close\n\n"
            "## pre-close\n"
            "RESULT PASS\n"
            "answer S-2 daily sha256 verified rows 12 ratio 1.00 class cas procedure_version 1 u24_status verified\n",
            "pre_close",
        ),
        "dup_post": (
            "# pre-close\n"
            "RESULT PASS\n"
            "answer S-1 intraday sha256 verified rows 20 ratio 1.00 class non_cas procedure_version 1 u24_status verified\n"
            "## post-close\n"
            "RESULT PASS\n"
            "answer S-2 daily sha256 verified rows 12 ratio 1.00 class cas procedure_version 1 u24_status verified\n"
            "## post-close\n"
            "RESULT PASS\n"
            "answer S-2 daily sha256 verified rows 12 ratio 1.00 class cas procedure_version 1 u24_status verified\n",
            "post_close",
        ),
        "ambiguous_heading": (
            "# pre-close and post-close\n"
            "RESULT PASS\n"
            "answer S-1 intraday sha256 verified rows 20 ratio 1.00 class non_cas procedure_version 1 u24_status verified\n"
            "answer S-2 daily sha256 verified rows 12 ratio 1.00 class cas procedure_version 1 u24_status verified\n",
            "ambiguous_heading",
        ),
        "empty_post_with_trailing_notes": (
            "# pre-close\n"
            "RESULT PASS\n"
            "answer S-1 intraday sha256 verified rows 20 ratio 1.00 class non_cas procedure_version 1 u24_status verified\n"
            "## post-close\n\n"
            "## notes\n"
            "RESULT PASS\n"
            "answer S-2 daily sha256 verified rows 12 ratio 1.00 class cas procedure_version 1 u24_status verified\n",
            "post_close",
        ),
    }
    for name, (content, expected_field) in cases.items():
        path = write_registration(tmp_path / name, probe=content)
        with pytest.raises(QualifyRefused) as caught:
            verify(path)
        assert caught.value.code == "QP_2_NOT_MET", name
        assert caught.value.field == expected_field, name


def test_qp2_empty_post_close_followed_by_indented_atx_heading_refuses(tmp_path):
    """terra-r3-1: indented ATX heading (0..3 leading spaces) terminates an empty post-close section."""
    probe = (
        "# pre-close\n"
        "RESULT PASS\n"
        "answer S-1 intraday sha256 verified rows 20 ratio 1.00 class non_cas procedure_version 1 u24_status verified\n"
        "## post-close\n\n"
        "  ## notes\n"
        "RESULT PASS\n"
        "answer S-2 daily sha256 verified rows 12 ratio 1.00 class cas procedure_version 1 u24_status verified\n"
    )
    path = write_registration(tmp_path, probe=probe)
    with pytest.raises(QualifyRefused) as caught:
        verify(path)
    assert caught.value.code == "QP_2_NOT_MET"
    assert caught.value.field == "post_close"


def test_qp2_empty_post_close_followed_by_setext_heading_refuses(tmp_path):
    """terra-r3-1: setext heading (----- or =====) terminates an empty post-close section."""
    for name, underline in (("dashes", "-----"), ("equals", "=====")):
        probe = (
            "# pre-close\n"
            "RESULT PASS\n"
            "answer S-1 intraday sha256 verified rows 20 ratio 1.00 class non_cas procedure_version 1 u24_status verified\n"
            "## post-close\n\n"
            f"notes\n{underline}\n"
            "RESULT PASS\n"
            "answer S-2 daily sha256 verified rows 12 ratio 1.00 class cas procedure_version 1 u24_status verified\n"
        )
        path = write_registration(tmp_path / name, probe=probe)
        with pytest.raises(QualifyRefused) as caught:
            verify(path)
        assert caught.value.code == "QP_2_NOT_MET", name
        assert caught.value.field == "post_close", name


def test_qp2_indented_duplicate_pre_close_heading_refuses(tmp_path):
    """terra-r3-1: indented ATX duplicate pre-close heading is caught by duplicate detection."""
    probe = (
        "## pre-close\n"
        "RESULT PASS\n"
        "answer S-1 intraday sha256 verified rows 20 ratio 1.00 class non_cas procedure_version 1 u24_status verified\n"
        "## post-close\n"
        "RESULT PASS\n"
        "answer S-2 daily sha256 verified rows 12 ratio 1.00 class cas procedure_version 1 u24_status verified\n"
        "  ## pre-close\n"
        "RESULT PASS\n"
        "answer S-1 intraday sha256 verified rows 20 ratio 1.00 class non_cas procedure_version 1 u24_status verified\n"
    )
    path = write_registration(tmp_path, probe=probe)
    with pytest.raises(QualifyRefused) as caught:
        verify(path)
    assert caught.value.code == "QP_2_NOT_MET"
    assert caught.value.field == "pre_close"


def test_qp2_valid_pre_and_post_close_probe_passes(tmp_path):
    """terra-r3-1: normal valid pre-close and post-close probe still passes."""
    path = write_registration(tmp_path, probe=probe_text())
    verified = verify(path)
    assert verified.cas_procedure_version == 1


def test_start_run_partial_init_crash_leaves_no_wedged_dir_and_retries_cleanly(tmp_path, monkeypatch):
    """terra-r1-6: atomic staging avoids wedging run_id after mid-init crash and cleans stale staging dirs."""
    path = write_registration(tmp_path)
    ledger = make_ledger(tmp_path)
    ev_root = tmp_path / "evidence"

    real_append = EvidenceStore.append

    def crash_on_vm_build(self, kind, payload):
        if kind == "vm_build":
            raise RuntimeError("simulated mid-init crash")
        return real_append(self, kind, payload)

    monkeypatch.setattr(EvidenceStore, "append", crash_on_vm_build)
    with pytest.raises(RuntimeError, match="simulated mid-init crash"):
        start_run(
            ev_root,
            run_id=RUN,
            session_date=SESSION,
            registration_path=path,
            hashes=hashes_for(path),
            window_start=date(2026, 4, 1),
            build_commit="d" * 40,
            orders_sha256={"intent.py": "e" * 64},
            build_digest="f" * 64,
            mint_limits_sha256="1" * 64,
            ledger_path=ledger,
            clock=lambda: FIXED,
            **checkers(),
        )
    assert not (ev_root / RUN).exists()
    assert list(ev_root.glob(".staging-*")) == []

    # Simulate a leftover staging dir from a hard kill (dead PID) before retrying.
    stale = ev_root / f".staging-{RUN}-99999999-0"
    stale.mkdir(parents=True, mode=0o700)
    (stale / "partial").write_text("incomplete", encoding="utf-8")

    monkeypatch.setattr(EvidenceStore, "append", real_append)
    store, _verified = start_run(
        ev_root,
        run_id=RUN,
        session_date=SESSION,
        registration_path=path,
        hashes=hashes_for(path),
        window_start=date(2026, 4, 1),
        build_commit="d" * 40,
        orders_sha256={"intent.py": "e" * 64},
        build_digest="f" * 64,
        mint_limits_sha256="1" * 64,
        ledger_path=ledger,
        clock=lambda: FIXED,
        **checkers(),
    )
    assert [row["kind"] for row in store.records()] == ["run_start", "vm_build", "qualifying_start"]
    assert not stale.exists()
    assert list(ev_root.glob(".staging-*")) == []

    # Already-committed run still refuses without clobbering.
    with pytest.raises(QualifyRefused) as caught:
        start_run(
            ev_root,
            run_id=RUN,
            session_date=SESSION,
            registration_path=path,
            hashes=hashes_for(path),
            window_start=date(2026, 4, 1),
            build_commit="d" * 40,
            orders_sha256={"intent.py": "e" * 64},
            build_digest="f" * 64,
            mint_limits_sha256="1" * 64,
            ledger_path=ledger,
            clock=lambda: FIXED,
            **checkers(),
        )
    assert caught.value.code == "run_exists"
    assert [row["kind"] for row in EvidenceStore.open(ev_root, run_id=RUN, session_id=f"s-{SESSION:%Y%m%d}").records()] == [
        "run_start", "vm_build", "qualifying_start"
    ]
