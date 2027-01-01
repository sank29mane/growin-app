"""The shadow runner's decide, close, resume and hand-flatten steps (64-03 Task 3, D-05, D-07, D-08, P-05, P-06, SL-9).

One invocation is one pass over one session, over ports a test replaces: the relay health read, the quote source, the
reference prices, the fill evidence and the VM orders client. Nothing here talks to a broker, and nothing here
authorizes: the only order call this module makes is the mint ``POST /v1/orders/intents``, answered by the VM's
production kill flag (blocked), so every answer must be a typed ``423 kill_switch`` with one matching audit entry.

Order of a decide, with the reason for each step:

1. refusals that need no state read (abort, run class, session id, the 09:30-10:00 IST window, relay health);
2. recovery (``ShadowPreparation.recover``, booking recovery, the audit scan): it never POSTs;
3. expiry of earlier sessions' open day orders, before the mark, so no stale reservation reads as an open exit;
4. the signal step for S (it may pause the run), then the quarantine check on held names (every decide, not only an
   evaluation day: an unrecorded split must not mark at the raw close);
5. the mark of S-1 at raw closes through the portfolio (peak and drawdown come from the 63 latch);
6. exits, then strategy sells, then entries, one intent at a time. Each intent is admitted and reserved before the
   next is sized, so cash, slots and the cap are read fresh. The policy table is asked before every admission and mint,
   and an open pause with scope ``all`` ends the invocation. Before an entry is sized the runner refuses it for any
   run-wide reason, ``exit_open`` (D-37: an open stop, halve or flatten exit not held out under a Q-6 pause) among them.
   That refusal is the runner's: the 63 admission gate does not enforce ``exit_open``.

The VM leg: the body is built and checked locally first (a body the VM would refuse never costs a round trip), the
VM-side identity is written to evidence (``vm_intent``) before the POST, and the answer is classified code first
(``vm_codes``). A 423 ``kill_switch`` must correlate with exactly one verified audit entry carrying exactly
``["kill_switch"]``; a pause or abort is written before anything else can run.

Exit sells are minted only under ``portfolio.exit_intent_id(obligation_id, attempt)``. A strategy sell on a name that
has an open exit obligation is suppressed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Protocol, Sequence

from brokers.breeze_gateway.errors import RelayError
from brokers.breeze_gateway.orders import (
    MintMismatch,
    OrdersClient,
    VmAuditEntry,
    VmBuild,
    intent_body,
    intent_sha256,
)
from costs import cas_class as _cas_class
from costs.cas_class import ProcedureEntry
from costs.core import CostModelError, InputError, Side, TradeFill
from costs.fills import load_fill_scenarios
from costs.schedule import ScheduleNotEffective, load_schedule_set
from costs.ticks import InstrumentClass, align_limit, committed_tick_table, resolve_nse_cash_tick
from execution.india_guard import IndiaAdmissionGuard
from execution.ledger import ExecutionLedger
from pilot_data import cas_snapshots as _cas_snapshots
from pilot_data import security_master
from pilot_data.constituents import latest_index_list
from pilot_data.core import PilotDataError, canonical_sha256
from pilot_data.price_bands import band_for_upcoming_session
from risk_india.state import LatchStore
from strategy_india.portfolio import ENTRY_CASH_BUFFER

from . import policy, reconcile, vm_codes
from .admission import (
    E_ATTEMPT_INCONCLUSIVE,
    E_INTENT,
    E_VM_DECISION,
    INCONCLUSIVE_NO_FILL,
    SIMULATOR_DRAWDOWN_BASIS,
    VM_CODE_KILL_SWITCH,
    AuditEntry,
    AuditPage,
    MintRequest,
    MintUnresolved,
    PrepareResult,
    QuoteSample,
    ShadowAbort,
    ShadowAdmissionAdapter,
    ShadowPreparation,
    VmDecision,
)
from .fills_port import CloseAttempt, CloseFill, price_close_fill, price_close_group
from .report import build_report
from .evidence import GENESIS, IST, EvidenceError, EvidenceStore, RunManifest, WitnessMismatch, verify_witness
from .portfolio import (
    CORPORATE_ACTION_PAUSE,
    ExitProposal,
    Instrument,
    PortfolioAborted,
    PortfolioError,
    ShadowPortfolio,
    exit_intent_id,
    exit_obligation_id,
)
from .signals import (
    STATUS_EVALUATED,
    STATUS_PAUSED,
    SUPPRESS_QUARANTINED,
    SignalInputs,
    SignalResult,
    SignalsError,
    evaluate_session,
    held_names_quarantined,
    previous_session,
)
from .vm_replay import BuildIdentity, complete_stored, replay_sessions

DECIDE_OPENS = time(9, 30)
DECIDE_CLOSES = time(10, 0)
RUN_CLASS_QUALIFYING = "qualifying"
CAS_SPEC_PIN = "cas_procedure_spec"
CAS_IMPL_PIN = "cas_procedure_impl"
LEG_ENTRY = "entry"
LEG_EXIT = "exit"  # an exit obligation's sell: its proposal id IS ``exit_intent_id(obligation_id, attempt)``
LEG_SWING = "swing"  # a strategy sell (a held name fell out of the hold cutoff)
EXPECTED_KILL_LABEL = "blocked"
DECISION_REFUSED = "REFUSED"  # the VM audit ``decision`` of an intent the kill flag refused
NO_FILL_EVIDENCE = "no_post_submission_evidence"
OUTCOME_INCONCLUSIVE = "INCONCLUSIVE"
OUTCOME_FILLED = "FILLED"
OUTCOME_PARTIAL = "PARTIAL"
DAY_CLOSE = "day_close"
DAY_EXPIRY = "day_expiry"
HAND_FLATTEN_PAUSE_REASON = "hand_flatten_requested_by_operator"
_EXIT_ID = re.compile(r"^exit-(halve|stop|flatten)-\d{8}-[A-Z]{2}[A-Z0-9]{9}[0-9]-t[1-9][0-9]*\Z")
_BPS = Decimal(10000)
_ONE = Decimal(1)
_OPEN_STATES = ("PENDING", "PARTIALLY_FILLED")

# What a ``ShadowAbort`` from the admission module means for the policy table. Everything else is a disagreement
# between the ledger and the evidence.
_ABORT_EVENTS: Mapping[str, str] = {
    "audit_chain_unverified": "vm_audit_chain_break",
    "audit_duplicate_entries": "vm_audit_duplicate_entries",
    "audit_entry_codes": "vm_audit_codes_unexpected",
}


class ReplayEnforcementSink:
    """Writes a stored replay finding's defect and pause to the evidence store, linked to the finding by ``finding_seq``.

    ``decide`` uses it to finish what an interrupted replay still owes; the CLI's replay sink adds ``record_session``.
    """

    def __init__(self, store: EvidenceStore) -> None:
        self._store = store

    def record_session(self, result: Any) -> int:
        raise AssertionError("only vm-replay records a replay finding")

    def open_defect(self, code: str, session_id: str, detail: str, finding_seq: int) -> None:
        self._store.append("replay_defect", {"session_id": session_id, "code": code, "detail": detail, "finding_seq": finding_seq})

    def pause_run(self, event: str, reason: str, finding_seq: int) -> None:
        policy.raise_event(self._store, event, reason, finding_seq=finding_seq)


class DecideRefused(Exception):
    """A refusal. ``code`` is stable and carries no value.

    The window, run, session and relay refusals come before anything is read or written. A ``signals:`` refusal comes
    after recovery and expiry, which may already have written their records (they never need the signal step).
    """

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class VmBuildRefused(DecideRefused):
    """No ``vm_build`` pin to compare against, or a build whose sent digest does not recompute from its commit and files."""


def checked_build(build: VmBuild) -> BuildIdentity:
    """The build with its digest recomputed by the one recipe. A digest that was sent and differs is refused."""

    identity = BuildIdentity(build.commit, dict(build.orders_sha256))
    if build.digest != identity.digest:
        raise VmBuildRefused("vm_build_digest_mismatch")
    return identity


class RunnerAbort(ShadowAbort):
    """The runner already wrote this abort to the evidence. The caller must not write it again."""


class RelayPause(Exception):
    """A relay failure on an audit read. The pause is already in the evidence; everything in flight stops at once."""

    def __init__(self, event: str) -> None:
        super().__init__(event)
        self.event = event


def record_relay_stop(evidence: EvidenceStore, error: RelayError) -> vm_codes.Classification:
    """Write the pause or abort the policy table assigns to a relay failure and return the verdict.

    An error the table calls expected (a 423 on a read that is never refused) is not expected here: it is untyped.
    """

    verdict = vm_codes.classify_error(error)
    event = verdict.event or "untyped_response"
    policy.raise_event(evidence, event, f"{verdict.detail} code={verdict.code} status={verdict.status}")
    return replace(verdict, event=event, kind=verdict.kind if verdict.kind == vm_codes.ABORT else vm_codes.PAUSE)


def session_id_for(day: date) -> str:
    return f"s-{day:%Y%m%d}"


def session_date_of(session_id: str) -> date:
    return datetime.strptime(session_id, "s-%Y%m%d").date()


# --- ports --------------------------------------------------------------------------------------------------------


class HealthPort(Protocol):
    def health(self) -> Any: ...  # ``.state`` and ``.egress_ok``, as the relay client's ``RelayHealth``


class QuotePort(Protocol):
    def samples(self, instrument: Instrument) -> Sequence[QuoteSample]: ...


class ReferencePort(Protocol):
    def closes(self, session: date, isins: Sequence[str]) -> Mapping[str, Decimal]:
        """Raw closes dated ``session`` for the names that have one."""

    def adv(self, isin: str, session: date) -> Optional[Decimal]:
        """Median traded value over the ADV window ending ``session``, or None."""

    def structural_actions(self, session: date, isins: Sequence[str]) -> Mapping[str, str]:
        """``isin -> split | bonus`` for held names with an ex-date on ``session``."""


class PinsPort(Protocol):
    def tick_sha256(self) -> str: ...

    def cost_sha256(self) -> str: ...

    def scenario_sha256(self) -> str: ...


@dataclass(frozen=True)
class FillQuery:
    """What a fill source is asked about. ``submitted_at`` is the ledger's reservation time (P-05), never a clock."""

    intent_id: str
    symbol: str
    side: str
    quantity: Decimal
    limit_price: Decimal
    submitted_at: str


@dataclass(frozen=True)
class FillOutcome:
    outcome: str
    reason: str
    quantity: Optional[Decimal] = None
    price: Optional[Decimal] = None
    charges: Optional[Decimal] = None
    schedule_sha256: Optional[str] = None
    scenario_set_sha256: Optional[str] = None


class FillPort(Protocol):
    def fill(self, query: FillQuery) -> FillOutcome: ...


class PreviewPort(Protocol):
    """One read-only preview_order. ``None`` means the read did not happen. It never books."""

    def preview(
        self, *, stock_code: str, action: str, quantity: int, price: Decimal
    ) -> Mapping[str, Any] | None: ...


class SignalReplayPort(Protocol):
    """Close-time check of the session's recorded signals. ``(False, detail)`` is a divergence."""

    def verify(self, records: Sequence[Mapping[str, Any]]) -> tuple[bool, str]: ...


class NoPostSubmissionEvidence:
    """The default fill source: nothing after the submission is known, so every attempt is INCONCLUSIVE.

    An order the VM refused has no fill. Assuming one would be an invented fill, so the default never books.
    """

    def fill(self, query: FillQuery) -> FillOutcome:
        return FillOutcome(OUTCOME_INCONCLUSIVE, NO_FILL_EVIDENCE)


@dataclass
class RunnerPorts:
    quotes: QuotePort
    reference: ReferencePort
    fills: FillPort = field(default_factory=NoPostSubmissionEvidence)
    preview: Optional[PreviewPort] = None
    signal_replay: Optional[SignalReplayPort] = None


