"""D-30 inconclusive monitor, charge comparison, and the zero-mutation reading (64-04 Task 1).

The monitor counts INCONCLUSIVE per code over the attempts of the latest five plumbing sessions.
A code stops only when its own rate is strictly above 30 percent. Two codes at 20 percent do not
pool into a stop. Decide-only sessions are listed and left out of the rate.

Charge comparison takes a fake preview the caller supplies. It never opens a relay. A booked charge
of zero with no recorded components stays unverified.

The mutation classifier reads entries it is given. It does not call a VM, a relay, or a broker.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Mapping, Sequence

from costs.charges import ContractNoteEstimate
from costs.contract_note import PREVIEW_ORDER_LINE_MAP, compare_preview

from .evidence import EvidenceStore

# Strictly above this percent of attempts. 30 on the nose does not stop.
_STOP_PERCENT = Decimal(30)
_WINDOW = 5
SESSION_SCOPE_UNKNOWN = "session_scope_unknown"
_PLUMBING_KINDS = frozenset({"attempt", "fill_result"})
_CAUSES = ("snapshot", "procedure", "identity")
# Stems, so widening, raising, and increases match the same verbs as widen and raise.
_BAND_STEMS = (
    "chang", "widen", "narrow", "adjust", "rais", "lower",
    "increas", "decreas", "expand", "reduc",
)
_RESOLUTION_WORDS = frozenset({"resolved", "resolution"})
_RESOLUTION_NEGATIVES = frozenset({"not", "no", "un", "never", "without"})
_RESOLUTION_LOOKBACK = 4
CHARGE_TOLERANCE = Decimal("0.01")
CHARGE_BREACH_EVENT = "charge_component_breach"
COST_SCHEDULE_DEFECT = "cost_schedule_defect"
CHARGE_COMPONENTS = tuple(PREVIEW_ORDER_LINE_MAP)
NOT_VERIFIABLE = ("ipft", "dp", "actual_broker_charges")
NOT_VERIFIABLE_NOTE = "IPFT, DP, and actual broker charges are not verifiable from a shadow preview"
AUTHORIZE_ABORT_TEXT = "authorize path reached; the audit does not prove a broker mutation"
DECISION_NOT_FORWARDED = "VERIFIED_NOT_FORWARDED"


class ReviewRefused(Exception):
    """The operator line does not clear this code. Nothing was written."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ReconciliationError(Exception):
    """Close cannot price cash from the object it was given."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class CodeCount:
    code: str
    inconclusive: int
    attempts: int
    rate: Decimal
    stops: bool
    sub_reasons: tuple[tuple[str, int], ...]
    details: tuple[str, ...]


@dataclass(frozen=True)
class MonitorSummary:
    window_sessions: tuple[str, ...]
    listed_decide_only: tuple[str, ...]
    codes: tuple[CodeCount, ...]
    stop_lines: tuple[str, ...]


@dataclass(frozen=True)
class ChargeVerdict:
    status: str
    pauses_entries: bool
    cost_schedule_defect: bool
    unverified: tuple[str, ...]
    not_verifiable: tuple[str, ...] = NOT_VERIFIABLE

    @property
    def note(self) -> str:
        return NOT_VERIFIABLE_NOTE


@dataclass(frozen=True)
class AuditFact:
    route: str
    decision: str
    codes: tuple[str, ...] = ()


@dataclass(frozen=True)
class MutationVerdict:
    qualifying: bool
    gap: str | None
    abort_text: str | None


def summary(records: Sequence[Mapping[str, Any]]) -> MonitorSummary:
    """Count the window and print a stop line for every code that is over the bar."""

    plumbing, decide_only = _sessions(records)
    window = plumbing[-_WINDOW:]
    window_ids = frozenset(window)
    attempts = [
        r for r in records
        if r.get("kind") == "attempt" and str(r.get("session_id")) in window_ids
    ]
    fills = {
        str(r.get("attempt_id")): r
        for r in records
        if r.get("kind") == "fill_result" and r.get("attempt_id") and str(r.get("session_id")) in window_ids
    }
    fallback = {}
    for record in records:
        if record.get("kind") == "attempt_inconclusive" and str(record.get("session_id")) in window_ids:
            fallback.setdefault(str(record.get("intent_id")), str(record.get("code") or ""))
    counts: dict[str, int] = {}
    sub_counts: dict[str, int] = {}
    details: list[str] = []
    for attempt in attempts:
        if attempt.get("outcome") != "INCONCLUSIVE":
            continue
        fill = fills.get(str(attempt.get("attempt_id")))
        code = str(attempt.get("reason") or (fill or {}).get("reason") or fallback.get(str(attempt.get("intent_id"))) or "unspecified")
        counts[code] = counts.get(code, 0) + 1
        if code != SESSION_SCOPE_UNKNOWN or fill is None:
            continue
        sub = str(fill.get("cas_sub_reason") or "unspecified")
        sub_counts[sub] = sub_counts.get(sub, 0) + 1
        detail = fill.get("cas_detail")
        if isinstance(detail, str) and detail and detail not in details:
            details.append(detail)
    total = len(attempts)
    rows: list[CodeCount] = []
    for code in sorted(counts):
        hits = counts[code]
        rate = _rate(hits, total)
        rows.append(CodeCount(
            code=code,
            inconclusive=hits,
            attempts=total,
            rate=rate,
            stops=_stops(hits, total),
            sub_reasons=tuple(sorted(sub_counts.items())) if code == SESSION_SCOPE_UNKNOWN else (),
            details=tuple(details) if code == SESSION_SCOPE_UNKNOWN else (),
        ))
    lines = tuple(_stop_line(row) for row in rows if row.stops)
    for line in lines:
        print(line)
    return MonitorSummary(tuple(window), tuple(decide_only), tuple(rows), lines)


def apply_monitor(store: EvidenceStore) -> MonitorSummary:
    """Write one open review-required record per stopping code. A second call does not duplicate it."""

    report = summary(store.records())
    records = store.records()
    open_codes = {str(r["code"]) for r in records if r.get("kind") == "review_required" and not _cleared(records, r)}
    for row in report.codes:
        if not row.stops or row.code in open_codes:
            continue
        body: dict[str, Any] = {
            "code": row.code,
            "rate": format(row.rate, "f"),
            "attempts": row.attempts,
            "inconclusive": row.inconclusive,
            "line": _stop_line(row),
        }
        if row.sub_reasons:
            body["sub_reasons"] = " ".join(f"{name}={count}" for name, count in row.sub_reasons)[:500]
        if row.details:
            body["detail"] = "; ".join(row.details)[:500]
        store.append("review_required", body)
        open_codes.add(row.code)
    return report


def review_accepts(code: str, line: str) -> bool:
    """True when this line is allowed to clear ``code``.

    A missing snapshot is never grounds to change a volume band. ``session_scope_unknown`` needs the
    CAS cause and what was done about it. Any other code needs both the R-14 gap policy and the R-15 band.
    """

    text = line.casefold()
    if _band_change_for_missing_snapshot(text):
        return False
    if code == SESSION_SCOPE_UNKNOWN:
        tokens = _tokens(text)
        cause = any(token in tokens for token in _CAUSES)
        return cause and _affirmative_resolution(tokens)
    if code == COST_SCHEDULE_DEFECT:
        return _affirmative_resolution(_tokens(text))
    return "r-14" in text and "r-15" in text


def open_cost_schedule_defects(records: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
    """Intent ids with a preview-drift defect not yet cleared by a later operator review."""

    open_intents: list[str] = []
    for index, record in enumerate(records):
        if record.get("kind") != "charge_check" or not record.get("cost_schedule_defect"):
            continue
        seq = int(record.get("seq") or 0)
        later_records = [
            later for later in records[index + 1 :]
            if seq == 0 or int(later.get("seq") or 0) > seq
        ]
        if any(
            later.get("kind") == "operator_review"
            and str(later.get("code") or "") == COST_SCHEDULE_DEFECT
            and isinstance(later.get("line"), str)
            and review_accepts(COST_SCHEDULE_DEFECT, later["line"])
            for later in later_records
        ):
            continue
        intent_id = str(record.get("intent_id") or "")
        if intent_id and intent_id not in open_intents:
            open_intents.append(intent_id)
    return tuple(open_intents)


def log_review(store: EvidenceStore, code: str, line: str) -> Mapping[str, Any]:
    """Append an operator review. A line that does not clear ``code`` is refused and not stored."""

    if not isinstance(line, str) or not review_accepts(code, line):
        raise ReviewRefused("review_line_refused")
    return store.append("operator_review", {"code": code, "line": line})


def open_review_codes(records: Sequence[Mapping[str, Any]]) -> list[str]:
    """Ordered distinct codes whose ``review_required`` record is still open."""

    codes: list[str] = []
    for record in records:
        if record.get("kind") != "review_required" or _cleared(records, record):
            continue
        code = str(record.get("code") or "")
        if code not in codes:
            codes.append(code)
    return codes


def refusal_for_decide(records: Sequence[Mapping[str, Any]]) -> str | None:
    """The decide refusal while any review-required record is still open."""

    for record in records:
        if record.get("kind") == "review_required" and not _cleared(records, record):
            return "inconclusive_review_required"
    return None


def compare_charges(
    *,
    booked_charges: Decimal | None,
    recorded_lines: Mapping[str, Any] | None = None,
    preview: Mapping[str, Any] | None = None,
    estimate: ContractNoteEstimate | None = None,
    tolerance: Decimal = CHARGE_TOLERANCE,
) -> ChargeVerdict:
    """Compare recorded components with a supplied preview. Zero booked charges with no lines stay unverified.

    ``tolerance`` is forwarded to the component row and to ``compare_preview``. The close path passes
    ``Decimal("0.01")`` explicitly. The preview helper's own default is wider and must not be inherited.
    """

    if booked_charges is not None and type(booked_charges) is not Decimal:
        raise ReconciliationError("charges_must_be_decimal")
    if type(tolerance) is not Decimal:
        raise ReconciliationError("tolerance_must_be_decimal")
    lines = recorded_lines or {}
    has_lines = any(lines.get(name) is not None for name in CHARGE_COMPONENTS)
    if not has_lines:
        # No component split. A zero placeholder and a bare total are both unverified. Do not price either.
        return ChargeVerdict("unverified", False, False, CHARGE_COMPONENTS, NOT_VERIFIABLE)
    if estimate is None:
        missing = tuple(name for name in CHARGE_COMPONENTS if lines.get(name) is None)
        return ChargeVerdict("unverified", False, False, missing or CHARGE_COMPONENTS, NOT_VERIFIABLE)
    total_breach = booked_charges is not None and abs(booked_charges - estimate.total) > tolerance
    breaches, missing = _component_breaches(lines, estimate, tolerance)
    defect = False
    if preview is not None:
        defect = not compare_preview(preview, estimate, tolerance=tolerance).passed
    if breaches or total_breach:
        return ChargeVerdict("breach", True, defect, missing, NOT_VERIFIABLE)
    if defect:
        return ChargeVerdict("preview_drift", False, True, missing, NOT_VERIFIABLE)
    if missing:
        return ChargeVerdict("unverified", False, False, missing, NOT_VERIFIABLE)
    return ChargeVerdict("matched", False, False, (), NOT_VERIFIABLE)


def classify_mutation(
    entries: Sequence[AuditFact | Mapping[str, Any]],
    operator_lines: Sequence[str] = (),
) -> MutationVerdict:
    """Read already-recorded audit facts. Any gap or authorize-path hit makes the session non-qualifying."""

    facts = tuple(_as_fact(entry) for entry in entries)
    if not facts:
        return MutationVerdict(False, "no_audit_entries", None)
    gaps: list[str] = []
    abort: str | None = None
    for fact in facts:
        if fact.decision == "CHALLENGED" or "authorize" in fact.route or fact.decision == DECISION_NOT_FORWARDED:
            abort = AUTHORIZE_ABORT_TEXT
            continue
        if fact.route == "intents" and fact.decision == "REFUSED" and fact.codes == ("kill_switch",):
            continue
        if fact.decision in ("HALTED", "EVALUATED"):
            continue
        if fact.decision == "RESET":
            if any("RESET" in line for line in operator_lines):
                continue
            gaps.append("reset_without_operator_log")
            continue
        gaps.append("unexpected_audit")
    if abort or gaps:
        return MutationVerdict(False, gaps[0] if gaps else None, abort)
    return MutationVerdict(True, None, None)


def simulated_cash_amounts(view: Any) -> tuple[Decimal, Decimal]:
    """Cash and reserved exits from ``simulated_cash_view()``. A paper-budget object is refused."""

    seed = getattr(view, "seed", None)
    net = getattr(view, "net_cash_out", None)
    reserved = getattr(view, "reserved", None)
    if type(seed) is not Decimal or type(net) is not Decimal or type(reserved) is not Decimal:
        raise ReconciliationError("cash_requires_simulated_cash_view")
    if not seed.is_finite() or not net.is_finite() or not reserved.is_finite():
        raise ReconciliationError("cash_requires_simulated_cash_view")
    return seed - net, reserved


def account_snapshot_payload(
    session: date,
    view: Any,
    *,
    held_capital: Decimal,
    mark: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """The account row close writes. Cash is the live simulated view. Equity follows the latest mark when one exists."""

    cash, reserved = simulated_cash_amounts(view)
    if mark is None:
        equity, peak, drawdown, held = cash, cash, Decimal("0"), held_capital
    else:
        equity = Decimal(str(mark["equity"]))
        peak = Decimal(str(mark["peak"]))
        drawdown = Decimal(str(mark["drawdown"]))
        held = Decimal(str(mark["held_capital"])) if mark.get("held_capital") is not None else held_capital
    return {
        "as_of_date": session.isoformat(),
        "equity": format(equity, "f"),
        "peak": format(peak, "f"),
        "drawdown": format(drawdown, "f"),
        "cash": format(cash, "f"),
        "held_capital": format(held, "f"),
        "reserved_exits": format(reserved, "f"),
    }


def mutation_from_records(records: Sequence[Mapping[str, Any]]) -> MutationVerdict:
    """Map stored ``vm_decision`` and ``vm_audit`` rows onto the classifier. No client is constructed."""

    facts: list[AuditFact] = []
    lines: list[str] = []
    for record in records:
        kind = record.get("kind")
        if kind == "vm_audit":
            facts.append(_as_fact(record))
        elif kind == "vm_decision":
            codes = tuple(str(code) for code in record.get("codes") or ())
            facts.append(AuditFact("intents", "REFUSED", codes))
        elif kind == "operator_review" and isinstance(record.get("line"), str):
            lines.append(str(record["line"]))
        elif kind == "resume" and isinstance(record.get("reason"), str):
            lines.append(str(record["reason"]))
    return classify_mutation(facts, lines)


def _sessions(records: Sequence[Mapping[str, Any]]) -> tuple[list[str], list[str]]:
    plumbing: set[str] = set()
    seen: set[str] = set()
    for record in records:
        session_id = record.get("session_id")
        if not isinstance(session_id, str) or not session_id.startswith("s-"):
            continue
        seen.add(session_id)
        if record.get("kind") in _PLUMBING_KINDS:
            plumbing.add(session_id)
    ordered = sorted(seen, key=_session_date)
    plumbing_ordered = [session_id for session_id in ordered if session_id in plumbing]
    decide_only = [session_id for session_id in ordered if session_id not in plumbing]
    return plumbing_ordered, decide_only


def _session_date(session_id: str) -> date:
    try:
        return datetime.strptime(session_id, "s-%Y%m%d").date()
    except ValueError:
        return date.min


def _rate(hits: int, attempts: int) -> Decimal:
    if attempts <= 0:
        return Decimal("0")
    return (Decimal(hits) / Decimal(attempts)).quantize(Decimal("0.0001"))


def _stops(hits: int, attempts: int) -> bool:
    if attempts <= 0 or hits <= 0:
        return False
    return Decimal(hits) * 100 > Decimal(attempts) * _STOP_PERCENT


def _stop_line(row: CodeCount) -> str:
    rate = format(row.rate.normalize(), "f")
    line = f"STOP_REVIEW {row.code} {rate}"
    if row.code == SESSION_SCOPE_UNKNOWN:
        extra = " ".join(f"{name}={count}" for name, count in row.sub_reasons)
        if row.details:
            detail = "; ".join(row.details)
            extra = f"{extra} detail={detail}".strip()
        if extra:
            line = f"{line} {extra}"
    return line[:500]


def _cleared(records: Sequence[Mapping[str, Any]], required: Mapping[str, Any]) -> bool:
    code = str(required.get("code") or "")
    seq = int(required.get("seq") or 0)
    for later in records:
        if later.get("kind") != "operator_review" or int(later.get("seq") or 0) <= seq:
            continue
        if str(later.get("code") or "") != code:
            continue
        line = later.get("line")
        if isinstance(line, str) and review_accepts(code, line):
            return True
    return False


def _tokens(text: str) -> tuple[str, ...]:
    # ``isn't`` becomes ``is not`` before the split, so the contraction is a real negative.
    normalized = text.replace("n't", " not ").replace("cannot", "can not")
    return tuple(re.findall(r"[a-z0-9_]+", normalized))


def _affirmative_resolution(tokens: Sequence[str]) -> bool:
    """A whole word ``resolved`` or ``resolution`` with no negative in the preceding words.

    ``unresolved`` is one token, so it is not a resolution. ``not been resolved``, ``no clear
    resolution``, and ``without a resolution`` name the opposite and do not clear the stop.
    """

    for index, token in enumerate(tokens):
        if token not in _RESOLUTION_WORDS:
            continue
        start = max(0, index - _RESOLUTION_LOOKBACK)
        if any(word in _RESOLUTION_NEGATIVES for word in tokens[start:index]):
            continue
        return True
    return False


def _moves_volume_band(tokens: set[str]) -> bool:
    return any(token.startswith(stem) for token in tokens for stem in _BAND_STEMS)


def _band_change_for_missing_snapshot(text: str) -> bool:
    tokens = set(_tokens(text))
    missing = (
        "snapshot_missing" in tokens
        or "missing snapshot" in text
        or "snapshot missing" in text
    )
    band = "volume band" in text or "volume_band" in text
    return missing and band and _moves_volume_band(tokens)


def _component_breaches(
    recorded: Mapping[str, Any], estimate: ContractNoteEstimate, tolerance: Decimal
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    model = {line.name: line.amount for line in estimate.lines}
    breaches: list[str] = []
    missing: list[str] = []
    for field, target in PREVIEW_ORDER_LINE_MAP.items():
        raw = recorded.get(field)
        if raw is None:
            missing.append(field)
            continue
        amount = raw if isinstance(raw, Decimal) else Decimal(str(raw))
        modelled = model.get(target)
        if modelled is None:
            missing.append(field)
            continue
        if abs(amount - modelled) > tolerance:
            breaches.append(field)
    return tuple(breaches), tuple(missing)


def _as_fact(entry: AuditFact | Mapping[str, Any]) -> AuditFact:
    if isinstance(entry, AuditFact):
        return entry
    codes = entry.get("codes") or ()
    return AuditFact(str(entry.get("route") or ""), str(entry.get("decision") or ""), tuple(str(code) for code in codes))
