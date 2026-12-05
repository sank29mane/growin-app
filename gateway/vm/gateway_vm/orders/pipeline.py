"""mint and authorize over injected ports (O2, O5).

The pipeline owns only the order of operations. Everything it consults arrives
through a port: the kill switch, risk and account reads, and the rule
evaluator sit behind one Guard; consumed intent ids behind an IntentLedger;
time behind a clock. Each Guard.check performs fresh reads (P-04): it is
called once at mint and again at authorize, and nothing is cached between.

In Phase 63 the forward step is a constant refusal. The pipeline never calls
it and never builds a broker request: a verified intent is audited and the
answer is VERIFIED_NOT_FORWARDED. RefusalForward exists so a test can prove the
call count stays zero on every path.
"""

from __future__ import annotations

import base64
import math
import re
import threading
import time
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable, Mapping, Protocol, Sequence

from . import (
    CHALLENGE_TTL_SECONDS,
    CONTRACT,
    MAX_OUTSTANDING_CHALLENGES,
    OrderRefusal,
    intent_invalid,
    refusal,
)
from .audit import AuditBroken, AuditLog
from .challenge import Challenge, ChallengeStore, SecretIds, intent_sha256
from .intent import Intent, parse_intent
from .kill import KillState
from .limits import (
    AccountSnapshot,
    Limits,
    Quote,
    TickTable,
    evaluate,
    session_open,
    to_ist,
)
from ..session import RelayFailure
from .risk import (
    apply_trades,
    assert_marks_agree,
    detect_mismatch,
    evaluate_session,
    net_quantities,
)
from .sessions import expected_sessions, load_holidays, load_special_sessions
from .store import StateStore
from .verify import PinnedKey

Clock = Callable[[], datetime]
Monotonic = Callable[[], float]

_CHALLENGE_ID = re.compile(r"[A-Za-z0-9-]{1,64}")


@dataclass(frozen=True)
class _Sample:
    """One reading of both clocks. ``mono`` is None if the monotonic clock
    returned something unusable, which the pipeline treats as an inconsistent
    clock."""

    wall: datetime
    epoch: int
    mono: float | None


@dataclass(frozen=True)
class GuardResult:
    """Outcome of one fresh check. Empty codes means the intent may proceed."""

    codes: tuple[str, ...] = ()
    kill: str | None = "enabled"
    latches: tuple[str, ...] = ()


class Guard(Protocol):
    def check(self, intent: Intent, now: datetime) -> GuardResult: ...

    def set_mac_halt(self) -> tuple[str, ...]: ...


class IntentLedger(Protocol):
    def is_consumed(self, intent_id: str) -> bool: ...

    def consume(self, intent_id: str) -> None: ...


class RefusalForward:
    """The only forward implementation in 63: a constant refusal that counts calls.

    The pipeline does not call it. A test asserts ``calls == 0`` after every
    path, so any future code that starts forwarding trips them.
    """

    def __init__(self) -> None:
        self.calls = 0

    def refuse(self, intent_id: str) -> str:
        self.calls += 1
        return "VERIFIED_NOT_FORWARDED"


@dataclass(frozen=True)
class MintResult:
    challenge_id: str
    signed_bytes: bytes
    expires_at: int

    @property
    def signed_bytes_b64(self) -> str:
        return base64.b64encode(self.signed_bytes).decode("ascii")

    @property
    def expires_at_utc(self) -> str:
        return datetime.fromtimestamp(self.expires_at, timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )

    def body(self) -> dict[str, Any]:
        return {
            "contract": CONTRACT,
            "challenge_id": self.challenge_id,
            "signed_bytes_b64": self.signed_bytes_b64,
            "expires_at_utc": self.expires_at_utc,
        }


@dataclass(frozen=True)
class AuthorizeResult:
    decision: str
    intent_id: str
    audit_seq: int
    audit_sha256: str

    def body(self) -> dict[str, Any]:
        return {
            "contract": CONTRACT,
            "decision": self.decision,
            "intent_id": self.intent_id,
            "audit_seq": self.audit_seq,
            "audit_sha256": self.audit_sha256,
        }