class LiveTablePins:
    """The tick, cost and scenario pins, read from the committed tables on every call (never cached here)."""

    def tick_sha256(self) -> str:
        return canonical_sha256(
            {
                kind.value: [v.version_hash for v in committed_tick_table(kind).versions]
                for kind in (InstrumentClass.EQUITY, InstrumentClass.NON_GOLD_ETF)
            }
        )

    def cost_sha256(self) -> str:
        return canonical_sha256({"schedules": [v.schedule_hash for v in load_schedule_set().versions]})

    def scenario_sha256(self) -> str:
        return load_fill_scenarios().scenarios_hash


@dataclass(frozen=True)
class VmIdentity:
    """The three values the VM checks every intent against. Hashes and a key id, no secret."""

    limits_sha256: str
    params_sha256: str
    key_id: str


# --- the VM leg ---------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class RunnerVmDecision(VmDecision):
    status: Optional[int] = None
    code: Optional[str] = None
    kill: Optional[str] = None


def vm_intent_id_for(proposal_id: str) -> str:
    return "i" + hashlib.sha256(proposal_id.encode("ascii")).hexdigest()[:40]


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def verify_vm_chain(entries: Sequence[VmAuditEntry], *, base_seq: int, base_sha256: str) -> bool:
    """The VM's recipe: every entry hashes to its own ``entry_sha256``, links to the one before and counts up by one.

    The first entry links to the entry the run recorded at ``base_seq`` (``GENESIS`` for an empty audit).
    """

    previous, seq = base_sha256, base_seq
    for entry in entries:
        raw = entry.raw
        if entry.seq != seq + 1 or raw.get("prev_sha256") != previous:
            return False
        digest = hashlib.sha256(_canonical({k: v for k, v in raw.items() if k != "entry_sha256"})).hexdigest()
        if digest != entry.entry_sha256 or raw.get("entry_sha256") != digest:
            return False
        previous, seq = entry.entry_sha256, entry.seq
    return True


class VmAuditReader:
    """Read-only paging of the VM order audit, translated into the ledger's terms (``AuditPort``).

    The VM derives its own intent id and hash from the O3 body, so an entry is matched through the ``vm_intent``
    record the mint wrote before its POST. Entries that carry no intent (a halt, an evaluation) are chain links only.
    """

    def __init__(self, orders: OrdersClient, evidence: EvidenceStore, *, base_seq: int, base_sha256: str) -> None:
        self._orders = orders
        self._evidence = evidence
        self._base_seq = base_seq
        self._base_sha256 = base_sha256
        self.labels: dict[int, str] = {}
        self.decisions: dict[int, str] = {}  # audit seq -> the entry's ``decision`` (the VM refused, or something else)

    def _after(self, from_seq: int) -> list[VmAuditEntry]:
        out: list[VmAuditEntry] = []
        after = from_seq
        while True:
            try:
                page = self._orders.audit(after)
            except RelayError as error:  # every audit read (correlation, recovery, scan) stops the run the way the table says
                verdict = record_relay_stop(self._evidence, error)
                assert verdict.event is not None
                if verdict.kind == vm_codes.ABORT:
                    raise RunnerAbort(verdict.event) from None
                raise RelayPause(verdict.event) from None
            out.extend(page)
            if len(page) < 200:
                return out
            after = page[-1].seq

    def _translation(self) -> tuple[dict[str, tuple[str, str]], dict[str, str]]:
        digests: dict[str, str] = {}
        vm_ids: dict[str, tuple[str, str]] = {}
        records = self._evidence.records()
        for record in records:
            if record.get("kind") == E_INTENT:
                digests[str(record["intent_id"])] = str(record["intent_sha256"])
        for record in records:
            if record.get("kind") == "vm_intent":
                proposal = str(record["intent_id"])
                vm_ids[str(record["vm_intent_id"])] = (proposal, str(record["vm_intent_sha256"]))
        return vm_ids, digests

    def page(self, from_seq: int) -> AuditPage:
        entries = self._after(from_seq)
        if from_seq == self._base_seq:
            verified = verify_vm_chain(entries, base_seq=from_seq, base_sha256=self._base_sha256)
        else:  # a later start has no recorded head to link to: verify the entries among themselves
            verified = not entries or verify_vm_chain(
                entries, base_seq=entries[0].seq - 1, base_sha256=str(entries[0].raw.get("prev_sha256"))
            )
        vm_ids, digests = self._translation()
        out: list[AuditEntry] = []
        for entry in entries:
            if entry.intent_id is None:
                continue
            kill = entry.raw.get("kill")
            if isinstance(kill, str):
                self.labels[entry.seq] = kill
            self.decisions[entry.seq] = entry.decision
            mapped = vm_ids.get(entry.intent_id)
            if mapped is not None and entry.intent_sha256 == mapped[1]:
                out.append(AuditEntry(entry.seq, mapped[0], digests[mapped[0]], entry.codes, entry.entry_sha256))
            else:  # unknown to this run, or a hash the run never minted: admission aborts on it
                out.append(
                    AuditEntry(entry.seq, mapped[0] if mapped else entry.intent_id, str(entry.intent_sha256), entry.codes, entry.entry_sha256)
                )
        return AuditPage(tuple(out), verified)


@dataclass(frozen=True)
class MintMeta:
    body: Mapping[str, Any]
    vm_intent_sha256: str


class VmMint:
    """The one POST per intent (``MintPort``): classify the typed answer, correlate the audit, never authorize."""

    def __init__(self, orders: OrdersClient, evidence: EvidenceStore, reader: VmAuditReader, *, base_seq: int) -> None:
        self._orders = orders
        self._evidence = evidence
        self._reader = reader
        self._base_seq = base_seq
        self._meta: dict[str, MintMeta] = {}

    def register(self, proposal_id: str, body: Mapping[str, Any]) -> None:
        self._meta[proposal_id] = MintMeta(body, intent_sha256(body))

    def _raise(self, verdict: vm_codes.Classification) -> None:
        reason = f"{verdict.detail} code={verdict.code} status={verdict.status}"
        assert verdict.event is not None
        policy.raise_event(self._evidence, verdict.event, reason)
        if verdict.kind == vm_codes.ABORT:
            raise RunnerAbort(verdict.event)
        raise MintUnresolved(verdict.event)

    async def mint(self, request: MintRequest) -> VmDecision:
        meta = self._meta.pop(request.intent_id, None)
        if meta is None:
            raise ShadowAbort("mint_without_registered_body")
        self._evidence.append(
            "vm_intent",
            {"intent_id": request.intent_id, "vm_intent_id": str(meta.body["intent_id"]),
             "vm_intent_sha256": meta.vm_intent_sha256},
        )
        try:
            self._orders.mint(meta.body)
        except RelayError as error:
            verdict = vm_codes.classify_error(error)
        else:
            # A challenge came back: the VM did not refuse. It is never authorized and never signed.
            verdict = vm_codes.classify(vm_codes.VmAnswer(None, None, None, 200))
        if verdict.kind != vm_codes.EXPECTED:
            self._raise(verdict)
        return self._correlate(request, verdict)

    def _correlate(self, request: MintRequest, verdict: vm_codes.Classification) -> RunnerVmDecision:
        def refuse(event: str, detail: str) -> RunnerVmDecision:
            policy.raise_event(self._evidence, event, f"{detail} status={verdict.status}")
            raise RunnerAbort(event)

        try:
            page = self._reader.page(self._base_seq)
        except RelayPause as stop:  # the VM answered 423 but the audit cannot be read: the intent stays in doubt
            raise MintUnresolved(stop.event) from None
        if not page.chain_verified:
            return refuse("vm_audit_chain_break", "audit_chain_not_verified")
        mine = [entry for entry in page.entries if entry.intent_id == request.intent_id]
        if not mine:
            return refuse("vm_423_no_audit_entry", "kill_switch_without_audit_entry")
        if len(mine) > 1:
            return refuse("vm_audit_duplicate_entries", "more_than_one_audit_entry")
        entry = mine[0]
        if entry.intent_sha256 != request.intent_sha256 or tuple(entry.codes) != (VM_CODE_KILL_SWITCH,):
            return refuse("vm_audit_codes_unexpected", "audit_entry_is_not_the_expected_refusal")
        if self._reader.decisions.get(entry.seq) != DECISION_REFUSED:  # a challenge carries other codes, but never trust the codes alone
            return refuse("vm_audit_codes_unexpected", "audit_entry_decision_is_not_refused")
        return RunnerVmDecision(
            request.intent_id, request.intent_sha256, tuple(entry.codes), entry.seq, entry.entry_hash,
            status=verdict.status, code=verdict.code, kill=self._reader.labels.get(entry.seq),
        )


