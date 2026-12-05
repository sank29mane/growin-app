"""Phase 64-04 Task 3: shadow CLI summary, monitor, review, orders-check and witness."""

from __future__ import annotations

import io
import json
from decimal import Decimal
from typing import Any

from shadow_india import __main__ as cli
from shadow_india.evidence import EvidenceStore

FORBIDDEN = ("canary-account-64-04",)
SHA = "ab" * 32
RUN = "run1"
SESSION = "2026-10-22"
ACCEPTED = "operator accepts the R-14 gap policy and the R-15 band"


def run(argv: list[str], **kwargs: Any) -> tuple[int, dict[str, Any]]:
    out = io.StringIO()
    kwargs.setdefault("forbidden_source", lambda args: FORBIDDEN)
    code = cli.main(argv, out=out, **kwargs)
    lines = [line for line in out.getvalue().splitlines() if line]
    return code, (json.loads(lines[-1]) if lines else {})


def base(root, *extra: str) -> list[str]:
    return ["--root", str(root), "--run-id", RUN, "--session", SESSION, *extra]


def make_store(tmp_path, *, inconclusive: int = 0, filled: int = 0, code: str = "no_evidence") -> tuple[Any, EvidenceStore]:
    root = tmp_path / "evidence"
    store = EvidenceStore.create(
        root, run_id=RUN, run_class="plumbing", session_id="s-20261022",
        hashes={"strategy_sha256": SHA}, forbidden=FORBIDDEN,
    )
    for index in range(inconclusive):
        store.append("attempt", {
            "intent_id": f"i-{index}", "attempt_id": f"a-{index}", "outcome": "INCONCLUSIVE", "reason": code,
        })
    for index in range(filled):
        offset = inconclusive + index
        store.append("attempt", {
            "intent_id": f"i-{offset}", "attempt_id": f"a-{offset}", "outcome": "FILLED", "reason": "answered",
        })
    store.append("account_snapshot", {
        "as_of_date": SESSION, "equity": "1000.00", "peak": "1000.00", "drawdown": "0.00",
        "cash": "1000.00", "held_capital": "0.00", "reserved_exits": "0.00",
    })
    return root, store


def test_close_prints_the_report_summary(tmp_path):
    class Runner:
        def close(self, session):
            return type("Closed", (), {
                "outcome": "ok", "released": ["flat"], "witness": "witness run=run1 seq=2 head=" + SHA,
                "summary": "plumbing (seq, head)=(2, " + SHA + ")",
            })()

    code, payload = run(
        ["close", *base(tmp_path)], runtime_factory=lambda args: Runner(),
    )
    assert code == 0
    assert payload["outcome"] == "ok" and payload["released"] == ["flat"] and payload["witness"]
    assert payload["summary"] == "plumbing (seq, head)=(2, " + SHA + ")"


def test_summary_prints_the_report_and_the_monitor_with_decimals_as_strings(tmp_path):
    root, _store = make_store(tmp_path, inconclusive=1, filled=1)
    code, payload = run(["summary", *base(root)])
    assert code == 0
    assert payload["summary"].startswith("plumbing (seq, head)=")
    assert payload["header"]["run_class"] == "plumbing"
    assert payload["header"]["d06_label"]
    assert payload["header"]["open_gaps"]
    assert payload["header"]["ohlcv_assumption"]
    assert payload["window_sessions"] == ["s-20261022"]
    assert payload["listed_decide_only"] == []
    assert payload["stop_lines"] == ["STOP_REVIEW no_evidence 0.5"]
    assert payload["codes"][0]["code"] == "no_evidence"
    assert isinstance(payload["codes"][0]["rate"], str)
    assert Decimal(payload["codes"][0]["rate"]) == Decimal("0.5")
    assert isinstance(payload["account"]["equity"], str)
    assert Decimal(payload["account"]["equity"]) == Decimal("1000.00")
    assert payload["symbol_days"] == [] and payload["marks"] == []
    assert [row["attempt_id"] for row in payload["attempts"]] == ["a-0", "a-1"]