class OrderPipeline:
    def __init__(
        self,
        *,
        key: PinnedKey,
        limits_sha256: str,
        intents: IntentLedger,
        guard: Guard,
        audit: AuditLog,
        clock: Clock,
        forward: RefusalForward,
        monotonic: Monotonic = time.monotonic,
        ids: SecretIds | None = None,
        lock: AbstractContextManager[Any] | None = None,
        recheck: Callable[[], None] | None = None,
        holidays: frozenset[date] | None = None,
        special_sessions: frozenset[date] | None = None,
    ) -> None:
        if type(forward) is not RefusalForward:
            raise TypeError("63 forwards nothing: only RefusalForward is accepted")
        self._key = key
        self._limits_sha256 = limits_sha256
        self._intents = intents
        self._guard = guard
        self._audit = audit
        self._clock = clock
        self._monotonic = monotonic
        self._forward = forward
        self._ids = ids or SecretIds()
        self._challenges = ChallengeStore()
        self._lock: AbstractContextManager[Any] = lock or threading.RLock()
        # Called after the guard's reads and before a success is recorded. It must
        # raise if the authority behind those reads (the Breeze session) is gone.
        self._recheck = recheck
        # None re-reads the packaged table on each deadline check. An override is
        # the same calendar build_order_service gave the account snapshot.
        if holidays is None and special_sessions is None:
            self._session_holidays: frozenset[date] | None = None
            self._session_special_sessions: frozenset[date] | None = None
        else:
            self._session_holidays = load_holidays() if holidays is None else frozenset(holidays)
            self._session_special_sessions = (
                load_special_sessions() if special_sessions is None else frozenset(special_sessions)
            )

    @property
    def key_id(self) -> str:
        """The key id this pipeline checks at mint (D-36). The same PinnedKey, read-only."""
        return self._key.key_id

    # -- helpers -----------------------------------------------------------

    def _sample(self) -> _Sample:
        now = self._clock()
        if now.tzinfo is None:
            raise ValueError("pipeline clock must be timezone-aware")
        mono: float | None = self._monotonic()
        if (
            isinstance(mono, bool)
            or not isinstance(mono, (int, float))
            or not math.isfinite(mono)
        ):
            mono = None
        return _Sample(now, int(now.timestamp()), mono)

    @staticmethod
    def _inconsistent(
        prev: _Sample | None, cur: _Sample, challenge: Challenge | None = None
    ) -> bool:
        """True when the two clocks cannot be trusted for this request.

        The wall clock may be corrected backward while the guard reads run, and
        a backward step can make a dead challenge look alive. Any wall or
        monotonic sample earlier than the one before it, a wall sample earlier
        than the challenge's issued_at, a monotonic sample earlier than the
        mint reference, an unusable monotonic reading, or a challenge with no
        monotonic reference at all (a restart lost it) is refused.
        """
        if cur.mono is None:
            return True
        if prev is not None:
            if prev.mono is None or cur.wall < prev.wall or cur.mono < prev.mono:
                return True
        if challenge is not None:
            if challenge.minted_mono is None:
                return True
            if cur.epoch < challenge.issued_at or cur.mono < challenge.minted_mono:
                return True
        return False

    def _late_codes(
        self,
        cur: _Sample,
        challenge: Challenge | None = None,
        *,
        session: bool = True,
    ) -> list[str]:
        """Codes for a deadline that passed while the reads were in flight.

        ``cur`` must be sampled AFTER the blocking reads and the audit write: a
        check that began at 15:09:59 and finished at 15:10:01 is a 15:10:01
        check (D-11), and a challenge is only good while the VM says so. The
        60 s lifetime is enforced on BOTH clocks: the wall clock (the signed
        expires_at) and a monotonic deadline that a wall-clock step cannot move.
        """
        codes: list[str] = []
        if session and not session_open(
            to_ist(cur.wall),
            holidays=self._session_holidays,
            special_sessions=self._session_special_sessions,
        ):
            codes.append("session_closed")
        if challenge is not None and cur.mono is not None:
            wall_dead = cur.epoch >= challenge.expires_at
            mono_dead = (
                challenge.minted_mono is not None
                and cur.mono - challenge.minted_mono >= CHALLENGE_TTL_SECONDS
            )
            if wall_dead or mono_dead:
                codes.append("challenge_expired")
        return codes

    def _time_codes(
        self, prev: _Sample | None, cur: _Sample, challenge: Challenge | None = None
    ) -> list[str]:
        """clock_inconsistent if the clocks disagree, else any deadline code."""
        if self._inconsistent(prev, cur, challenge):
            return ["clock_inconsistent"]
        return self._late_codes(cur, challenge)

    def _entry(
        self,
        route: str,
        intent: Intent | None,
        decision: str,
        codes: Sequence[str],
        result: GuardResult | None,
    ) -> dict[str, Any]:
        fields: dict[str, Any] = {
            "route": route,
            "decision": decision,
            "codes": list(codes),
            "limits_sha256": self._limits_sha256,
            "key_id": self._key.key_id,
            "kill": result.kill if result else None,
            "latches": list(result.latches) if result else [],
        }
        if intent is not None:
            fields.update(
                intent_id=intent.intent_id,
                proposal_id=intent.proposal_id,
                intent_sha256=intent_sha256(intent),
                side=intent.side,
                stock_code=intent.stock_code,
                isin=intent.isin,
                quantity=intent.quantity,
                limit_price=intent.limit_price,
                reason=intent.reason,
                batch_id=intent.batch_id,
            )
        return fields

    def _recheck_authority(self) -> None:
        if self._recheck is not None:
            self._recheck()

    def _audit_relay_failure(
        self,
        route: str,
        intent: Intent | None,
        result: GuardResult | None,
        failure: RelayFailure,
    ) -> None:
        """Record REFUSED with the RelayFailure's own code. The caller re-raises it.

        require_active drops the session lock before it returns, and authorize
        consumes the intent before the check finishes. A session that dies in
        either gap must leave an audit line. The client still gets the
        RelayFailure (503 NO_SESSION, 429 BUDGET_EXHAUSTED, 503 EGRESS_MISMATCH),
        not an order refusal, and the audit line carries that same code in
        lower case: a budget refusal or an egress mismatch is never recorded as
        no_session. The code comes from the fixed ERRORS table, so the line
        holds no reason text and no upstream value.
        """
        self._append(self._entry(route, intent, "REFUSED", [failure.code.lower()], result))

    def _require_audit(self) -> None:
        """Refuse before any side effect if the audit log does not verify.

        With an anchored log this is where a deleted log, a log shorter than its
        anchor, or a rewritten history stops a mint or authorize (T-63-07).
        """
        try:
            self._audit.verify()
        except AuditBroken:
            raise refusal("audit_broken") from None

    def _append(self, fields: dict[str, Any]) -> dict[str, Any]:
        try:
            return self._audit.append(fields)
        except AuditBroken:
            raise refusal("audit_broken") from None

    def _refuse(
        self,
        route: str,
        intent: Intent | None,
        codes: Sequence[str],
        result: GuardResult | None = None,
    ) -> OrderRefusal:
        """Audit a REFUSED entry (all codes) and return the primary refusal.

        If the audit cannot be written the answer is audit_broken instead: an
        order that cannot be recorded is never answered with its own reason.
        """
        self._append(self._entry(route, intent, "REFUSED", codes, result))
        return refusal(codes[0])

    # -- routes ------------------------------------------------------------

    def mint(self, raw_body: bytes | str) -> MintResult:
        intent = parse_intent(raw_body)
        with self._lock:
            self._require_audit()
            s0 = self._sample()
            if self._inconsistent(None, s0):
                raise self._refuse("intents", intent, ["clock_inconsistent"])
            now, epoch = s0.wall, s0.epoch
            if intent.limits_sha256 != self._limits_sha256:
                raise self._refuse("intents", intent, ["limits_hash_mismatch"])
            if intent.key_id != self._key.key_id:
                raise self._refuse("intents", intent, ["key_mismatch"])
            if self._intents.is_consumed(intent.intent_id):
                raise self._refuse("intents", intent, ["intent_consumed"])
            if self._challenges.has_live_for_intent(intent.intent_id, epoch):
                raise self._refuse("intents", intent, ["challenge_outstanding"])
            if self._challenges.live_count(epoch) >= MAX_OUTSTANDING_CHALLENGES:
                raise self._refuse("intents", intent, ["challenge_capacity"])
            result = self._guard.check(intent, now)
            if result.codes:
                raise self._refuse("intents", intent, result.codes, result)
            # The guard's reads are done and may have been slow. Sample both
            # clocks again: the cutoff is judged, and the challenge is issued
            # (wall and monotonic), at the time the reads finished, not the time
            # the request arrived. A wall clock that moved backward is refused.
            self._recheck_authority()
            s1 = self._sample()
            late = self._time_codes(s0, s1)
            if late:
                raise self._refuse("intents", intent, late, result)
            challenge = self._challenges.mint(
                intent,
                now_epoch=s1.epoch,
                key_id=self._key.key_id,
                limits_sha256=self._limits_sha256,
                ids=self._ids,
                mono=s1.mono,
            )
            try:
                self._append(self._entry("intents", intent, "CHALLENGED", [], result))
            except OrderRefusal:
                self._challenges.take(challenge.challenge_id)
                raise
            # require_active dropped the session lock when the pre-write recheck
            # returned, and the fsync is a second gap. A revoke in either must not
            # hand out the challenge. The CHALLENGED line may already be durable;
            # the refusal is the last word.
            try:
                self._recheck_authority()
            except RelayFailure as failure:
                self._challenges.take(challenge.challenge_id)
                self._audit_relay_failure("intents", intent, result, failure)
                raise
            # Last look, immediately before success is returned: the audit
            # write is also blocking. A challenge that is already dead, past the
            # cutoff, or issued under a clock that stepped backward is never
            # handed out.
            s2 = self._sample()
            late = self._time_codes(s1, s2, challenge)
            if late:
                self._challenges.take(challenge.challenge_id)
                raise self._refuse("intents", intent, late, result)
            return MintResult(
                challenge_id=challenge.challenge_id,
                signed_bytes=challenge.signed_bytes,
                expires_at=challenge.expires_at,
            )

    def authorize(self, challenge_id: str, signature_der: bytes) -> AuthorizeResult:
        if not isinstance(challenge_id, str) or _CHALLENGE_ID.fullmatch(challenge_id) is None:
            raise intent_invalid("bad_challenge_id")
        if not isinstance(signature_der, (bytes, bytearray)):
            raise intent_invalid("bad_signature_type")
        with self._lock:
            self._require_audit()
            s0 = self._sample()
            # O5: known, then clock, then consume (single use), then verify.
            challenge = self._challenges.take(challenge_id)
            intent = challenge.intent
            if self._inconsistent(None, s0, challenge):
                raise self._refuse("authorize", intent, ["clock_inconsistent"])
            expired = self._late_codes(s0, challenge, session=False)
            if expired:
                raise self._refuse("authorize", intent, expired)
            if not self._key.verify_der(bytes(signature_der), challenge.signed_bytes):
                raise self._refuse("authorize", intent, ["signature_invalid"])
            if self._intents.is_consumed(intent.intent_id):
                raise self._refuse("authorize", intent, ["intent_consumed"])
            self._intents.consume(intent.intent_id)
            try:
                result = self._guard.check(intent, s0.wall)
            except RelayFailure as failure:
                # The intent id is already consumed. A RelayFailure inside the
                # check (a dead session, an exhausted budget, an egress
                # mismatch) must not leave that with no audit line, and the
                # line names the failure that happened.
                self._audit_relay_failure("authorize", intent, None, failure)
                raise
            if result.codes:
                raise self._refuse("authorize", intent, result.codes, result)
            # Reads are done: sample again and recheck both deadlines (and that
            # the clocks stayed consistent) before a success is recorded. A
            # check that started at 15:09:59, or inside the challenge's last
            # second, and finished after the deadline is refused.
            try:
                self._recheck_authority()
            except RelayFailure as failure:
                self._audit_relay_failure("authorize", intent, result, failure)
                raise
            s1 = self._sample()
            late = self._time_codes(s0, s1, challenge)
            if late:
                raise self._refuse("authorize", intent, late, result)
            entry = self._append(
                self._entry("authorize", intent, "VERIFIED_NOT_FORWARDED", [], result)
            )
            # require_active has already dropped the session lock. Recheck after
            # the fsync: a revoke in that gap is an audited refusal, never a
            # 200. The success line above forwards nothing (63). The refusal is
            # the last word on the intent.
            try:
                self._recheck_authority()
            except RelayFailure as failure:
                self._audit_relay_failure("authorize", intent, result, failure)
                raise
            # The audit write is blocking too. Sample once more, immediately
            # before success is returned: a write that finished after 15:10 or
            # after the challenge died is answered with an audited refusal, never
            # success. (63 forwards nothing, so the success entry above sends
            # nothing; the refusal that follows is the last word on the intent.)
            s2 = self._sample()
            late = self._time_codes(s1, s2, challenge)
            if late:
                raise self._refuse("authorize", intent, late, result)
            return AuthorizeResult(
                decision="VERIFIED_NOT_FORWARDED",
                intent_id=intent.intent_id,
                audit_seq=entry["seq"],
                audit_sha256=entry["entry_sha256"],
            )

    def halt(self) -> dict[str, Any]:
        """Mac-initiated halt: sets mac_halt, never clears anything (P-11)."""
        with self._lock:
            latches = self._guard.set_mac_halt()
            result = GuardResult(codes=(), kill=None, latches=tuple(latches))
            self._append(self._entry("halt", None, "HALTED", ["mac_halt"], result))
            return {"contract": CONTRACT, "mac_halt": True}