class RunnerPreparation(ShadowPreparation):
    """``ShadowPreparation`` with exit ids from the portfolio and the P-06 fields on ``vm_decision``."""

    def __init__(
        self, *args: Any, labels: Optional[dict[int, str]] = None, decisions: Optional[dict[int, str]] = None, **kwargs: Any
    ) -> None:
        super().__init__(*args, **kwargs)
        self._labels = labels if labels is not None else {}
        self._decisions = decisions if decisions is not None else {}

    def proposal_id(self, session_id: str, signal_id: str, leg: str) -> str:
        if leg != LEG_EXIT:
            return super().proposal_id(session_id, signal_id, leg)
        if _EXIT_ID.fullmatch(signal_id) is None:  # an exit sell is only ever minted under exit_intent_id
            raise ShadowAbort("exit_intent_id_malformed")
        return signal_id

    def _record_decision(self, session_id: str, decision: VmDecision, *, recovered: bool) -> None:
        if tuple(decision.codes) != (VM_CODE_KILL_SWITCH,):
            raise ShadowAbort("vm_codes_unexpected")
        if self._decisions.get(decision.audit_seq) != DECISION_REFUSED:  # recovery adopts an entry on the same terms
            policy.raise_event(self._evidence, "vm_audit_codes_unexpected", "audit_entry_decision_is_not_refused")
            raise RunnerAbort("vm_audit_codes_unexpected")
        status = getattr(decision, "status", None)
        kill = getattr(decision, "kill", None) or self._labels.get(decision.audit_seq)
        payload: dict[str, Any] = {
            "intent_id": decision.intent_id,
            "audit_seq": decision.audit_seq,
            "entry_hash": decision.entry_hash,
            "intent_sha256": decision.intent_sha256,
            "codes": list(decision.codes),
            "recovered_from_audit": recovered,
            "code": VM_CODE_KILL_SWITCH,
            "vm_portfolio_checks": vm_codes.PORTFOLIO_CHECKS_NOT_RUN,
        }
        if isinstance(status, int):
            payload["status"] = status
        if isinstance(kill, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", kill):
            payload["kill"] = kill
        self._append("vm_decision", payload)  # E4
        self._ledger.record_shadow_vm_decision(  # L2
            decision.intent_id,
            decision.audit_seq,
            {"codes": list(decision.codes), "entry_hash": decision.entry_hash, "recovered_from_audit": recovered},
        )
        if kill != EXPECTED_KILL_LABEL:
            # An unreadable (or any other) label is not the blocked flag the run expects. Fail closed: stop everything.
            policy.raise_event(self._evidence, "kill_label_unreadable", f"kill label is not {EXPECTED_KILL_LABEL}")


# --- reports ------------------------------------------------------------------------------------------------------


@dataclass
class DecideReport:
    session: date
    status: str = "done"  # done | paused | aborted
    stopped: Optional[str] = None
    marked: bool = False
    signals: Optional[str] = None
    intents: list[tuple[str, str]] = field(default_factory=list)  # (proposal id, stage)
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (what, why)
    expired: list[str] = field(default_factory=list)
    recovered: Mapping[str, str] = field(default_factory=dict)
    refused_exits: list[str] = field(default_factory=list)  # reasons of exit bodies refused this pass, pause pending


@dataclass
class CloseReport:
    session: date
    outcome: str = "ok"
    attempts: list[tuple[str, str]] = field(default_factory=list)
    released: list[str] = field(default_factory=list)
    witness: Optional[str] = None
    summary: Optional[str] = None


# --- the runner ---------------------------------------------------------------------------------------------------


def _recover_owed_mutation_abort(evidence: EvidenceStore) -> Optional[str]:
    """Record the terminal abort owed by any stored ``mutation_check`` carrying ``abort_text`` (T-64-12, T-64-16).

    ``ALLOWED_AFTER_ABORT`` forbids writing ``mutation_check`` after ``abort``, so ``close`` persists
    ``mutation_check`` first. If the process crashes before writing ``abort``, the next ``decide``, ``close``,
    or ``_record_mutation_check`` recovers the owed ``vm_challenge_or_success`` abort before continuing.
    Returns ``abort_text`` only when it actually recorded a missing abort; returns ``None`` if nothing was owed
    or the abort was already present.
    """

    records = evidence.records()
    owed = next(
        (str(r["abort_text"]) for r in records if r.get("kind") == "mutation_check" and r.get("abort_text")),
        None,
    )
    if owed is None:
        return None
    if any(r.get("kind") == "abort" and r.get("event") == "vm_challenge_or_success" for r in records):
        return None
    policy.raise_event(evidence, "vm_challenge_or_success", owed)
    return owed


def _refuse_unless_qualifying_started(evidence: EvidenceStore) -> None:
    """A qualifying run may decide or close only after ``start-run`` wrote ``qualifying_start``."""

    if evidence.manifest.run_class != RUN_CLASS_QUALIFYING:
        return
    start = next((r for r in evidence.records() if r.get("kind") == "qualifying_start"), None)
    if start is None:
        raise DecideRefused("qualifying_start_missing")
    pinned = evidence.manifest.hashes.get("coverage_registration_sha256")
    if pinned is None or start.get("coverage_registration_sha256") != pinned:
        raise DecideRefused("qualifying_start_mismatch")
    version = evidence.manifest.cas_procedure_version
    if start.get("cas_procedure_version") != version:
        raise DecideRefused("cas_procedure_version_changed")
    spec_pin = evidence.manifest.hashes.get(CAS_SPEC_PIN)
    impl_pin = evidence.manifest.hashes.get(CAS_IMPL_PIN)
    if start.get("spec_sha256") != spec_pin or start.get("impl_sha256") != impl_pin:
        raise DecideRefused("cas_procedure_version_changed")


def _refuse_unless_witnessed(
    evidence: EvidenceStore, witness_log_path: Optional[Path], session: date
) -> None:
    """Registered runs verify every earlier session's pasted ``(seq, head)`` before decide."""

    records = evidence.records()
    if not any(r.get("kind") == "qualifying_start" for r in records):
        return
    current = session_id_for(session)
    earlier_closes = [
        record for record in records
        if record.get("kind") == "session_close" and record.get("session_id") != current
    ]
    if not earlier_closes:
        return
    if witness_log_path is None or not witness_log_path.is_file():
        raise DecideRefused("witness_unverified")
    try:
        text = witness_log_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise DecideRefused("witness_unverified") from exc
    try:
        verified = {
            (seq, head)
            for seq, head in verify_witness(
                evidence.run_dir.parent, evidence.manifest.run_id, text, min_heads=1
            )
        }
    except (WitnessMismatch, EvidenceError) as exc:
        raise DecideRefused("witness_unverified") from exc
    for close in earlier_closes:
        seq = close.get("seq")
        head = close.get("entry_sha256")
        if not isinstance(seq, int) or not isinstance(head, str) or (seq, head) not in verified:
            raise DecideRefused("witness_unverified")


class ShadowRunner:
    def __init__(
        self,
        *,
        evidence: EvidenceStore,
        adapter: ShadowAdmissionAdapter,
        portfolio: ShadowPortfolio,
        preparation: RunnerPreparation,
        mint: VmMint,
        reader: VmAuditReader,
        identity: VmIdentity,
        base_inputs: SignalInputs,
        pins: PinsPort,
        ports: RunnerPorts,
        health: HealthPort,
        instruments: Sequence[Instrument],
        clock: Callable[[], datetime],
        build: VmBuild,
        mint_limits_sha256: str,
        witness_log_path: Optional[Any] = None,
    ) -> None:
        self._build = checked_build(build)
        self._mint_limits_sha256 = mint_limits_sha256
        self._witness_log_path = Path(witness_log_path) if witness_log_path is not None else None
        self._evidence = evidence
        self._adapter = adapter
        self._ledger: ExecutionLedger = adapter.ledger
        self._portfolio = portfolio
        self._prep = preparation
        self._mint = mint
        self._reader = reader
        self._identity = identity
        self._base_inputs = base_inputs
        self._pins = pins
        self._ports = ports
        self._health = health
        self._by_isin = {i.isin: i for i in instruments}
        self._clock = clock

    @property
    def portfolio(self) -> ShadowPortfolio:
        """The run's portfolio, read-only. The CLI's release commands reach the pauses only through it."""

        return self._portfolio

    # -- refusals ---------------------------------------------------------------------------------------------

    def _state(self) -> policy.RunState:
        return policy.run_state(self._evidence)

    def _stopped_all(self) -> bool:
        state = self._state()
        return state.aborted or any(p.scope == policy.SCOPE_ALL for p in state.open_pauses)

    def _refuse_unless_decidable(self, session: date, *, require_cas: bool = True) -> None:
        _recover_owed_mutation_abort(self._evidence)
        self._state().require(policy.STEP_READ_ONLY)  # an abort refuses everything, with RunAborted
        review = reconcile.refusal_for_decide(self._evidence.records())
        if review is not None:
            raise DecideRefused(review)
        _refuse_unless_qualifying_started(self._evidence)
        if require_cas:
            _refuse_unless_witnessed(self._evidence, getattr(self, "_witness_log_path", None), session)
        if self._evidence.session_id != session_id_for(session):
            raise DecideRefused("session_id_mismatch")
        start = self._run_start()
        if session < start:
            raise DecideRefused("session_before_run_start")
        now = self._clock()
        local = now.astimezone(IST)
        if local.date() != session or not DECIDE_OPENS <= local.time() < DECIDE_CLOSES:
            raise DecideRefused("outside_decide_window")
        if require_cas:
            require_manifest_cas_procedure(self._evidence.manifest)
        health = self._health.health()
        if getattr(health, "state", None) != "active" or getattr(health, "egress_ok", None) is not True:
            raise DecideRefused("relay_not_active")

    def _qualifying_start(self) -> Mapping[str, Any] | None:
        for record in self._evidence.records():
            if record.get("kind") == "qualifying_start":
                return record
        return None

    def _refuse_unless_qualifying_started(self) -> None:
        """A qualifying run may decide or close only after ``start-run`` wrote ``qualifying_start``."""

        _refuse_unless_qualifying_started(self._evidence)

    def _refuse_unless_witnessed(self, session: date) -> None:
        """Registered runs verify every earlier session's pasted ``(seq, head)`` before decide."""

        _refuse_unless_witnessed(self._evidence, getattr(self, "_witness_log_path", None), session)

    def _run_start(self) -> date:
        for record in self._evidence.records():
            if record.get("kind") == "run_start":
                return datetime.strptime(str(record["run_start_session"]), "%Y-%m-%d").date()
        raise DecideRefused("run_not_opened")

    def _pin_build(self, report: DecideReport) -> bool:
        """Compare the build and the mint limits hash this invocation holds with the run's first ``vm_build`` pin.

        Compare before write: a redeploy or a collar change between invocations pauses the run (``vm_build_changed``)
        and writes no ``vm_build``, signal, intent or recovery record. A run with no pin at all is refused outright.
        When they are equal and this session has no ``vm_build`` yet, it becomes the session's first write, which is
        what the replay reads.
        """

        records = self._evidence.records()
        pin = next((r for r in records if r.get("kind") == "vm_build"), None)
        if pin is None:
            raise VmBuildRefused("vm_build_missing")
        if pin.get("digest") != self._build.digest or pin.get("mint_limits_sha256") != self._mint_limits_sha256:
            what = "build_digest" if pin.get("digest") != self._build.digest else "mint_limits"
            policy.raise_event(self._evidence, "vm_build_changed", f"{what}_differs_from_run_pin")
            report.status, report.stopped = "paused", "vm_build_changed"
            return False
        session_id = self._evidence.session_id
        if not any(r.get("kind") == "vm_build" and r.get("session_id") == session_id for r in records):
            write_vm_build(self._evidence, self._build, self._mint_limits_sha256)
        return True

    # -- decide -----------------------------------------------------------------------------------------------

    def decide(self, session: date) -> DecideReport:
        return asyncio.run(self.decide_async(session))

    async def decide_async(self, session: date) -> DecideReport:
        self._refuse_unless_decidable(session)
        report = DecideReport(session)
        try:
            await self._decide(session, report)
        except RunnerAbort:
            report.status, report.stopped = "aborted", "abort"
        except RelayPause:
            report.status, report.stopped = "paused", "pause"
        except (ShadowAbort, PortfolioAborted) as exc:
            self._record_abort(exc)
            report.status, report.stopped = "aborted", "abort"
        if report.status == "done" and self._stopped_all():
            report.status, report.stopped = ("aborted", "abort") if self._state().aborted else ("paused", "pause")
        return report

    def _record_abort(self, exc: Exception) -> None:
        if isinstance(exc, PortfolioAborted) or self._state().aborted:
            return  # the portfolio wrote its own abort
        code = str(getattr(exc, "code", "abort"))
        policy.raise_event(self._evidence, _ABORT_EVENTS.get(code, "ledger_evidence_disagree"), f"shadow_abort {code}")

    async def _decide(self, session: date, report: DecideReport) -> None:
        # A replay that stopped after its FAIL record and was never re-run still owes a defect and a pause: write them
        # first, so the stop check below sees the pause (Terra #646 r5). Nothing is written when nothing is owed.
        records = self._evidence.records()
        complete_stored(records, replay_sessions(records), ReplayEnforcementSink(self._evidence))
        if self._stopped_all():
            report.status, report.stopped = "paused", "open_pause"
            return
        if not self._pin_build(report):
            return
        report.recovered = self._recover()
        if self._stopped_all():
            report.status, report.stopped = "paused", "open_pause"
            return
        report.expired = self._expire_day_orders(session, report.recovered)
        inputs = replace(
            self._base_inputs,
            tick_sha256=self._pins.tick_sha256(),
            cost_sha256=self._pins.cost_sha256(),
            scenario_sha256=self._pins.scenario_sha256(),
        )
        try:
            result = evaluate_session(self._evidence, inputs, decision_session=session)
        except SignalsError as exc:
            raise DecideRefused(f"signals:{exc.code}") from None
        report.signals = result.status
        if result.status == STATUS_PAUSED or self._stopped_all():
            report.status, report.stopped = "paused", "signals_paused"
            return
        as_of = result.as_of
        assert as_of is not None
        self._pause_quarantined_held_names(result, inputs, session, as_of)
        if self._stopped_all():
            report.status, report.stopped = "paused", "held_name_check_failed"
            return
        if not self._mark(as_of, report):
            return
        plan = self._portfolio.exit_proposals(session)
        report.skipped.extend((isin, "exit_held_out") for isin in plan.held_out)
        report.skipped.extend((isin, "exit_ambiguous") for isin in plan.ambiguous)
        report.skipped.extend((isin, "exit_waiting") for isin in plan.waiting)
        obligated = set(plan.held_out) | set(plan.ambiguous) | set(plan.waiting) | {p.isin for p in plan.proposals}
        self._resolve_exit_bands(result, plan.proposals, as_of, session)
        for proposal in plan.proposals:
            if self._stopped_all():
                break  # a relay pause ended the loop: the refused exits below are still owed their pause
            await self._place_exit(session, as_of, result, proposal, report)
        self._pause_refused_exits(report)
        if self._stopped_all():
            return
        if result.status == STATUS_EVALUATED:
            await self._strategy_sells(session, as_of, result, obligated, report)
            await self._entries(session, as_of, result, inputs, obligated, report)

    # -- recovery and expiry -----------------------------------------------------------------------------------

    def _recover(self) -> Mapping[str, str]:
        outcomes = self._prep.recover()  # never POSTs
        if not self._state().blocks(policy.STEP_BOOK):
            self._prep.recover_bookings()
        self._prep.scan_audit()
        return outcomes

    def _intent_records(self) -> dict[str, Mapping[str, Any]]:
        return {str(r["intent_id"]): r for r in self._evidence.records() if r.get("kind") == E_INTENT}

    def _expire_day_orders(self, session: date, recovered: Mapping[str, str]) -> list[str]:
        """Close every open order of an earlier session before the mark: a day order does not live past its day."""

        if self._state().blocks(policy.STEP_EXPIRE):
            return []
        today = session_id_for(session)
        intents = self._intent_records()
        done = {str(r["intent_id"]) for r in self._evidence.records() if r.get("kind") == "expiry"}
        expired: list[str] = []
        for order in self._ledger.list_orders(_OPEN_STATES):
            pid = order.proposal_id
            record = intents.get(pid)
            if record is None or record.get("session_id") == today or recovered.get(pid) == "deferred":
                continue
            if pid not in done:
                self._evidence.append(
                    "expiry", {"intent_id": pid, "reason": DAY_CLOSE, "released_quantity": str(record["quantity"])}
                )
            self._ledger.expire_simulated_order(pid, f"day-expiry:{pid}", DAY_CLOSE)
            expired.append(pid)
        return expired

    # -- signals, quarantine and the mark ----------------------------------------------------------------------

    def _open_pause_isins(self, event: str) -> set[str]:
        prefix = f"{policy.SCOPE_ISIN}:"
        return {p.scope[len(prefix):] for p in self._state().open_pauses if p.event == event and p.scope.startswith(prefix)}

    def _pause_quarantined_held_names(self, result: SignalResult, inputs: SignalInputs, session: date, as_of: date) -> None:
        """A held name whose adjusted bar is quarantined may carry an unrecorded split or bonus: pause that ISIN.

        Runs on every decide, whatever the signal status: a non-evaluation day still marks at raw closes and still
        proposes exits, so the check cannot depend on an evaluation. Two readings, one rule (``signals``): the
        suppression the evaluation just recorded, and ``held_names_quarantined`` over the held names (it also covers a
        held name that is not in the eligible set). If the bars cannot be read the run pauses (``stale_data``).
        """

        held = {h.instrument.isin for h in self._portfolio.snapshot().holdings}
        if not held:
            return
        found: set[str] = set()
        for signal in result.signals:
            isin = signal.isin if signal.isin in held else signal.anchor_isin
            if signal.suppressed == SUPPRESS_QUARANTINED and isin in held:
                found.add(isin)
        try:
            found |= held_names_quarantined(inputs, held, as_of, session)
        except PilotDataError as error:
            policy.raise_event(self._evidence, "stale_data", f"held_name_check_failed:{error.code}")
            return
        already = self._open_pause_isins(CORPORATE_ACTION_PAUSE)
        for isin in sorted(found - already):
            policy.raise_event(self._evidence, CORPORATE_ACTION_PAUSE, SUPPRESS_QUARANTINED, isin=isin)

    def _simulator_drawdown(self) -> Decimal:
        state = self._adapter.portfolio_state()
        equity, peak = Decimal(str(state["equity"])), Decimal(str(state["peak_equity"]))
        return ((equity - peak) / peak).quantize(Decimal("0.000001"))

    def _mark(self, as_of: date, report: DecideReport) -> bool:
        isins = sorted(h.instrument.isin for h in self._portfolio.snapshot().holdings)
        closes = self._ports.reference.closes(as_of, isins) if isins else {}
        actions = self._ports.reference.structural_actions(as_of, isins) if isins else {}
        try:
            self._portfolio.mark_session(
                as_of, closes, structural_actions=actions or None, simulator_drawdown_pct=self._simulator_drawdown()
            )
        except PortfolioError as exc:
            if exc.code != "mark_missing":
                raise
            report.status, report.stopped = "paused", "mark_missing"
            return False
        report.marked = True
        return True

    # -- bands, sizing and one intent --------------------------------------------------------------------------

    def _resolve_exit_bands(
        self, result: SignalResult, proposals: Sequence[ExitProposal], as_of: date, session: date
    ) -> None:
        """The signal step bands only names ranked within the hold cutoff, so a held name being exited has none.

        Resolve it here. A band that cannot be resolved pauses that ISIN's entries (``band_ambiguity``); the sell goes on.
        """

        already = self._open_pause_isins("band_ambiguity")
        for proposal in proposals:
            if proposal.isin in result.bands or proposal.isin in already:
                continue
            try:
                observed = band_for_upcoming_session(
                    self._base_inputs.store, isin=proposal.isin, prior_session=as_of, session=session,
                    calendar=self._base_inputs.calendar, workspace="india",
                )
            except PilotDataError:
                observed = None
            if observed is None or observed.status == "unknown":
                policy.raise_event(self._evidence, "band_ambiguity", "exit_name_band_unresolved", isin=proposal.isin)
                already.add(proposal.isin)

    def _limit(self, ref: Decimal, side: Side, session: date, series: str) -> Decimal:
        tick = resolve_nse_cash_tick(
            session_date=session, band_reference_price=ref, instrument_class=InstrumentClass.EQUITY, series=series
        ).tick
        offset = Decimal(self._base_inputs.strategy.params.limit_offset_bps)
        sign = _ONE if side is Side.BUY else -_ONE
        return align_limit(ref * (_ONE + sign * offset / _BPS), tick, side)

    def _vm_body(
        self, proposal_id: str, instrument: Instrument, side: str, quantity: int, limit: Decimal, reason: str,
        batch_id: Optional[str],
    ) -> Mapping[str, Any]:
        return intent_body(
            intent_id=vm_intent_id_for(proposal_id), proposal_id=proposal_id, side=side.lower(),
            stock_code=instrument.stock_code, isin=instrument.isin, quantity=quantity,
            limit_price=format(limit.quantize(Decimal("0.01")), "f"), reason=reason, batch_id=batch_id,
            limits_sha256=self._identity.limits_sha256, params_sha256=self._identity.params_sha256,
            key_id=self._identity.key_id,
        )

    def _resolve_icici_nse_symbol(self, session: date, instrument: Instrument) -> tuple[Optional[str], Optional[str]]:
        """Resolve today's NSE symbol for ``instrument.stock_code`` from the exact IST session-date ICICI master.

        Never falls back to ``latest_snapshot`` or ``instrument.symbol``. Missing snapshot or row refuses with
        ``icici_master_missing``.
        """

        store = self._base_inputs.store
        try:
            snapshot = security_master.snapshot_on(store, session)
        except PilotDataError as exc:
            if exc.code == "store_read_only":
                return None, "icici_master_missing"
            return None, f"icici_master_invalid:{exc.code}"
        if snapshot is None or snapshot.snapshot_date != session:
            return None, "icici_master_missing"
        try:
            row = security_master.lookup_stock_code(store, snapshot, instrument.stock_code)
        except PilotDataError as exc:
            return None, f"icici_master_invalid:{exc.code}"
        if row is None or not row.nse_symbol.strip():
            return None, "icici_master_missing"
        return row.nse_symbol, None

    async def _submit(
        self, *, session: date, instrument: Instrument, side: str, quantity: int, limit: Decimal, reason: str,
        batch_id: Optional[str], signal_id: str, leg: str, report: DecideReport,
    ) -> Optional[PrepareResult]:
        """One intent through every gate. The policy table is asked first, then the body is checked, then SL-9 runs."""

        sell = side == "SELL"
        policy_side = policy.SIDE_SELL if sell else policy.SIDE_BUY
        state = self._state()
        if state.blocks(policy.STEP_ADMIT, isin=instrument.isin, side=policy_side) or state.blocks(
            policy.STEP_MINT, isin=instrument.isin, side=policy_side
        ):
            report.skipped.append((instrument.isin, "policy_blocked"))
            return None
        session_id = session_id_for(session)
        proposal_id = self._prep.proposal_id(session_id, signal_id, leg)
        if proposal_id in self._intent_records():
            report.skipped.append((instrument.isin, "already_prepared"))
            return None
        try:
            body = self._vm_body(proposal_id, instrument, side, quantity, limit, reason, batch_id)
        except MintMismatch as exc:  # a body the VM would refuse is refused here, before anything is written
            if leg == LEG_EXIT:
                # A stop or flatten exit that cannot be minted is never retried by anyone else: the run pauses (D-08)
                # so it cannot be dropped as one more skipped line. The pause is raised once the exit loop ends
                # (``_pause_refused_exits``), not here: a mid-loop pause would stop the loop and drop every exit after
                # this one. An entry may stay a skip.
                report.refused_exits.append(exc.reason)
                report.skipped.append((instrument.isin, f"exit_body_invalid:{exc.reason}"))
                return None
            report.skipped.append((instrument.isin, f"body_invalid:{exc.reason}"))
            return None
        nse_symbol: Optional[str] = None
        if self._evidence.manifest.cas_procedure_version is not None:
            nse_symbol, icici_refusal = self._resolve_icici_nse_symbol(session, instrument)
            if icici_refusal is not None:
                report.skipped.append((instrument.isin, icici_refusal))
                return None
        try:
            samples = self._ports.quotes.samples(instrument)
        except RelayError as error:
            self._stop_for_relay_error(error)
            report.skipped.append((instrument.isin, "quote_unavailable"))
            return None
        self._mint.register(proposal_id, body)
        outcome = await self._prep.prepare(
            session_id=session_id, signal_id=signal_id, leg=leg, symbol=instrument.symbol, side=side,
            quantity=quantity, limit_price=limit, samples=samples, nse_symbol=nse_symbol,
        )
        report.intents.append((proposal_id, outcome.status))
        return outcome

    def _pause_refused_exits(self, report: DecideReport) -> None:
        """One ``contract_mismatch`` pause (scope all) for every exit body refused in the loop that just ended.

        The loop may have ended early on a relay pause: the refused exits are still owed their pause, written after the
        relay's own. Only an abort skips it (the run is over and the abort is the record)."""

        if not report.refused_exits:
            return
        if self._state().aborted:
            report.refused_exits.clear()
            return
        reasons = ",".join(dict.fromkeys(report.refused_exits))
        report.refused_exits.clear()
        policy.raise_event(self._evidence, "contract_mismatch", f"exit_body_invalid:{reasons}")

    def _stop_for_relay_error(self, error: RelayError) -> None:
        """A relay failure outside the mint (the quote read): the table says pause or abort, never carry on."""

        verdict = record_relay_stop(self._evidence, error)
        assert verdict.event is not None
        if verdict.kind == vm_codes.ABORT:
            raise RunnerAbort(verdict.event)

    def _series_of(self, result: SignalResult, isin: str) -> str:
        for signal in result.signals:
            if isin in (signal.isin, signal.anchor_isin):
                return signal.series
        return "EQ"

    def _attempt_number(self, obligation_id: str) -> int:
        prefix = f"{obligation_id}-t"
        return 1 + sum(1 for pid in self._intent_records() if pid.startswith(prefix))

    async def _place_exit(
        self, session: date, as_of: date, result: SignalResult, proposal: ExitProposal, report: DecideReport
    ) -> None:
        instrument = self._by_isin[proposal.isin]
        today = session_id_for(session)
        prefix = f"{proposal.obligation_id}-t"
        if any(pid.startswith(prefix) and rec.get("session_id") == today for pid, rec in self._intent_records().items()):
            report.skipped.append((proposal.isin, "exit_already_prepared"))
            return
        ref = self._ports.reference.closes(as_of, [proposal.isin]).get(proposal.isin)
        if ref is None:
            report.skipped.append((proposal.isin, "exit_no_reference_price"))
            return
        iid = exit_intent_id(proposal.obligation_id, self._attempt_number(proposal.obligation_id))
        limit = self._limit(ref, Side.SELL, session, self._series_of(result, proposal.isin))
        await self._submit(
            session=session, instrument=instrument, side="SELL", quantity=proposal.quantity, limit=limit,
            reason=proposal.reason, batch_id=proposal.batch_id, signal_id=iid, leg=LEG_EXIT, report=report,
        )

    async def _strategy_sells(
        self, session: date, as_of: date, result: SignalResult, obligated: set[str], report: DecideReport
    ) -> None:
        """Sell a held name that fell out of the hold cutoff, unless that name already owes an exit.

        A second sell on the same shares would race the obligation (and an unrelated sell on a name with an open halve is
        ``ambiguous_exit_fill``), so it is suppressed, not queued. A name under a corporate-action or ambiguity pause is
        not sold at a quote that may be adjusted.
        """

        cutoff = self._base_inputs.strategy.params.hold_rank_cutoff
        by_isin = {s.isin: s for s in result.signals}
        frozen = self._open_pause_isins(CORPORATE_ACTION_PAUSE) | self._open_pause_isins(policy.AMBIGUOUS_EXIT_FILL)
        for holding in self._portfolio.snapshot().holdings:
            isin = holding.instrument.isin
            signal = by_isin.get(isin)
            if signal is not None and signal.rank is not None and signal.rank <= cutoff:
                continue
            if isin in obligated:
                report.skipped.append((isin, "strategy_sell_suppressed_open_exit"))
                continue
            if isin in frozen:
                report.skipped.append((isin, "strategy_sell_suppressed_pause"))
                continue
            if self._stopped_all():
                return
            ref = self._ports.reference.closes(as_of, [isin]).get(isin)
            if ref is None:
                report.skipped.append((isin, "strategy_sell_no_reference_price"))
                continue
            limit = self._limit(ref, Side.SELL, session, self._series_of(result, isin))
            await self._submit(
                session=session, instrument=holding.instrument, side="SELL", quantity=holding.quantity, limit=limit,
                reason="exit", batch_id=None, signal_id=f"swing-{as_of:%Y%m%d}-{isin}", leg=LEG_SWING, report=report,
            )

    async def _entries(
        self, session: date, as_of: date, result: SignalResult, inputs: SignalInputs, obligated: set[str],
        report: DecideReport,
    ) -> None:
        if not result.entries_possible:
            return
        params, limits = inputs.strategy.params, inputs.strategy.limits
        ranked = sorted((s for s in result.signals if s.rank is not None), key=lambda s: s.rank or 0)
        for signal in ranked[: params.max_positions]:
            if self._stopped_all():
                return
            isin = signal.isin
            instrument = self._by_isin.get(isin)
            if instrument is None or signal.suppressed is not None or signal.buy_blocked or isin in obligated:
                report.skipped.append((isin, "entry_not_eligible"))
                continue
            reasons = self._portfolio.entry_block_reasons(isin)
            if reasons:
                report.skipped.append((isin, "entry_blocked:" + ",".join(reasons)))
                if any(r in reasons for r in ("halt_latch", "pilot_ended", "stop_open", "exit_open", "run_ended", "run_paused", "run_aborted")):
                    return
                continue
            snap = self._portfolio.snapshot()  # reservations of the intents before this one are already in it
            held = {h.instrument.isin for h in snap.holdings} | {b.instrument.isin for b in snap.open_buys}
            if isin in held:
                continue
            if len(held) >= params.max_positions:
                return
            ref = self._ports.reference.closes(as_of, [isin]).get(isin)
            adv = self._ports.reference.adv(isin, as_of)
            if ref is None or adv is None:
                report.skipped.append((isin, "entry_no_reference_or_adv"))
                continue
            deployable = snap.cash - snap.reserved
            budget = min(Decimal(limits.per_position_cap), deployable, Decimal(params.liquidity_adv_fraction) * adv)
            quantity = int(budget // ref)
            if quantity < 1:
                report.skipped.append((isin, "entry_budget_below_one_share"))
                continue
            limit = self._limit(ref, Side.BUY, session, signal.series)
            # 62 sizes from the reference close. The guard prices the cap at the limit (a little above the close), so a
            # name sized at exactly the cap would be denied: also bound the notional at the limit by the cap.
            quantity = min(
                quantity, int(deployable / (limit * (_ONE + ENTRY_CASH_BUFFER))), int(Decimal(limits.per_position_cap) // limit)
            )
            if quantity < 1:
                report.skipped.append((isin, "entry_budget_below_one_share"))
                continue
            await self._submit(
                session=session, instrument=instrument, side="BUY", quantity=quantity, limit=limit, reason="entry",
                batch_id=None, signal_id=f"sig-{as_of:%Y%m%d}-{isin}", leg=LEG_ENTRY, report=report,
            )

    # -- hand flatten -------------------------------------------------------------------------------------------

    def hand_flatten(self, session: date, reason: str, *, include_corporate_action: bool = False) -> DecideReport:
        """The operator flattens every holding by hand: pause entries, then sell under flatten obligation ids.

        A name with an open ``unresolved_corporate_action`` pause is left alone (the runbook default is to leave it
        paused: its quote may be unadjusted) unless ``include_corporate_action`` says the operator reviewed it.
        """

        if not isinstance(reason, str) or not reason.strip():
            raise DecideRefused("reason_required")
        self._refuse_unless_decidable(session, require_cas=False)
        report = DecideReport(session)
        try:
            asyncio.run(self._hand_flatten(session, reason.strip(), report, include_corporate_action))
        except RunnerAbort:
            report.status, report.stopped = "aborted", "abort"
        except RelayPause:
            report.status, report.stopped = "paused", "pause"
        except (ShadowAbort, PortfolioAborted) as exc:
            self._record_abort(exc)
            report.status, report.stopped = "aborted", "abort"
        if report.status == "done" and self._stopped_all():  # a refused exit pauses the run: the report must say so
            report.status, report.stopped = ("aborted", "abort") if self._state().aborted else ("paused", "pause")
        return report

    async def _hand_flatten(
        self, session: date, reason: str, report: DecideReport, include_corporate_action: bool
    ) -> None:
        if self._stopped_all():
            report.status, report.stopped = "paused", "open_pause"
            return
        if not self._pin_build(report):
            return
        as_of = previous_session(self._base_inputs.calendar, session)
        self._evidence.append("latch", {"latch": "hand_flatten", "scope": "all", "reason": "operator_requested"})
        if not any(p.event == "divergence_breach" and p.scope == policy.SCOPE_ENTRIES for p in self._state().open_pauses):
            policy.raise_event(self._evidence, "divergence_breach", HAND_FLATTEN_PAUSE_REASON)
        report.recovered = self._recover()
        report.expired = self._expire_day_orders(session, report.recovered)
        frozen = set() if include_corporate_action else self._open_pause_isins(CORPORATE_ACTION_PAUSE)
        for holding in self._portfolio.snapshot().holdings:
            if self._stopped_all():
                break  # a relay pause ended the loop: the refused exits below are still owed their pause
            isin = holding.instrument.isin
            if isin in frozen:
                report.skipped.append((isin, "flatten_skipped_corporate_action_pause"))
                continue
            ref = self._ports.reference.closes(as_of, [isin]).get(isin)
            if ref is None:
                report.skipped.append((isin, "flatten_no_reference_price"))
                continue
            obligation = exit_obligation_id("flatten", isin, session)
            if any(p.startswith(f"{obligation}-t") for p in self._intent_records()):
                report.skipped.append((isin, "flatten_already_prepared"))
                continue
            iid = exit_intent_id(obligation, 1)
            limit = self._limit(ref, Side.SELL, session, "EQ")
            await self._submit(
                session=session, instrument=holding.instrument, side="SELL", quantity=holding.quantity, limit=limit,
                reason="flatten", batch_id=_hand_batch_id(session, isin, holding.quantity), signal_id=iid,
                leg=LEG_EXIT, report=report,
            )
        self._pause_refused_exits(report)

    # -- close --------------------------------------------------------------------------------------------------

    def close(self, session: date) -> CloseReport:
        report = CloseReport(session)
        _refuse_unless_qualifying_started(self._evidence)
        _recover_owed_mutation_abort(self._evidence)
        state = self._state()
        if state.aborted:
            report.outcome = "aborted"
        else:
            require_manifest_cas_procedure(self._evidence.manifest)
            # As in ``decide``: a replay that stopped after its FAIL record still owes a pause, and nothing may be booked
            # or expired past it (#646 residual).
            records = self._evidence.records()
            complete_stored(records, replay_sessions(records), ReplayEnforcementSink(self._evidence))
            state = self._state()
            if state.aborted:
                report.outcome = "aborted"
            elif any(p.scope == policy.SCOPE_ALL for p in state.open_pauses):
                report.outcome = "paused"  # nothing is booked or expired under an open pause: resume first
            else:
                try:
                    self._close_steps(session, report)
                    self._record_reconciliation(session)
                except RunnerAbort:
                    report.outcome = "aborted"
                except RelayPause:
                    report.outcome = "paused"
                except (ShadowAbort, PortfolioAborted) as exc:
                    self._record_abort(exc)
                    report.outcome = "aborted"
        self._evidence.append(
            "session_close", {"outcome": report.outcome, "record_count": len(self._evidence.records())}
        )
        seq, head = self._evidence.head()
        built = build_report(
            self._evidence.records(), run_class=self._evidence.manifest.run_class, seq=seq, head=head
        )
        report.summary = built.summary
        report.witness = self._evidence.witness_line()
        return report

    def _close_steps(self, session: date, report: CloseReport) -> None:
        self._recover()  # SL-9, then the ledger-to-evidence booking match, before any new booking or expiry
        records = self._evidence.records()
        decided = [str(r["intent_id"]) for r in records if r.get("kind") == E_VM_DECISION]
        attempted = {str(r["intent_id"]) for r in records if r.get("kind") in ("attempt", E_ATTEMPT_INCONCLUSIVE)}
        intents = self._intent_records()
        reservations = {
            str(r["intent_id"]): str(r["reservation_created_at"]) for r in records if r.get("kind") == "reservation"
        }
        pending = [pid for pid in decided if pid not in attempted and pid in intents and not self._stopped_all()]
        close_attempts = getattr(self._ports.fills, "close_attempts", None)
        if callable(close_attempts) and pending:
            self._close_batched(session, report, pending, intents, reservations, close_attempts)
        else:
            for pid in pending:
                if self._stopped_all():
                    break
                self._close_one_query(report, pid, intents[pid], reservations.get(pid, ""))
        self._finish_recorded_attempts(report, intents)
        report.released = [*report.released, *self._prep.release_inconclusive()]
        self._portfolio.session_end_report(session)

    def _record_reconciliation(self, session: date) -> None:
        """Account, marks, charges, the mutation reading, and the D-30 monitor. Idempotent. No broker call."""

        records = self._evidence.records()
        self._record_account_snapshot(session, records)
        self._record_close_compares(session, records)
        self._record_charge_checks(records)
        self._record_signal_replay(records)
        self._record_mutation_check(session)
        reconcile.apply_monitor(self._evidence)

    def _record_account_snapshot(self, session: date, records: Sequence[Mapping[str, Any]]) -> None:
        day = session.isoformat()
        if any(r.get("kind") == "account_snapshot" and r.get("as_of_date") == day for r in records):
            return
        snap = self._portfolio.snapshot()
        held = sum((holding.cost for holding in snap.holdings), Decimal(0))
        marks = [r for r in records if r.get("kind") == "mark"]
        payload = reconcile.account_snapshot_payload(
            session, self._ledger.simulated_cash_view(), held_capital=held, mark=marks[-1] if marks else None
        )
        self._evidence.append("account_snapshot", payload)

    def _record_close_compares(self, session: date, records: Sequence[Mapping[str, Any]]) -> None:
        snap = self._portfolio.snapshot()
        if not snap.holdings:
            return
        day = session.isoformat()
        already = {
            str(r.get("isin"))
            for r in records
            if r.get("kind") == "close_compare" and r.get("as_of_date") == day
        }
        breeze = _breeze_by_symbol(records)
        bhav = _reference_closes(self._ports.reference, session, [h.instrument.isin for h in snap.holdings])
        for holding in snap.holdings:
            isin = holding.instrument.isin
            if isin in already:
                continue
            body: dict[str, Any] = {"as_of_date": day, "isin": isin, "symbol": holding.instrument.symbol}
            price = bhav.get(isin)
            if price is not None:
                body["bhavcopy_close"] = format(price, "f")
            broker = breeze.get(holding.instrument.symbol)
            if broker is not None:
                body["breeze_close"] = format(broker, "f")
            self._evidence.append("close_compare", body)

    def _record_charge_checks(self, records: Sequence[Mapping[str, Any]]) -> None:
        seen = {str(r.get("intent_id")) for r in records if r.get("kind") == "charge_check"}
        intents = {str(r.get("intent_id")): r for r in records if r.get("kind") == "intent" and r.get("intent_id")}
        pending_fills: list[tuple[str, Mapping[str, Any], Mapping[str, Any] | None, dict[str, Any]]] = []
        for record in records:
            if record.get("kind") != "fill_result":
                continue
            intent_id = str(record.get("intent_id") or "")
            if not intent_id or intent_id in seen:
                continue
            seen.add(intent_id)
            pending_fills.append((intent_id, record, intents.get(intent_id), _recorded_charge_lines(record)))
        two_sided_groups = self._two_sided_charge_groups(pending_fills)
        pause = False
        handled_groups: set[tuple[str, date]] = set()
        for intent_id, record, intent, lines in pending_fills:
            raw = record.get("charges")
            booked = Decimal(str(raw)) if raw is not None else None
            group_key = self._charge_group_key(record, intent) if lines else None
            if group_key is not None and group_key in two_sided_groups:
                if group_key in handled_groups:
                    continue
                handled_groups.add(group_key)
                verdict = self._check_two_sided_group(two_sided_groups[group_key], group_key[1])
                for item_id, _rec, _int, _ln in two_sided_groups[group_key]:
                    self._append_charge_check(item_id, verdict)
                pause = pause or verdict.pauses_entries
                continue
            estimate = None
            failed = False
            if lines:
                try:
                    estimate = self._recompute_charges(record, intent)
                except (CostModelError, ScheduleNotEffective, InputError, KeyError):
                    failed = True
            if failed:
                verdict = reconcile.ChargeVerdict(
                    "breach", True, False, reconcile.CHARGE_COMPONENTS, reconcile.NOT_VERIFIABLE
                )
            else:
                preview = self._preview_lines(record, intent, lines) if lines else None
                verdict = reconcile.compare_charges(
                    booked_charges=booked,
                    recorded_lines=lines,
                    preview=preview,
                    estimate=estimate,
                    tolerance=Decimal("0.01"),
                )
            self._append_charge_check(intent_id, verdict)
            pause = pause or verdict.pauses_entries
        if not pause:
            return
        state = policy.run_state(self._evidence)
        if any(item.event == reconcile.CHARGE_BREACH_EVENT for item in state.open_pauses):
            return
        policy.raise_event(
            self._evidence, reconcile.CHARGE_BREACH_EVENT, "a charge component differs from the pinned schedule by more than 0.01"
        )

    def _append_charge_check(self, intent_id: str, verdict: reconcile.ChargeVerdict) -> None:
        body: dict[str, Any] = {
            "intent_id": intent_id,
            "status": verdict.status,
            "pauses_entries": verdict.pauses_entries,
            "cost_schedule_defect": verdict.cost_schedule_defect,
            "not_verifiable": list(verdict.not_verifiable),
        }
        if verdict.unverified:
            body["unverified"] = list(verdict.unverified)
        self._evidence.append("charge_check", body)

    def _charge_group_key(
        self, fill: Mapping[str, Any], intent: Mapping[str, Any] | None
    ) -> tuple[str, date] | None:
        if intent is None or not intent.get("isin"):
            return None
        try:
            return str(intent["isin"]), _trade_date_of(fill)
        except InputError:
            return None

    def _two_sided_charge_groups(
        self, pending_fills: Sequence[tuple[str, Mapping[str, Any], Mapping[str, Any] | None, dict[str, Any]]]
    ) -> dict[tuple[str, date], list[tuple[str, Mapping[str, Any], Mapping[str, Any] | None, dict[str, Any]]]]:
        by_key: dict[tuple[str, date], list[tuple[str, Mapping[str, Any], Mapping[str, Any] | None, dict[str, Any]]]] = {}
        for item in pending_fills:
            _intent_id, fill, intent, lines = item
            if not lines:
                continue
            key = self._charge_group_key(fill, intent)
            if key is not None:
                by_key.setdefault(key, []).append(item)
        out: dict[tuple[str, date], list[tuple[str, Mapping[str, Any], Mapping[str, Any] | None, dict[str, Any]]]] = {}
        for key, group in by_key.items():
            sides = {str(intent.get("side") or "").upper() for _id, _f, intent, _ln in group if intent is not None}
            if {"BUY", "SELL"} <= sides:
                out[key] = group
        return out

    def _check_two_sided_group(
        self,
        group: Sequence[tuple[str, Mapping[str, Any], Mapping[str, Any] | None, dict[str, Any]]],
        trade_date: date,
    ) -> reconcile.ChargeVerdict:
        try:
            schedules = getattr(self._ports.fills, "charge_schedules", None)
            if schedules is None:
                schedules = load_schedule_set()
            schedule = schedules.for_date(trade_date)
            fills: list[TradeFill] = []
            summed_lines: dict[str, Decimal] = {name: Decimal(0) for name in reconcile.CHARGE_COMPONENTS}
            total_booked = Decimal(0)
            has_booked = True
            for intent_id, fill, intent, lines in group:
                if intent is None:
                    raise InputError("priced fill has no intent")
                fills.append(
                    TradeFill(
                        intent_id,
                        str(intent["isin"]),
                        schedule.exchange,
                        Side(str(intent["side"]).upper()),
                        _whole_shares(fill.get("filled_quantity")),
                        Decimal(str(fill["price"])),
                        trade_date,
                    )
                )
                raw = fill.get("charges")
                if raw is None:
                    has_booked = False
                else:
                    total_booked += Decimal(str(raw))
                for name in reconcile.CHARGE_COMPONENTS:
                    val = lines.get(name)
                    if val is None:
                        return reconcile.ChargeVerdict(
                            "unverified", False, False, (name,), reconcile.NOT_VERIFIABLE
                        )
                    summed_lines[name] += Decimal(str(val))
            estimate = price_close_group(fills, schedule)
        except (CostModelError, ScheduleNotEffective, InputError, KeyError, ArithmeticError):
            return reconcile.ChargeVerdict(
                "breach", True, False, reconcile.CHARGE_COMPONENTS, reconcile.NOT_VERIFIABLE
            )
        return reconcile.compare_charges(
            booked_charges=total_booked if has_booked else None,
            recorded_lines=summed_lines,
            preview=None,
            estimate=estimate,
            tolerance=Decimal("0.01"),
        )

    def _recompute_charges(
        self, fill: Mapping[str, Any], intent: Mapping[str, Any] | None
    ) -> Any:
        """The pinned schedule's contract note for the booked quantity and price. One order, so a preview can be compared."""

        if intent is None:
            raise InputError("priced fill has no intent")
        trade_date = _trade_date_of(fill)
        quantity = _whole_shares(fill.get("filled_quantity"))
        price = Decimal(str(fill["price"]))
        side = Side(str(intent["side"]).upper())
        schedules = getattr(self._ports.fills, "charge_schedules", None)
        if schedules is None:
            schedules = load_schedule_set()
        schedule = schedules.for_date(trade_date)
        return price_close_fill(
            order_id=str(fill["intent_id"]),
            isin=str(intent["isin"]),
            side=side,
            quantity=quantity,
            price=price,
            trade_date=trade_date,
            schedule=schedule,
        )

    def _preview_lines(
        self, fill: Mapping[str, Any], intent: Mapping[str, Any] | None, lines: Mapping[str, Any]
    ) -> Mapping[str, Any] | None:
        """One read-only preview when a port is wired and the booking has component lines. Absence is not a defect."""

        port = self._ports.preview
        if port is None or intent is None or not lines:
            return None
        isin = str(intent.get("isin") or "")
        instrument = self._by_isin.get(isin)
        if instrument is None:
            return None
        try:
            quantity = _whole_shares(fill.get("filled_quantity"))
            price = Decimal(str(fill["price"]))
            action = str(intent["side"]).lower()
        except (InputError, KeyError, ArithmeticError):
            return None
        if action not in ("buy", "sell"):
            return None
        try:
            preview = port.preview(stock_code=instrument.stock_code, action=action, quantity=quantity, price=price)
        except (RelayError, ValueError, TypeError):
            return None
        if not isinstance(preview, Mapping) or not preview:
            return None
        return preview

    def _record_signal_replay(self, records: Sequence[Mapping[str, Any]]) -> None:
        """A supplied replay hook. A divergence pauses entries through POLICY and leaves an open defect."""

        port = self._ports.signal_replay
        if port is None:
            return
        if any(r.get("kind") == "signal_replay" for r in records) or any(
            r.get("kind") == "replay_defect" and r.get("code") == "signal_replay_mismatch" for r in records
        ):
            return
        day = session_date_of(self._evidence.session_id).isoformat()
        matched, detail = port.verify(records)
        if matched:
            if detail != "no_session_signals":
                self._evidence.append(
                    "signal_replay",
                    {"as_of_date": day, "status": "matched", "detail": str(detail or "matched")[:500]},
                )
            return
        self._evidence.append(
            "signal_replay",
            {"as_of_date": day, "status": "mismatch", "detail": str(detail or "mismatch")[:500]},
        )
        self._evidence.append("replay_defect", {"code": "signal_replay_mismatch", "detail": "unresolved"})
        state = policy.run_state(self._evidence)
        if any(item.event == "signal_replay_mismatch" for item in state.open_pauses):
            return
        policy.raise_event(
            self._evidence,
            "signal_replay_mismatch",
            "close signal replay diverged from the recorded signal evidence",
        )

    def _record_mutation_check(self, session: date) -> None:
        day = session.isoformat()
        records = self._evidence.records()
        if any(r.get("kind") == "mutation_check" and r.get("as_of_date") == day for r in records):
            owed = _recover_owed_mutation_abort(self._evidence)
            if owed is not None:
                raise RunnerAbort(owed)
            return
        paged = self._paged_audit()
        if paged is None:
            verdict = reconcile.mutation_from_records(records)
            self._write_mutation_check(day, verdict)
            self._abort_if_authorize(verdict)
            return
        window, chain_ok = paged
        facts = []
        for entry in window:
            route, decision, codes = _audit_fact(entry)
            facts.append(reconcile.AuditFact(route, decision, codes))
            body: dict[str, Any] = {"route": route, "decision": decision}
            if codes:
                body["codes"] = list(codes)
            self._evidence.append("vm_audit", body)
        verdict = reconcile.classify_mutation(facts, _operator_lines(records))
        gaps: list[str] = []
        if not chain_ok:
            gaps.append("chain_unverified")
        if not self._build_matches():
            gaps.append("build_mismatch")
        if verdict.gap:
            gaps.append(verdict.gap)
        qualifying = bool(verdict.qualifying and chain_ok and self._build_matches() and not verdict.abort_text)
        folded = reconcile.MutationVerdict(qualifying, gaps[0] if gaps else None, verdict.abort_text)
        if folded.gap == "reset_without_operator_log":
            self._evidence.append("replay_defect", {"code": "reset_without_operator_log", "detail": "unresolved"})
        self._write_mutation_check(day, folded)
        self._abort_if_authorize(folded)

    def _write_mutation_check(self, day: str, verdict: reconcile.MutationVerdict) -> None:
        body: dict[str, Any] = {"qualifying": verdict.qualifying, "as_of_date": day}
        if verdict.gap:
            body["gap"] = verdict.gap
        if verdict.abort_text:
            body["abort_text"] = verdict.abort_text
        self._evidence.append("mutation_check", body)

    def _abort_if_authorize(self, verdict: reconcile.MutationVerdict) -> None:
        if not verdict.abort_text:
            return
        policy.raise_event(self._evidence, "vm_challenge_or_success", verdict.abort_text)
        raise RunnerAbort(verdict.abort_text)

    def _build_matches(self) -> bool:
        pin = next((r for r in self._evidence.records() if r.get("kind") == "vm_build"), None)
        return pin is not None and pin.get("digest") == self._build.digest

    def _paged_audit(self) -> tuple[list[VmAuditEntry], bool] | None:
        """Page the VM audit when the orders client can. ``None`` keeps the offline record fallback."""

        audit_all = getattr(self._reader._orders, "audit_all", None)
        if not callable(audit_all):
            return None
        try:
            entries = list(audit_all())
        except RelayError as error:
            verdict = record_relay_stop(self._evidence, error)
            assert verdict.event is not None
            if verdict.kind == vm_codes.ABORT:
                raise RunnerAbort(verdict.event) from None
            raise RelayPause(verdict.event) from None
        base_seq, base_sha = self._reader._base_seq, self._reader._base_sha256
        window = [entry for entry in entries if entry.seq > base_seq]
        return window, verify_vm_chain(window, base_seq=base_seq, base_sha256=base_sha)

    def _close_one_query(self, report: CloseReport, pid: str, record: Mapping[str, Any], submitted_at: str) -> None:
        """The default port: one query, and a fill only when the answer is a complete FILLED."""

        query = FillQuery(
            pid, str(record["symbol"]), str(record["side"]), Decimal(str(record["quantity"])),
            Decimal(str(record["limit_price"])), submitted_at,
        )
        fill = self._ports.fills.fill(query)
        attempt_id = _attempt_id(pid)
        self._evidence.append(
            "attempt", {"intent_id": pid, "attempt_id": attempt_id, "outcome": fill.outcome, "reason": fill.reason}
        )
        self._evidence.append(
            "fill_result",
            {"intent_id": pid, "attempt_id": attempt_id, "outcome": fill.outcome, "reason": fill.reason},
        )
        if fill.outcome == OUTCOME_FILLED and None not in (
            fill.quantity, fill.price, fill.charges, fill.schedule_sha256, fill.scenario_set_sha256
        ):
            self._book_answered(pid, record, attempt_id, fill.quantity, fill.price, fill.charges, fill.schedule_sha256, fill.scenario_set_sha256)  # type: ignore[arg-type]
            outcome = "booked"
        else:
            self._evidence.append("attempt_inconclusive", {"intent_id": pid, "code": fill.reason})
            outcome = OUTCOME_INCONCLUSIVE
        report.attempts.append((pid, outcome))

    def _close_batched(
        self,
        session: date,
        report: CloseReport,
        pending: Sequence[str],
        intents: Mapping[str, Mapping[str, Any]],
        reservations: Mapping[str, str],
        close_attempts: Callable[..., Sequence[CloseFill]],
    ) -> None:
        """One ``simulate_intraday`` per symbol-day. Book k=3 only. Release the rest."""

        version = self._evidence.manifest.cas_procedure_version
        if version is None:
            raise InputError("close needs the manifest cas procedure version")
        attempts = [self._close_attempt(session, pid, intents[pid], reservations.get(pid)) for pid in pending]
        fills = {fill.intent_id: fill for fill in close_attempts(attempts, procedure_version=version)}
        for pid in pending:
            if self._stopped_all():
                break
            fill = fills.get(pid)
            if fill is None:
                raise InputError(f"fills port returned nothing for {pid}")
            self._apply_close_fill(report, pid, intents[pid], fill)

    def _close_attempt(
        self, session: date, pid: str, record: Mapping[str, Any], submitted_at: str | None
    ) -> CloseAttempt:
        if not submitted_at:
            raise InputError(f"intent {pid} has no reservation time")
        instrument = next((item for item in self._by_isin.values() if item.symbol == record["symbol"]), None)
        if instrument is None:
            raise InputError(f"intent {pid} has no instrument for {record['symbol']}")
        quantity = Decimal(str(record["quantity"]))
        if quantity != quantity.to_integral_value() or quantity < 1:
            raise InputError(f"intent {pid} quantity is not a whole share count")
        series = str(record.get("quote_series") or record.get("series") or "EQ")
        return CloseAttempt(
            intent_id=pid,
            symbol=str(record["symbol"]),
            nse_symbol=record.get("nse_symbol") if isinstance(record.get("nse_symbol"), str) else None,
            side=str(record["side"]),
            quantity=int(quantity),
            limit_price=Decimal(str(record["limit_price"])),
            submitted_at=_reservation_time(submitted_at),
            isin=instrument.isin,
            series=series,
            stock_code=instrument.stock_code,
            session_date=session,
        )

    def _apply_close_fill(self, report: CloseReport, pid: str, record: Mapping[str, Any], fill: CloseFill) -> None:
        attempt_id = _attempt_id(pid)
        self._evidence.append(
            "attempt", {"intent_id": pid, "attempt_id": attempt_id, "outcome": fill.outcome, "reason": fill.reason}
        )
        self._evidence.append("fill_result", _fill_result_payload(pid, attempt_id, fill))
        if fill.book:
            if None in (fill.quantity, fill.price, fill.charges):
                raise InputError(f"intent {pid} is marked bookable without a k=3 fill")
            self._book_answered(
                pid, record, attempt_id, fill.quantity, fill.price, fill.charges,  # type: ignore[arg-type]
                fill.schedule_sha256, fill.scenario_set_sha256,
            )
            outcome = "booked"
        else:
            outcome = OUTCOME_INCONCLUSIVE if fill.outcome == OUTCOME_INCONCLUSIVE else fill.outcome
        if fill.release_reason == INCONCLUSIVE_NO_FILL:
            self._evidence.append("attempt_inconclusive", {"intent_id": pid, "code": fill.reason})
            if outcome != OUTCOME_INCONCLUSIVE:
                outcome = OUTCOME_INCONCLUSIVE
        elif fill.release_reason == DAY_EXPIRY:
            self._expire_remainder(pid, record, fill.quantity)
        report.attempts.append((pid, outcome))

    def _book_answered(
        self,
        pid: str,
        record: Mapping[str, Any],
        attempt_id: str,
        quantity: Decimal,
        price: Decimal,
        charges: Decimal,
        schedule_sha256: str,
        scenario_set_sha256: str,
    ) -> None:
        """SL-8: ``booking_intent``, the ledger commit, then ``booking_done``. A crash between them is recovered."""

        self._prep.book_fill(
            proposal_id=pid,
            cumulative_quantity=quantity,
            price=price,
            charges=charges,
            schedule_sha256=schedule_sha256,
            scenario_set_sha256=scenario_set_sha256,
            attempt_id=attempt_id,
        )
        if str(record["side"]).upper() == "SELL":
            isin = next((item.isin for item in self._by_isin.values() if item.symbol == record["symbol"]), None)
            if isin is not None:
                self._portfolio.on_booked_sell(isin, int(quantity))

    def _expire_remainder(self, pid: str, record: Mapping[str, Any], filled: Decimal | None) -> None:
        ordered = Decimal(str(record["quantity"]))
        released = ordered - (filled or Decimal(0))
        if released <= 0:
            return
        already = any(
            r.get("kind") == "expiry" and str(r.get("intent_id")) == pid for r in self._evidence.records()
        )
        if not already:
            self._evidence.append(
                "expiry", {"intent_id": pid, "reason": DAY_EXPIRY, "released_quantity": format(released, "f")}
            )
        order = self._ledger.get_order(pid)
        if order is not None and order.state in _OPEN_STATES:
            self._ledger.expire_simulated_order(pid, f"day-expiry:{pid}", DAY_EXPIRY)

    def _finish_recorded_attempts(self, report: CloseReport, intents: Mapping[str, Mapping[str, Any]]) -> None:
        """A restart after a recorded attempt still owes the booking's remainder, and never invents a booking.

        A ledger booking whose ``booking_intent`` is missing aborts inside ``recover_bookings``, which ran first.
        An attempt with no ``booking_intent`` stays unbooked. An open remainder is released.
        """

        records = self._evidence.records()
        booked = {str(r["intent_id"]) for r in records if r.get("kind") == "booking_intent"}
        inconclusive = {str(r["intent_id"]) for r in records if r.get("kind") == E_ATTEMPT_INCONCLUSIVE}
        expired = {str(r["intent_id"]) for r in records if r.get("kind") == "expiry"}
        fresh = {pid for pid, _outcome in report.attempts}
        for record in records:
            if record.get("kind") != "fill_result":
                continue
            pid = str(record["intent_id"])
            if pid in fresh or pid not in intents:
                continue
            order = self._ledger.get_order(pid)
            if order is None or order.state not in _OPEN_STATES:
                continue
            if pid in inconclusive or pid in expired:
                continue
            if pid not in booked:
                self._evidence.append(
                    "attempt_inconclusive",
                    {"intent_id": pid, "code": str(record.get("reason") or INCONCLUSIVE_NO_FILL)},
                )
                report.attempts.append((pid, OUTCOME_INCONCLUSIVE))
                continue
            filled = Decimal(str(record["filled_quantity"])) if record.get("filled_quantity") is not None else None
            self._expire_remainder(pid, intents[pid], filled)
            report.released.append(pid)

    # -- resume and status ---------------------------------------------------------------------------------------

    def resume(self, reason: str, pause_seqs: Optional[Sequence[int]] = None) -> Mapping[str, Any]:
        """The only way to clear a pause. An abort, a run end, a halt and a corporate-action pause are refused, and so is
        an ``ambiguous_exit_fill`` pause while the portfolio still holds the ambiguity."""

        return policy.resume(self._evidence, reason, pause_seqs=pause_seqs, ambiguous_isins=self.ambiguous_exit_isins())

    def ambiguous_exit_isins(self) -> frozenset[str]:
        """The names whose exit fill is still ambiguous in the portfolio (empty unless such a pause is open)."""

        if not any(p.event == policy.AMBIGUOUS_EXIT_FILL for p in self._state().open_pauses):
            return frozenset()
        return self._portfolio.ambiguous_exit_isins()

    def status(self) -> dict[str, Any]:
        state = self._state()
        seq, head = self._evidence.head()
        return {
            "run_id": self._evidence.manifest.run_id,
            "run_class": self._evidence.manifest.run_class,
            "aborted": list(state.abort_events),
            "ended": list(state.ended_events),
            "open_pauses": [{"seq": p.seq, "event": p.event, "scope": p.scope} for p in state.open_pauses],
            "records": seq,
            "head": head,
        }


def _attempt_id(pid: str) -> str:
    return f"att-{pid}"[:128]


def _reservation_time(raw: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise InputError("reservation time is not a timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise InputError("reservation time must be timezone-aware")
    return parsed


def _fill_result_payload(pid: str, attempt_id: str, fill: CloseFill) -> dict[str, Any]:
    """Evidence body for one close. Absent provenance is omitted so older records stay valid."""

    body: dict[str, Any] = {
        "intent_id": pid,
        "attempt_id": attempt_id,
        "outcome": fill.outcome,
        "reason": fill.reason,
        "schedule_sha256": fill.schedule_sha256,
        "scenario_set_sha256": fill.scenario_set_sha256,
    }
    if fill.book and None not in (fill.quantity, fill.price, fill.charges):
        body["filled_quantity"] = format(fill.quantity, "f")  # type: ignore[arg-type]
        body["price"] = format(fill.price, "f")  # type: ignore[arg-type]
        body["charges"] = format(fill.charges, "f")  # type: ignore[arg-type]
        for name, amount in fill.components:
            body[name] = format(amount, "f")
    if fill.result_hash:
        body["result_hash"] = fill.result_hash
    if fill.evidence_fetch_rule:
        body["evidence_fetch_rule"] = fill.evidence_fetch_rule
    for view in fill.scenarios:
        prefix = f"k{view.k_ticks}"
        if view.k_ticks not in (1, 2, 3):
            continue
        body[f"{prefix}_outcome"] = view.outcome
        body[f"{prefix}_reason"] = view.reason
        body[f"{prefix}_filled_quantity"] = str(view.filled_quantity)
    _put(body, "cas_class", fill.cas_class)
    _put(body, "cas_sub_reason", fill.cas_sub_reason)
    _put(body, "cas_detail", fill.cas_detail)
    _put(body, "snapshot_date", fill.snapshot_date)
    _put(body, "snapshot_sha256", fill.snapshot_sha256)
    _put(body, "index_sha256", fill.index_sha256)
    if fill.procedure_version is not None:
        body["procedure_version"] = fill.procedure_version
    _put(body, "spec_sha256", fill.spec_sha256)
    _put(body, "impl_sha256", fill.impl_sha256)
    _put(body, "u24_status", fill.u24_status)
    _put(body, "icici_snapshot_date", fill.icici_snapshot_date)
    _put(body, "icici_snapshot_sha256", fill.icici_snapshot_sha256)
    _put(body, "icici_row_sha256", fill.icici_row_sha256)
    if fill.volume_ratio is not None:
        body["volume_ratio"] = format(fill.volume_ratio, "f")
    if fill.breeze_close is not None:
        body["breeze_close"] = format(fill.breeze_close, "f")
    return body


def _put(body: dict[str, Any], key: str, value: str | None) -> None:
    if isinstance(value, str) and value:
        body[key] = value


_AUDIT_CODE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}\Z")


def _recorded_charge_lines(record: Mapping[str, Any]) -> dict[str, Decimal] | None:
    lines: dict[str, Decimal] = {}
    for name in reconcile.CHARGE_COMPONENTS:
        raw = record.get(name)
        if raw is None:
            continue
        lines[name] = Decimal(str(raw))
    return lines or None


def _trade_date_of(record: Mapping[str, Any]) -> date:
    session_id = str(record.get("session_id") or "")
    if len(session_id) == 10 and session_id.startswith("s-") and session_id[2:].isdigit():
        raw = session_id[2:]
        return date(int(raw[0:4]), int(raw[4:6]), int(raw[6:8]))
    raise InputError("priced fill has no session date")


def _whole_shares(raw: Any) -> int:
    amount = Decimal(str(raw))
    if amount != amount.to_integral_value() or amount < 1:
        raise InputError("filled quantity is not a whole share count")
    return int(amount)


def _operator_lines(records: Sequence[Mapping[str, Any]]) -> list[str]:
    lines: list[str] = []
    for record in records:
        if record.get("kind") == "operator_review" and isinstance(record.get("line"), str):
            lines.append(str(record["line"]))
        elif record.get("kind") == "resume" and isinstance(record.get("reason"), str):
            lines.append(str(record["reason"]))
    return lines


def _audit_fact(entry: VmAuditEntry) -> tuple[str, str, tuple[str, ...]]:
    raw_route = entry.raw.get("route")
    route = raw_route if isinstance(raw_route, str) else ""
    if not _AUDIT_CODE.fullmatch(route):
        tail = route.rsplit("/", 1)[-1]
        route = tail if _AUDIT_CODE.fullmatch(tail) else "unmapped"
    decision = entry.decision if _AUDIT_CODE.fullmatch(entry.decision) else "unmapped"
    codes = tuple(code for code in entry.codes if _AUDIT_CODE.fullmatch(code))
    return route, decision, codes


def _breeze_by_symbol(records: Sequence[Mapping[str, Any]]) -> dict[str, Decimal]:
    intents = {str(r.get("intent_id")): r for r in records if r.get("kind") == "intent"}
    found: dict[str, Decimal] = {}
    for record in records:
        if record.get("kind") != "fill_result" or record.get("breeze_close") is None:
            continue
        intent = intents.get(str(record.get("intent_id")))
        if intent is None or not intent.get("symbol"):
            continue
        found[str(intent["symbol"])] = Decimal(str(record["breeze_close"]))
    return found


def _reference_closes(reference: Any, session: date, isins: Sequence[str]) -> dict[str, Decimal]:
    """Local bhavcopy closes for held names. A failure leaves the compare without an invented price."""

    try:
        raw = reference.closes(session, isins)
    except Exception:
        return {}
    if not isinstance(raw, Mapping):
        return {}
    prices: dict[str, Decimal] = {}
    for isin, price in raw.items():
        if isinstance(price, Decimal) and price.is_finite():
            prices[str(isin)] = price
    return prices


def _hand_batch_id(session: date, isin: str, quantity: int) -> str:
    digest = hashlib.sha256(f"hand|{session.isoformat()}|{isin}:{quantity}".encode("ascii")).hexdigest()[:12]
    return f"flatten-{session:%Y%m%d}-{digest}"


# --- opening a run and assembling the runner -------------------------------------------------------------------------


class OpenRunRefused(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def require_open_run_cas_procedure(version: Any) -> ProcedureEntry:
    """Verify the requested CAS procedure version is approved, unrevoked and matches running code (D-34)."""

    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise OpenRunRefused("cas_procedure_version_invalid")
    try:
        log = _cas_class.load_procedure_log()
    except (ValueError, OSError) as exc:
        raise OpenRunRefused("cas_procedure_file_invalid") from exc
    entry = _cas_class.approved_entry(log, version)
    if entry is None:
        raise OpenRunRefused("cas_procedure_revoked" if version in log.revoked else "cas_procedure_unapproved")
    spec, impl = _cas_snapshots.running_identity()
    if entry.spec_sha256 != spec or entry.impl_sha256 != impl:
        raise OpenRunRefused("cas_procedure_identity_differs")
    return entry


def require_manifest_cas_procedure(manifest: RunManifest) -> ProcedureEntry:
    """Verify a run manifest's pinned CAS procedure version and hashes against the live approval log and code (D-34).

    Refuses ``cas_procedure_version_missing`` when the pin is absent, and ``cas_procedure_version_changed`` when the
    pinned version was revoked, cannot be verified, or no longer matches running code. Never falls back to another
    version.
    """

    version = manifest.cas_procedure_version
    spec_pin = manifest.hashes.get(CAS_SPEC_PIN)
    impl_pin = manifest.hashes.get(CAS_IMPL_PIN)
    if (
        version is None
        or spec_pin is None
        or impl_pin is None
        or isinstance(version, bool)
        or not isinstance(version, int)
        or version < 1
    ):
        raise DecideRefused("cas_procedure_version_missing")
    try:
        log = _cas_class.load_procedure_log()
    except (ValueError, OSError) as exc:
        raise DecideRefused("cas_procedure_version_changed") from exc
    entry = _cas_class.approved_entry(log, version)
    if entry is None:
        raise DecideRefused("cas_procedure_version_changed")
    if entry.spec_sha256 != spec_pin or entry.impl_sha256 != impl_pin:
        raise DecideRefused("cas_procedure_version_changed")
    running_spec, running_impl = _cas_snapshots.running_identity()
    if spec_pin != running_spec or impl_pin != running_impl:
        raise DecideRefused("cas_procedure_version_changed")
    return entry


def open_run(
    root: Any,
    *,
    run_id: str,
    inputs: SignalInputs,
    orders: OrdersClient,
    build: VmBuild,
    mint_limits_sha256: str,
    cas_procedure_version: int,
    run_class: str = "plumbing",
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    forbidden: Sequence[str] = (),
) -> EvidenceStore:
    """Create the run: the ten pins plus CAS procedure pins in the manifest, ``holdout_dated_inputs=True`` and anchors.

    Fails closed unless both index lists were fetched on or before the window start (the S-1 cutoff is the IST fetch
    date), because the universe at S-1 is built from them, and unless ``cas_procedure_version`` is approved, unrevoked
    and matches the running CAS procedure identity.
    """

    for name in ("nifty500", "smallcap250"):
        if latest_index_list(inputs.store, name, fetched_by=inputs.window_start) is None:  # type: ignore[arg-type]
            raise OpenRunRefused("index_list_snapshot_not_seeded")
    identity = checked_build(build)  # before anything is created: a digest that does not recompute writes nothing
    cas_entry = require_open_run_cas_procedure(cas_procedure_version)
    hashes = {
        **inputs.current_hashes(),
        CAS_SPEC_PIN: cas_entry.spec_sha256,
        CAS_IMPL_PIN: cas_entry.impl_sha256,
    }
    audit = orders.audit_all()
    base_seq, base_sha = (audit[-1].seq, audit[-1].entry_sha256) if audit else (0, GENESIS)
    store = EvidenceStore.create(
        root, run_id=run_id, run_class=run_class, session_id=session_id_for(inputs.run_start_session), hashes=hashes,
        holdout_dated_inputs=True, cas_procedure_version=cas_entry.procedure_version, clock=clock, forbidden=forbidden,
    )
    store.append(
        "run_start",
        {
            "run_start_session": inputs.run_start_session.isoformat(), "audit_base_seq": base_seq,
            "audit_base_sha256": base_sha, "window_start": inputs.window_start.isoformat(),
        },
    )
    write_vm_build(store, identity, mint_limits_sha256)
    return store


def write_vm_build(evidence: EvidenceStore, build: VmBuild, mint_limits_sha256: str) -> Mapping[str, Any]:
    """Pin the deployed VM build and the nine-key limits hash it mints with, right after ``run_start``.

    The digest is recomputed here from the commit and the file map, never taken from the caller, so the record the
    replay recomputes can only disagree if the evidence file was altered. A build whose sent digest does not recompute
    is refused (``vm_build_digest_mismatch``) with nothing appended.
    """

    identity = checked_build(build)
    return evidence.append(
        "vm_build",
        {
            "commit": identity.commit, "orders_sha256": dict(sorted(identity.orders_sha256.items())),
            "digest": identity.digest,
            "mint_limits_sha256": mint_limits_sha256,
        },
    )


def assemble(
    *,
    evidence: EvidenceStore,
    ledger: ExecutionLedger,
    india_guard: IndiaAdmissionGuard,
    latch: LatchStore,
    instruments: Sequence[Instrument],
    orders: OrdersClient,
    identity: VmIdentity,
    base_inputs: SignalInputs,
    pins: PinsPort,
    ports: RunnerPorts,
    health: HealthPort,
    build: VmBuild,
    mint_limits_sha256: str,
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    mint_timeout: timedelta = timedelta(seconds=10),
    adapter: Optional[ShadowAdmissionAdapter] = None,
    witness_log_path: Optional[Any] = None,
) -> ShadowRunner:
    """Wire the runner over an opened run. The audit base and the cadence anchor come from the evidence, not the caller."""

    start = next((r for r in evidence.records() if r.get("kind") == "run_start"), None)
    if start is None:
        raise DecideRefused("run_not_opened")
    base_seq, base_sha = int(start["audit_base_seq"]), str(start["audit_base_sha256"])
    if base_inputs.run_start_session.isoformat() != start["run_start_session"]:
        raise DecideRefused("run_start_session_moved")  # a restart cannot shift the cadence
    reader = VmAuditReader(orders, evidence, base_seq=base_seq, base_sha256=base_sha)
    mint = VmMint(orders, evidence, reader, base_seq=base_seq)
    adapter = adapter or ShadowAdmissionAdapter(ledger, india_guard, clock=clock)
    preparation = RunnerPreparation(
        run_id=evidence.manifest.run_id, adapter=adapter, evidence=evidence, mint=mint, audit=reader,
        audit_base_seq=base_seq, mint_timeout=mint_timeout, clock=clock, labels=reader.labels,
        decisions=reader.decisions,
    )
    portfolio = ShadowPortfolio(ledger, latch, evidence, instruments)
    return ShadowRunner(
        evidence=evidence, adapter=adapter, portfolio=portfolio, preparation=preparation, mint=mint, reader=reader,
        identity=identity, base_inputs=base_inputs, pins=pins, ports=ports, health=health, instruments=instruments,
        clock=clock, build=build, mint_limits_sha256=mint_limits_sha256, witness_log_path=witness_log_path,
    )


__all__ = [
    "CloseReport",
    "DecideRefused",
    "DecideReport",
    "FillOutcome",
    "FillPort",
    "FillQuery",
    "LiveTablePins",
    "NoPostSubmissionEvidence",
    "OpenRunRefused",
    "RelayPause",
    "RunnerAbort",
    "RunnerPorts",
    "RunnerPreparation",
    "ShadowRunner",
    "SIMULATOR_DRAWDOWN_BASIS",
    "VmAuditReader",
    "VmBuildRefused",
    "VmIdentity",
    "VmMint",
    "assemble",
    "checked_build",
    "exit_obligation_id",
    "open_run",
    "require_manifest_cas_procedure",
    "require_open_run_cas_procedure",
    "session_date_of",
    "session_id_for",
    "verify_vm_chain",
    "write_vm_build",
]
