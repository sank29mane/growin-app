"""The shadow close report, rebuilt from the evidence store alone (64-04 Task 1).

Nothing here reads the live portfolio, the ledger, or a broker. Cash, marks, and CAS rows are whatever
the close wrote. A symbol-day that never resolved still shows its volume ratio, and that ratio is not
an input to a lower bound.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Sequence

from costs.intraday_fills import ASSUMPTION_LABELS

from . import reconcile

D06_LABEL = "Mac simulation plus separately tested VM guards"
OPEN_GAPS = (
    "Mac shadow portfolio separate from broker holdings",
    "no full-pipeline claim",
    "Phase 65 blocked until the D-23 replay passes",
)
SESSION_SCOPE_UNKNOWN = "session_scope_unknown"
RESEARCH_MODEL = "frozen strategy through the registered daily model, labelled research model"
# D-35 is an expected sizing gap against the registered daily model. It is listed on every report.
# It is not a defect and it does not pause entries.
EXPECTED_DIVERGENCES = (
    "D-35: shadow entries stay at the registered daily model's reference-close size, capped at the limit price, and are never larger",
)
SIGNAL_REPLAY_MISMATCH = "signal_replay_mismatch"


@dataclass(frozen=True)
class ReportHeader:
    run_class: str
    d06_label: str
    open_gaps: tuple[str, ...]
    ohlcv_assumption: tuple[str, ...]


@dataclass(frozen=True)
class SymbolDay:
    symbol: str
    session: str
    cas_class: str
    cas_sub_reason: str | None
    cas_detail: str | None
    snapshot_date: str | None
    snapshot_sha256: str | None
    index_sha256: str | None
    procedure_version: int | None
    spec_sha256: str | None
    impl_sha256: str | None
    icici_ref: str | None
    u24_status: str | None
    volume_ratio: Decimal | None
    in_lower_bound: bool


@dataclass(frozen=True)
class AttemptRow:
    """One attempt. Decision drift and execution slippage stay in their own columns."""

    intent_id: str
    attempt_id: str
    symbol: str
    session: str
    decision_drift: Decimal | None
    execution_slippage: Decimal | None


@dataclass(frozen=True)
class MarkRow:
    as_of_date: str
    isin: str
    symbol: str | None
    bhavcopy_close: Decimal | None
    breeze_close: Decimal | None


@dataclass(frozen=True)
class AccountFigures:
    equity: Decimal
    peak: Decimal
    drawdown: Decimal
    cash: Decimal
    held_capital: Decimal
    reserved_exits: Decimal


@dataclass(frozen=True)
class ShadowReport:
    header: ReportHeader
    summary: str
    symbol_days: tuple[SymbolDay, ...]
    attempts: tuple[AttemptRow, ...]
    marks: tuple[MarkRow, ...]
    account: AccountFigures | None
    expected_divergences: tuple[str, ...]
    signal_replay_status: str
    research_model: str
    replay_divergence_reasons: tuple[str, ...]
    replay_verdicts: tuple[str, ...]
    open_cost_schedule_defects: tuple[str, ...] = ()


def build_report(records: Sequence[Mapping[str, Any]], *, run_class: str, seq: int, head: str) -> ShadowReport:
    """One report for one chain. ``seq`` and ``head`` are the witness pair after session close."""

    intents = {str(r["intent_id"]): r for r in records if r.get("kind") == "intent" and r.get("intent_id")}
    fills = [r for r in records if r.get("kind") == "fill_result"]
    attempts = [r for r in records if r.get("kind") == "attempt"]
    header = ReportHeader(run_class, D06_LABEL, OPEN_GAPS, ASSUMPTION_LABELS)
    return ShadowReport(
        header=header,
        summary=f"{run_class} (seq, head)=({seq}, {head})",
        symbol_days=tuple(_symbol_days(fills, intents)),
        attempts=tuple(_attempt_rows(attempts, fills, intents)),
        marks=tuple(_marks(records)),
        account=_account(records),
        expected_divergences=EXPECTED_DIVERGENCES,
        signal_replay_status=_signal_replay_status(records),
        research_model=RESEARCH_MODEL,
        replay_divergence_reasons=_replay_reasons(records),
        replay_verdicts=_replay_verdicts(records),
        open_cost_schedule_defects=reconcile.open_cost_schedule_defects(records),
    )


def _symbol_days(fills: Sequence[Mapping[str, Any]], intents: Mapping[str, Mapping[str, Any]]) -> list[SymbolDay]:
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for fill in fills:
        intent = intents.get(str(fill.get("intent_id")))
        symbol = str(intent["symbol"]) if intent and intent.get("symbol") else ""
        if not symbol:
            continue
        session = _session_day(fill)
        bucket = grouped.setdefault((symbol, session), {})
        for key in (
            "cas_class", "cas_sub_reason", "cas_detail", "snapshot_date", "snapshot_sha256", "index_sha256",
            "procedure_version", "spec_sha256", "impl_sha256", "icici_row_sha256", "u24_status", "volume_ratio",
        ):
            if bucket.get(key) in (None, "") and fill.get(key) not in (None, ""):
                bucket[key] = fill.get(key)
    rows: list[SymbolDay] = []
    for (symbol, session), raw in sorted(grouped.items()):
        cas_class = raw.get("cas_class") or SESSION_SCOPE_UNKNOWN
        ratio = _money(raw.get("volume_ratio"))
        version = raw.get("procedure_version")
        rows.append(SymbolDay(
            symbol=symbol,
            session=session,
            cas_class=str(cas_class),
            cas_sub_reason=_text(raw.get("cas_sub_reason")),
            cas_detail=_text(raw.get("cas_detail")),
            snapshot_date=_text(raw.get("snapshot_date")),
            snapshot_sha256=_text(raw.get("snapshot_sha256")),
            index_sha256=_text(raw.get("index_sha256")),
            procedure_version=version if isinstance(version, int) and not isinstance(version, bool) else None,
            spec_sha256=_text(raw.get("spec_sha256")),
            impl_sha256=_text(raw.get("impl_sha256")),
            icici_ref=_text(raw.get("icici_row_sha256")),
            u24_status=_text(raw.get("u24_status")),
            volume_ratio=ratio,
            in_lower_bound=str(cas_class) != SESSION_SCOPE_UNKNOWN and ratio is not None,
        ))
    return rows


def _attempt_rows(
    attempts: Sequence[Mapping[str, Any]],
    fills: Sequence[Mapping[str, Any]],
    intents: Mapping[str, Mapping[str, Any]],
) -> list[AttemptRow]:
    by_attempt = {str(r.get("attempt_id")): r for r in fills if r.get("attempt_id")}
    rows: list[AttemptRow] = []
    seen: set[str] = set()
    ordered = list(attempts)
    if not ordered:
        ordered = list(fills)
    for record in ordered:
        attempt_id = str(record.get("attempt_id") or "")
        if not attempt_id or attempt_id in seen:
            continue
        seen.add(attempt_id)
        fill = by_attempt.get(attempt_id, record if record.get("kind") == "fill_result" else {})
        intent = intents.get(str(record.get("intent_id") or fill.get("intent_id")))
        price = _money(fill.get("price") if fill else None)
        reference = _money(intent.get("reference_quote")) if intent else None
        limit = _money(intent.get("limit_price")) if intent else None
        rows.append(AttemptRow(
            intent_id=str(record.get("intent_id") or (fill or {}).get("intent_id") or ""),
            attempt_id=attempt_id,
            symbol=str(intent["symbol"]) if intent and intent.get("symbol") else "",
            session=_session_day(record),
            decision_drift=None if price is None or reference is None else price - reference,
            execution_slippage=None if price is None or limit is None else price - limit,
        ))
    return rows


def _marks(records: Sequence[Mapping[str, Any]]) -> list[MarkRow]:
    rows: list[MarkRow] = []
    for record in records:
        if record.get("kind") != "close_compare":
            continue
        rows.append(MarkRow(
            as_of_date=str(record.get("as_of_date") or ""),
            isin=str(record.get("isin") or ""),
            symbol=_text(record.get("symbol")),
            bhavcopy_close=_money(record.get("bhavcopy_close")),
            breeze_close=_money(record.get("breeze_close")),
        ))
    return rows


def _account(records: Sequence[Mapping[str, Any]]) -> AccountFigures | None:
    snapshots = [r for r in records if r.get("kind") == "account_snapshot"]
    if not snapshots:
        return None
    latest = snapshots[-1]
    return AccountFigures(
        equity=_money(latest.get("equity")) or Decimal("0"),
        peak=_money(latest.get("peak")) or Decimal("0"),
        drawdown=_money(latest.get("drawdown")) or Decimal("0"),
        cash=_money(latest.get("cash")) or Decimal("0"),
        held_capital=_money(latest.get("held_capital")) or Decimal("0"),
        reserved_exits=_money(latest.get("reserved_exits")) or Decimal("0"),
    )


def _signal_replay_status(records: Sequence[Mapping[str, Any]]) -> str:
    latest = "not_checked"
    for record in records:
        kind = record.get("kind")
        if kind == "signal_replay":
            status = record.get("status")
            if status == "mismatch":
                return "mismatch"
            if status == "matched":
                latest = "matched"
        if kind == "pause" and record.get("event") == SIGNAL_REPLAY_MISMATCH:
            return "mismatch"
        if kind == "replay_defect" and record.get("code") == SIGNAL_REPLAY_MISMATCH:
            return "mismatch"
    return latest


def _replay_reasons(records: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
    reasons: list[str] = []
    for record in records:
        if record.get("kind") != "vm_replay":
            continue
        for reason in record.get("divergence_reasons") or ():
            if isinstance(reason, str) and reason not in reasons:
                reasons.append(reason)
    return tuple(reasons)


def _replay_verdicts(records: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
    verdicts: list[str] = []
    for record in records:
        if record.get("kind") != "vm_replay":
            continue
        verdict = record.get("verdict")
        if isinstance(verdict, str) and verdict not in verdicts:
            verdicts.append(verdict)
    return tuple(verdicts)


def _session_day(record: Mapping[str, Any]) -> str:
    session_id = str(record.get("session_id") or "")
    if len(session_id) == 10 and session_id.startswith("s-") and session_id[2:].isdigit():
        raw = session_id[2:]
        return f"{raw[0:4]}-{raw[4:6]}-{raw[6:8]}"
    return ""


def _text(value: Any) -> str | None:
    if isinstance(value, str) and value:
        return value
    return None


def _money(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if not isinstance(value, str):
        return None
    try:
        parsed = Decimal(value)
    except InvalidOperation:
        return None
    return parsed if parsed.is_finite() else None