# --------------------------------------------------------------- the real guard


class KillPort(Protocol):
    def read(self) -> KillState: ...


class AccountPort(Protocol):
    """Fresh holdings, open orders and trade list. Raise on any read failure."""

    def snapshot(self) -> AccountSnapshot: ...


class MarketPort(Protocol):
    """Fresh quote for a stock code, bound to its security master row (P-21)."""

    def quote(self, stock_code: str) -> Quote: ...


@dataclass(frozen=True)
class DatedTickReference:
    """A band reference price and the calendar month it was taken in.

    ``month`` is any date inside that month (the last trading day is the natural
    choice). The guard, not the port, decides whether the month is the right one.
    """

    price: Decimal
    month: date


def previous_month(session: date) -> tuple[int, int]:
    """(year, month) of the calendar month before ``session``; January rolls to the prior December."""
    return (session.year - 1, 12) if session.month == 1 else (session.year, session.month - 1)


class TickReferencePort(Protocol):
    """The dated band reference price for the tick table (D-09).

    NSE picks a stock's tick from its closing price on the last trading day of the
    PREVIOUS calendar month, not from yesterday's close. Return a
    ``DatedTickReference`` carrying that price and the month it was taken in, for the
    ISIN and session date. Raise when it is not known. The guard checks the month
    itself: a stale or wrong month, an undated value, a bare Decimal or anything
    malformed answers ``tick_reference_unavailable`` and refuses. Bound to real data
    in 63-05.
    """

    def band_reference(self, isin: str, session_date: date) -> DatedTickReference: ...