def test_inconclusive_monitor_exits_only_when_fail_on_stop_is_set(tmp_path):
    root, _store = make_store(tmp_path, inconclusive=1, filled=1)
    code, payload = run(["inconclusive-monitor", *base(root)])
    assert code == 0
    assert payload["stop_lines"] == ["STOP_REVIEW no_evidence 0.5"]
    assert payload["blocked_for_decide"] is False
    assert payload["open_review_codes"] == []
    assert payload["window_sessions"] == ["s-20261022"]
    stopped, again = run(["inconclusive-monitor", *base(root), "--fail-on-stop"])
    assert stopped == cli.EXIT_REFUSED and again["stop_lines"]


def test_inconclusive_monitor_fail_on_stop_when_an_open_review_blocks_decide(tmp_path):
    root, store = make_store(tmp_path, inconclusive=0, filled=1)
    store.append("review_required", {
        "code": "no_evidence", "rate": "0.10", "attempts": 10, "inconclusive": 1,
        "line": "STOP_REVIEW no_evidence 0.1",
    })
    code, payload = run(["inconclusive-monitor", *base(root), "--fail-on-stop"])
    assert code == cli.EXIT_REFUSED
    assert payload["blocked_for_decide"] is True
    assert payload["open_review_codes"] == ["no_evidence"]
    assert payload["stop_lines"] == []


def test_task3_log_review_records_an_accepted_line_and_refuses_a_bad_one(tmp_path):
    root, store = make_store(tmp_path)
    before = store.records()
    code, refused = run(["log-review", *base(root), "--code", "no_evidence", "--line", "nope"])
    assert (code, refused) == (cli.EXIT_REFUSED, {"refused": "review_line_refused"})
    assert [row["kind"] for row in EvidenceStore.open(
        root, run_id=RUN, session_id="s-20261022", forbidden=FORBIDDEN,
    ).records()] == [row["kind"] for row in before]
    code, recorded = run(["log-review", *base(root), "--code", "no_evidence", "--line", ACCEPTED])
    assert code == 0
    assert recorded["kind"] == "operator_review" and recorded["code"] == "no_evidence"
    assert recorded["line"] == ACCEPTED


def test_task3_log_review_refuses_a_canary_literal_and_writes_nothing(tmp_path):
    root, store = make_store(tmp_path)
    before = (root / RUN / "evidence.jsonl").read_bytes()
    line = f"{ACCEPTED} {FORBIDDEN[0]}"
    code, refused = run(["log-review", *base(root), "--code", "no_evidence", "--line", line])
    assert (code, refused) == (cli.EXIT_REFUSED, {"refused": "canary_refused"})
    assert (root / RUN / "evidence.jsonl").read_bytes() == before
    assert store.records()[-1]["kind"] == "account_snapshot"


def test_orders_check_reports_kill_blocked_and_enabled_without_calling_the_writers():
    class Reader:
        def __init__(self, kill: str, latches: tuple[str, ...]) -> None:
            self.kill = kill
            self.latches = latches
            self.seen: list[Any] = []

        def orders_state(self):
            self.seen.append("orders_state")
            return type("State", (), {"kill": self.kill, "latches": self.latches})()

        def audit_all(self):
            self.seen.append("audit_all")
            return (type("Entry", (), {
                "seq": 7, "decision": "REFUSED", "intent_id": "i-1", "codes": ("kill_switch",),
                "raw": {"price": "999.50", "quantity": "10", "token": "sekret"},
                "price": "999.50", "quantity": "10",
            })(),)

        def audit(self, after_seq: int):
            self.seen.append(("audit", after_seq))
            return (type("Entry", (), {
                "seq": after_seq + 1, "decision": "REFUSED", "intent_id": "i-2", "codes": ("kill_switch",),
            })(),)

        def mint(self, *_args, **_kwargs):
            raise AssertionError("mint")

        def authorize(self, *_args, **_kwargs):
            raise AssertionError("authorize")

        def halt(self, *_args, **_kwargs):
            raise AssertionError("halt")

        def reset(self, *_args, **_kwargs):
            raise AssertionError("reset")

    blocked = Reader("blocked", ("halt", "account_mismatch"))
    code, payload = run(["orders-check"], orders_client_factory=lambda args: blocked)
    assert code == 0
    assert payload["kill"] == "blocked" and payload["halted"] is True and payload["account_mismatch"] is True
    assert payload["latches"] == ["halt", "account_mismatch"]
    assert payload["audit_count"] == 1 and payload["latest_seq"] == 7
    assert payload["decisions"] == [{"codes": ["kill_switch"], "decision": "REFUSED", "intent_id": "i-1", "seq": 7}]
    assert blocked.seen == ["orders_state", "audit_all"]
    text = json.dumps(payload)
    assert "999.50" not in text and "sekret" not in text and "quantity" not in text

    enabled = Reader("enabled", ())
    code, payload = run(["orders-check", "--after-seq", "4"], orders_client_factory=lambda args: enabled)
    assert code == 0
    assert payload["kill"] == "enabled" and payload["halted"] is False and payload["account_mismatch"] is False
    assert payload["latches"] == []
    assert payload["latest_seq"] == 5 and payload["decisions"][0]["intent_id"] == "i-2"
    assert enabled.seen == ["orders_state", ("audit", 4)]