class MarksPort(Protocol):
    """Closes and reference prices for the Option B session evaluation (P-08, A2). Bound in 63-05.

    ``closes`` returns the raw (unadjusted) daily close by session date for one ISIN
    between two dates inclusive, and raises if the answer could be incomplete.
    ``reference`` returns that ISIN's quote previous_close and one tick, for the A2
    check that the latest bar close and the quote agree within a tick.
    """

    def closes(self, isin: str, first: date, last: date) -> Mapping[date, Decimal]: ...

    def reference(self, isin: str) -> tuple[Decimal, Decimal]: ...


class RuleGuard:
    """Guard over the real modules: kill reader, durable state, account and
    market ports, and the pure evaluator.

    Every check reads the kill switch, the state file, the account and the quote
    again; nothing is cached between mint and authorize. A killed switch short
    circuits before any account or market read, so a blocked relay makes no
    broker-side reads. The account read first feeds new fills into the VM ledger
    (which is what clears a stop latch), then looks for an unexplained holding
    (D-04) and latches account_mismatch, persistently, if it finds one.
    """

    def __init__(
        self,
        *,
        limits: Limits,
        kill: KillPort,
        store: StateStore,
        account: AccountPort,
        market: MarketPort,
        tick_reference: TickReferencePort,
        audit: AuditLog,
        tick_table: TickTable | None = None,
        marks: MarksPort | None = None,
        holidays: frozenset[date] | None = None,
        special_sessions: frozenset[date] | None = None,
    ) -> None:
        if getattr(audit, "anchor", None) is not store:
            # An unanchored log cannot see its own deletion or truncation.
            raise TypeError("the audit log must be anchored in the same state store")
        self._limits = limits
        self._kill = kill
        self._store = store
        self._account = account
        self._market = market
        self._tick_reference = tick_reference
        self._audit = audit
        self._tick_table = tick_table
        self._marks = marks
        self._holidays = load_holidays() if holidays is None else frozenset(holidays)
        self._special_sessions = (
            load_special_sessions() if special_sessions is None else frozenset(special_sessions)
        )
        # None re-reads the packaged table inside session_open. An override is the
        # calendar the account snapshot was built from, so the two cannot disagree.
        if holidays is None and special_sessions is None:
            self._session_holidays: frozenset[date] | None = None
            self._session_special_sessions: frozenset[date] | None = None
        else:
            self._session_holidays = self._holidays
            self._session_special_sessions = self._special_sessions

    def _state(self):
        return self._store.load_or_init(
            self._limits, audit_has_entries=self._audit.has_entries()
        )

    def check(self, intent: Intent, now: datetime) -> GuardResult:
        with self._store.lock():
            kill = self._kill.read()
            state = self._state()
            if not kill.enabled:
                return GuardResult(
                    codes=("kill_switch",), kill=kill.label, latches=state.latch_names()
                )
            try:
                snapshot = self._account.snapshot()
            except RelayFailure:
                raise  # the session is gone: not an account problem, not a pass
            except Exception:
                raise refusal("account_read_failed") from None
            if self._marks is None:
                changed = apply_trades(state, snapshot.trades)
            else:
                changed, evaluated = self._replay_sessions(state, snapshot, now)
                if not evaluated:
                    # No mark could be trusted: nothing past the last good session is
                    # applied or judged, and every order is refused. Progress up to the
                    # last good session stays saved.
                    if changed:
                        self._store.save(state)
                    return GuardResult(
                        codes=("quote_unavailable",), kill=kill.label, latches=state.latch_names()
                    )
            if not state.account_mismatch and detect_mismatch(state, snapshot.holdings):
                state.account_mismatch = True
                changed = True
            if changed:
                self._store.save(state)
            try:
                quote: Quote | None = self._market.quote(intent.stock_code)
            except RelayFailure:
                raise
            except Exception:
                quote = None
            reference = self._band_reference(quote)
            codes = evaluate(
                self._limits,
                state.flags(),
                snapshot,
                quote,
                to_ist(now),
                intent,
                kill_enabled=kill.enabled,
                tick_reference=reference,
                tick_table=self._tick_table,
                holidays=self._session_holidays,
                special_sessions=self._session_special_sessions,
            )
            return GuardResult(codes=codes, kill=kill.label, latches=state.latch_names())

    def _replay_sessions(self, state, snapshot: AccountSnapshot, now: datetime) -> tuple[bool, bool]:
        """Apply the trade list and every session close since the last evaluated one, in order.

        evaluate_session reads the CURRENT net quantities, so each missed session is
        judged after the trades dated on or before it and before any later trade. Only
        sessions strictly before today (IST) are evaluated: today's close is unknown.
        Returns (state changed, marks trusted). Any failure to read, align or agree on a
        mark (a held ISIN with no bar, a capped response, a bar that disagrees with the
        quote's previous close by more than a tick) is (changed so far, False).
        """
        marks = self._marks
        assert marks is not None
        today = to_ist(now).date()
        yesterday = today - timedelta(days=1)
        changed = False

        def trade_day(trade) -> date | None:
            return None if trade.executed_at is None else to_ist(trade.executed_at).date()

        try:
            if state.last_evaluated_session is not None:
                first: date | None = date.fromisoformat(state.last_evaluated_session) + timedelta(days=1)
            else:
                days = [d for d in (trade_day(t) for t in snapshot.trades) if d is not None]
                first = min(days) if days else None
            isins = sorted(
                {f.isin for f in state.fills.values()}
                | {t.isin for t in snapshot.trades}
                | {h.isin for h in snapshot.holdings}
            )
            calendar: list[date] = []
            closes: dict[str, Mapping[date, Decimal]] = {}
            if first is not None and first <= yesterday and isins:
                closes = {isin: marks.closes(isin, first, yesterday) for isin in isins}
                # The required sessions do not come from what the bars happened to
                # return: an empty or truncated history must not look complete. A held
                # ISIN with no close for a required session raises MarkMissing below.
                calendar = expected_sessions(first, yesterday, self._holidays, self._special_sessions)
            for session in calendar:
                due = [t for t in snapshot.trades if (day := trade_day(t)) is not None and day <= session]
                changed = apply_trades(state, due) or changed
                if session == calendar[-1]:
                    # A2, before the newest close is accepted: it must agree with the
                    # quote's previous close within a tick, or it is never evaluated.
                    held = sorted(i for i, q in net_quantities(state).items() if q > 0)
                    previous: dict[str, Decimal] = {}
                    ticks: dict[str, Decimal] = {}
                    for isin in held:
                        previous[isin], ticks[isin] = marks.reference(isin)
                    assert_marks_agree({i: closes[i][session] for i in held}, previous, ticks)
                evaluate_session(
                    state,
                    self._limits,
                    session,
                    {isin: series[session] for isin, series in closes.items() if session in series},
                )
                changed = True
            changed = apply_trades(state, snapshot.trades) or changed
            return changed, True
        except RelayFailure:
            raise
        except Exception:  # MarkMissing, MarkMismatch, a failed read, a missing bar: all refuse
            return changed, False

    def _band_reference(self, quote: Quote | None) -> Decimal | None:
        """Fresh band reference for this quote, or None (fail closed) on any problem."""
        if quote is None:
            return None
        try:
            value = self._tick_reference.band_reference(quote.isin, quote.session_date)
        except RelayFailure:
            raise
        except Exception:
            return None
        if not isinstance(value, DatedTickReference):
            return None  # a bare Decimal says nothing about which month it is from
        price, month = value.price, value.month
        if not isinstance(price, Decimal) or not price.is_finite() or not price > 0:
            return None
        if not isinstance(month, date) or isinstance(month, datetime):
            return None
        if (month.year, month.month) != previous_month(quote.session_date):
            return None  # stale or wrong month: never used
        return price

    def set_mac_halt(self) -> tuple[str, ...]:
        with self._store.lock():
            state = self._state()
            state.mac_halt = True
            self._store.save(state)
            return state.latch_names()