def test_orders_check_preserves_unreadable_kill_and_non_halt_latches():
    class StateReader:
        def __init__(self, state: Any) -> None:
            self._state = state

        def state(self):
            return self._state

        def audit_all(self):
            return ()

    for raw_kill, expected in (("unreadable", "unreadable"), (None, "unknown"), ("BLOCKED", "BLOCKED"), ("", "unknown")):
        reader = StateReader(type("S", (), {"kill": raw_kill, "latches": ("stop", "ended")})())
        code, payload = run(["orders-check"], orders_client_factory=lambda _args, r=reader: r)
        assert code == 0
        assert payload["kill"] == expected
        assert payload["halted"] is False and payload["account_mismatch"] is False
        assert payload["latches"] == ["stop", "ended"]

    mapping_reader = StateReader({"kill": "enabled", "latches": ["halt"]})
    code, payload = run(["orders-check"], orders_client_factory=lambda _args: mapping_reader)
    assert code == 0
    assert payload["kill"] == "enabled" and payload["halted"] is True and payload["latches"] == ["halt"]

    bad_seq, refused = run(["orders-check", "--after-seq", "-1"], orders_client_factory=lambda _args: mapping_reader)
    assert (bad_seq, refused) == (cli.EXIT_REFUSED, {"refused": "after_seq_invalid"})


def test_task3_log_review_refuses_canary_in_code_without_writing(tmp_path):
    root, _store = make_store(tmp_path)
    before = (root / RUN / "evidence.jsonl").read_bytes()
    code, refused = run(["log-review", *base(root), "--code", FORBIDDEN[0], "--line", ACCEPTED])
    assert (code, refused) == (cli.EXIT_REFUSED, {"refused": "canary_refused"})
    assert (root / RUN / "evidence.jsonl").read_bytes() == before


def test_orders_check_refuses_before_building_a_client_when_literals_are_not_registered():
    def factory(_args):
        raise AssertionError("client built")

    code, payload = run(["orders-check"], forbidden_source=None, orders_client_factory=factory)
    assert (code, payload) == (cli.EXIT_REFUSED, {"refused": "forbidden_literals_not_registered"})


def test_verify_witness_accepts_the_chain_and_refuses_a_mismatch_or_a_missing_log(tmp_path):
    root, store = make_store(tmp_path, inconclusive=1)
    code, missing = run(["verify-witness", *base(root), "--log", str(tmp_path / "missing.log")])
    assert (code, missing) == (cli.EXIT_REFUSED, {"refused": "witness_log_unreadable"})
    log = tmp_path / "witness.log"
    log.write_text("unrelated log line\n", encoding="utf-8")
    code, empty_refused = run(["verify-witness", *base(root), "--log", str(log)])
    assert (code, empty_refused) == (cli.EXIT_REFUSED, {"refused": "witness_missing"})
    assert not (root / RUN / "abort.json").exists()

    log.write_text(store.witness_line() + "\n", encoding="utf-8")
    seq, head = store.head()
    code, payload = run(["verify-witness", *base(root), "--log", str(log)])
    assert code == 0
    assert payload == {"verified": 1, "heads": [[seq, head]]}

    log.write_text(f"witness run={RUN} seq={seq} head={'cd' * 32}\n", encoding="utf-8")
    code, refused = run(["verify-witness", *base(root), "--log", str(log)])
    assert code == cli.EXIT_REFUSED and refused["refused"] == "witness_head_not_in_chain"
    after_abort, aborted_payload = run(["summary", *base(root)])
    assert (after_abort, aborted_payload) == (cli.EXIT_ABORTED, {"aborted": "witness_head_not_in_chain"})
